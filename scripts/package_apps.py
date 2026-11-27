#!/usr/bin/env python3
"""Package AEGIS-LoRa into plug-and-play release bundles for Linux, macOS, and Windows.

Pure Python stdlib implementation (no dpkg-deb / zip / hdiutil external tools required).
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
from pathlib import Path
import plistlib
import shutil
import stat
import sys
import tarfile
import time
import zipfile

ROOT_DIR = Path(__file__).resolve().parent.parent
DIST_DIR = ROOT_DIR / "dist"
ASSETS_DIR = ROOT_DIR / "assets"

try:
    sys.path.insert(0, str(ROOT_DIR / "host"))
    from aegis_host import __version__ as DEFAULT_APP_VERSION
except Exception:
    DEFAULT_APP_VERSION = "0.1.0"

DESKTOP_ENTRY = """[Desktop Entry]
Type=Application
Name=AEGIS-LoRa
Comment=Zero-trust post-quantum off-grid LoRa encrypted chat & Pico 2 W flasher
Exec=aegis-lora app
Icon=aegis-lora
Terminal=false
Categories=Network;Utility;Security;
StartupNotify=true
"""


def _require_inputs() -> tuple[Path, Path, Path, Path, Path]:
    zipapp = DIST_DIR / "aegis-lora"
    radio_uf2 = DIST_DIR / "aegis-radio.uf2"
    bench_uf2 = DIST_DIR / "aegis-bench-noradio.uf2"
    sums = DIST_DIR / "SHA256SUMS"
    icon = ASSETS_DIR / "aegis-lora.svg"
    missing = [p for p in (zipapp, radio_uf2, bench_uf2, sums, icon) if not p.is_file()]
    if missing:
        raise FileNotFoundError(
            "Missing required build artifacts: " + ", ".join(str(p) for p in missing)
        )
    return zipapp, radio_uf2, bench_uf2, sums, icon


def _ar_member(name: str, data: bytes, *, mtime: int, mode: int = 0o100644) -> bytes:
    header = (
        f"{name:<16}"
        + f"{mtime:<12}"
        + f"{0:<6}"
        + f"{0:<6}"
        + f"{mode:o}".ljust(8)
        + f"{len(data):<10}"
        + "`\n"
    ).encode("ascii")
    if len(header) != 60:
        raise AssertionError(f"Invalid ar header length: {len(header)}")
    pad = b"\n" if (len(data) % 2 == 1) else b""
    return header + data + pad


def _add_tar_bytes(
    tf: tarfile.TarFile,
    arcname: str,
    data: bytes,
    *,
    mode: int,
    mtime: int,
) -> None:
    info = tarfile.TarInfo(name=arcname)
    info.size = len(data)
    info.mode = mode
    info.mtime = mtime
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    tf.addfile(info, io.BytesIO(data))


def _add_tar_dir(tf: tarfile.TarFile, arcname: str, *, mode: int = 0o755, mtime: int) -> None:
    info = tarfile.TarInfo(name=arcname)
    info.type = tarfile.DIRTYPE
    info.mode = mode
    info.mtime = mtime
    info.uid = 0
    info.gid = 0
    info.uname = "root"
    info.gname = "root"
    tf.addfile(info)


def build_deb(
    out_path: Path,
    *,
    version: str,
    zipapp_bytes: bytes,
    icon_bytes: bytes,
    readme_bytes: bytes | None,
    mtime: int,
) -> None:
    chat_wrapper = b"#!/usr/bin/env sh\nexec /usr/bin/aegis-lora chat \"$@\"\n"
    data_files: list[tuple[str, bytes, int]] = [
        ("./usr/bin/aegis-lora", zipapp_bytes, 0o755),
        ("./usr/bin/aegis-chat", chat_wrapper, 0o755),
        ("./usr/share/applications/aegis-lora.desktop", DESKTOP_ENTRY.encode("utf-8"), 0o644),
        ("./usr/share/icons/hicolor/scalable/apps/aegis-lora.svg", icon_bytes, 0o644),
    ]
    if readme_bytes is not None:
        data_files.append(("./usr/share/doc/aegis-lora/README.md", readme_bytes, 0o644))

    data_buf = io.BytesIO()
    with tarfile.open(fileobj=data_buf, mode="w:gz", format=tarfile.GNU_FORMAT) as tf:
        for d in (
            "./usr",
            "./usr/bin",
            "./usr/share",
            "./usr/share/applications",
            "./usr/share/icons",
            "./usr/share/icons/hicolor",
            "./usr/share/icons/hicolor/scalable",
            "./usr/share/icons/hicolor/scalable/apps",
            "./usr/share/doc",
            "./usr/share/doc/aegis-lora",
        ):
            _add_tar_dir(tf, d, mtime=mtime)
        for path, payload, mode in data_files:
            _add_tar_bytes(tf, path, payload, mode=mode, mtime=mtime)
    data_tar_gz = data_buf.getvalue()

    installed_kib = max(1, sum(len(d) for _p, d, _m in data_files) // 1024)
    control_text = (
        f"Package: aegis-lora\n"
        f"Version: {version}\n"
        f"Architecture: all\n"
        f"Maintainer: AEGIS-LoRa Project <noreply@users.noreply.github.com>\n"
        f"Installed-Size: {installed_kib}\n"
        f"Depends: python3 (>= 3.10)\n"
        f"Section: comm\n"
        f"Priority: optional\n"
        f"Description: Zero-trust post-quantum off-grid LoRa chat & Pico 2 W flasher\n"
        f" Single-package AEGIS-LoRa host app featuring a SolidJS 2.0 web console,\n"
        f" split-pane terminal TUI chat room, and built-in RP2350 UF2 flasher.\n"
    ).encode("utf-8")

    postinst_text = (
        "#!/bin/sh\n"
        "set -e\n"
        "echo 'AEGIS-LoRa installed. Run `aegis-lora` for UI or `aegis-chat` for terminal TUI.'\n"
        "echo 'If USB serial permission is denied on Linux, run: sudo usermod -aG dialout $USER'\n"
        "exit 0\n"
    ).encode("utf-8")

    md5_lines = []
    for path, payload, _m in data_files:
        rel = path.lstrip("./")
        digest = hashlib.md5(payload).hexdigest()
        md5_lines.append(f"{digest}  {rel}")
    md5sums_bytes = ("\n".join(md5_lines) + "\n").encode("utf-8")

    ctrl_buf = io.BytesIO()
    with tarfile.open(fileobj=ctrl_buf, mode="w:gz", format=tarfile.GNU_FORMAT) as tf:
        _add_tar_bytes(tf, "./control", control_text, mode=0o644, mtime=mtime)
        _add_tar_bytes(tf, "./postinst", postinst_text, mode=0o755, mtime=mtime)
        _add_tar_bytes(tf, "./md5sums", md5sums_bytes, mode=0o644, mtime=mtime)
    control_tar_gz = ctrl_buf.getvalue()

    ar_bytes = (
        b"!<arch>\n"
        + _ar_member("debian-binary", b"2.0\n", mtime=mtime)
        + _ar_member("control.tar.gz", control_tar_gz, mtime=mtime)
        + _ar_member("data.tar.gz", data_tar_gz, mtime=mtime)
    )
    out_path.write_bytes(ar_bytes)


def build_linux_tarball(
    out_path: Path,
    *,
    version: str,
    zipapp_bytes: bytes,
    icon_bytes: bytes,
    mtime: int,
) -> None:
    prefix = f"aegis-lora-{version}-linux"
    chat_wrapper = (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "DIR=\"$(cd -- \"$(dirname -- \"${BASH_SOURCE[0]}\")\" && pwd)\"\n"
        "exec \"$DIR/aegis-lora\" chat \"$@\"\n"
    ).encode("utf-8")

    install_sh = """#!/usr/bin/env bash
set -euo pipefail
SRC_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
APP_DIR="${HOME}/.local/share/applications"
ICON_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"

mkdir -p "$BIN_DIR" "$APP_DIR" "$ICON_DIR"
cp "$SRC_DIR/aegis-lora" "$BIN_DIR/aegis-lora"
chmod 0755 "$BIN_DIR/aegis-lora"

cat > "$BIN_DIR/aegis-chat" <<EOF
#!/usr/bin/env bash
exec "$BIN_DIR/aegis-lora" chat "\\$@"
EOF
chmod 0755 "$BIN_DIR/aegis-chat"

cp "$SRC_DIR/aegis-lora.svg" "$ICON_DIR/aegis-lora.svg"
sed "s|^Exec=.*|Exec=$BIN_DIR/aegis-lora app|; s|^Icon=.*|Icon=$ICON_DIR/aegis-lora.svg|" \\
  "$SRC_DIR/aegis-lora.desktop" > "$APP_DIR/aegis-lora.desktop"

echo "Installed AEGIS-LoRa into $BIN_DIR"
case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) echo "Note: add '$BIN_DIR' to your PATH to launch 'aegis-lora' from anywhere." ;;
esac
if command -v id >/dev/null 2>&1; then
  if ! id -nG | grep -qw dialout 2>/dev/null; then
    echo "Tip: if USB serial ports fail with Permission denied, run: sudo usermod -aG dialout \\$USER"
  fi
fi
""".encode("utf-8")

    uninstall_sh = """#!/usr/bin/env bash
set -euo pipefail
rm -f "${HOME}/.local/bin/aegis-lora" "${HOME}/.local/bin/aegis-chat" \\
      "${HOME}/.local/share/applications/aegis-lora.desktop" \\
      "${HOME}/.local/share/icons/hicolor/scalable/apps/aegis-lora.svg"
echo "Removed AEGIS-LoRa user installation."
""".encode("utf-8")

    readme_txt = (
        f"AEGIS-LoRa v{version} (Linux Portable Bundle)\n"
        "==========================================\n\n"
        "Quick start (no installation needed):\n"
        "  ./aegis-lora           Launch Solid 2.0 Web/Desktop UI + built-in Pico 2 W flasher\n"
        "  ./aegis-chat           Launch split-pane terminal chat room\n\n"
        "Optional desktop menu install (~/.local):\n"
        "  ./install.sh\n"
    ).encode("utf-8")

    with tarfile.open(out_path, mode="w:gz", format=tarfile.GNU_FORMAT) as tf:
        _add_tar_dir(tf, prefix, mtime=mtime)
        for name, payload, mode in (
            ("aegis-lora", zipapp_bytes, 0o755),
            ("aegis-chat", chat_wrapper, 0o755),
            ("aegis-lora.svg", icon_bytes, 0o644),
            ("aegis-lora.desktop", DESKTOP_ENTRY.encode("utf-8"), 0o644),
            ("install.sh", install_sh, 0o755),
            ("uninstall.sh", uninstall_sh, 0o755),
            ("README.txt", readme_txt, 0o644),
        ):
            _add_tar_bytes(tf, f"{prefix}/{name}", payload, mode=mode, mtime=mtime)


def _write_zip_entry(
    zf: zipfile.ZipFile,
    arcname: str,
    data: bytes,
    *,
    mode: int,
    dt_tuple: tuple[int, int, int, int, int, int],
) -> None:
    zi = zipfile.ZipInfo(filename=arcname, date_time=dt_tuple)
    zi.create_system = 3  # Unix so execute bits are preserved on macOS/Linux
    zi.external_attr = (stat.S_IFREG | mode) << 16
    zi.compress_type = zipfile.ZIP_DEFLATED
    zf.writestr(zi, data)


def build_macos_zip(
    out_path: Path,
    *,
    version: str,
    zipapp_bytes: bytes,
    icon_bytes: bytes,
    dt_tuple: tuple[int, int, int, int, int, int],
) -> None:
    info_plist = plistlib.dumps(
        {
            "CFBundleName": "AEGIS-LoRa",
            "CFBundleDisplayName": "AEGIS-LoRa",
            "CFBundleIdentifier": "org.aegis-lora.station",
            "CFBundleVersion": version,
            "CFBundleShortVersionString": version,
            "CFBundlePackageType": "APPL",
            "CFBundleExecutable": "AEGIS-LoRa",
            "LSMinimumSystemVersion": "12.0",
            "NSHighResolutionCapable": True,
        }
    )

    launcher_sh = """#!/usr/bin/env bash
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"
MACOS_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
RES_DIR="$(cd -- "$MACOS_DIR/../Resources" && pwd)"

if ! command -v python3 >/dev/null 2>&1; then
  osascript -e 'display dialog "Python 3.10+ is required to run AEGIS-LoRa (install via python.org or brew install python3)." buttons {"OK"} with icon stop with title "AEGIS-LoRa"' >/dev/null 2>&1 || true
  exit 1
fi

exec python3 "$RES_DIR/aegis-lora" app "$@"
""".encode("utf-8")

    chat_command = """#!/usr/bin/env bash
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$HERE/AEGIS-LoRa.app/Contents/Resources/aegis-lora" chat "$@"
""".encode("utf-8")

    readme_txt = (
        f"AEGIS-LoRa v{version} (macOS Application Bundle)\n"
        "==============================================\n\n"
        "1. Drag AEGIS-LoRa.app to /Applications (or run from this folder).\n"
        "2. Double-click AEGIS-LoRa.app to launch the SolidJS 2.0 Desktop App & Pico 2 W Flasher.\n"
        "   (If Gatekeeper prompts on first open: Right-click -> Open).\n"
        "3. Double-click AEGIS-Chat.command for the split-pane terminal chat room.\n"
    ).encode("utf-8")

    with zipfile.ZipFile(out_path, "w") as zf:
        _write_zip_entry(zf, "AEGIS-LoRa.app/Contents/Info.plist", info_plist, mode=0o644, dt_tuple=dt_tuple)
        _write_zip_entry(zf, "AEGIS-LoRa.app/Contents/MacOS/AEGIS-LoRa", launcher_sh, mode=0o755, dt_tuple=dt_tuple)
        _write_zip_entry(zf, "AEGIS-LoRa.app/Contents/Resources/aegis-lora", zipapp_bytes, mode=0o755, dt_tuple=dt_tuple)
        _write_zip_entry(zf, "AEGIS-LoRa.app/Contents/Resources/aegis-lora.svg", icon_bytes, mode=0o644, dt_tuple=dt_tuple)
        _write_zip_entry(zf, "AEGIS-Chat.command", chat_command, mode=0o755, dt_tuple=dt_tuple)
        _write_zip_entry(zf, "README.txt", readme_txt, mode=0o644, dt_tuple=dt_tuple)


def build_windows_zip(
    out_path: Path,
    *,
    version: str,
    zipapp_bytes: bytes,
    dt_tuple: tuple[int, int, int, int, int, int],
) -> None:
    prefix = f"AEGIS-LoRa-{version}-Windows"

    app_bat = (
        "@echo off\r\n"
        "setlocal\r\n"
        "set \"HERE=%~dp0\"\r\n"
        "where py >nul 2>&1 && (\r\n"
        "  py -3 \"%HERE%AEGIS-LoRa.pyz\" app %*\r\n"
        "  goto :done\r\n"
        ")\r\n"
        "where python >nul 2>&1 && (\r\n"
        "  python \"%HERE%AEGIS-LoRa.pyz\" app %*\r\n"
        "  goto :done\r\n"
        ")\r\n"
        "echo Python 3.10+ was not found. Install from https://www.python.org/downloads/windows/ or run: winget install Python.Python.3.12\r\n"
        "pause\r\n"
        "exit /b 1\r\n"
        ":done\r\n"
        "if errorlevel 1 pause\r\n"
    ).encode("utf-8")

    chat_bat = (
        "@echo off\r\n"
        "setlocal\r\n"
        "set \"HERE=%~dp0\"\r\n"
        "where py >nul 2>&1 && (\r\n"
        "  py -3 \"%HERE%AEGIS-LoRa.pyz\" chat --plain %*\r\n"
        "  goto :done\r\n"
        ")\r\n"
        "where python >nul 2>&1 && (\r\n"
        "  python \"%HERE%AEGIS-LoRa.pyz\" chat --plain %*\r\n"
        "  goto :done\r\n"
        ")\r\n"
        "echo Python 3.10+ was not found. Install Python 3 first.\r\n"
        "pause\r\n"
        "exit /b 1\r\n"
        ":done\r\n"
        "if errorlevel 1 pause\r\n"
    ).encode("utf-8")

    flash_bat = (
        "@echo off\r\n"
        "setlocal\r\n"
        "set \"HERE=%~dp0\"\r\n"
        "where py >nul 2>&1 && (\r\n"
        "  py -3 \"%HERE%AEGIS-LoRa.pyz\" flash --image radio %*\r\n"
        "  pause\r\n"
        "  exit /b %errorlevel%\r\n"
        ")\r\n"
        "where python >nul 2>&1 && (\r\n"
        "  python \"%HERE%AEGIS-LoRa.pyz\" flash --image radio %*\r\n"
        "  pause\r\n"
        "  exit /b %errorlevel%\r\n"
        ")\r\n"
        "echo Python 3.10+ was not found. Install Python 3 first.\r\n"
        "pause\r\n"
        "exit /b 1\r\n"
    ).encode("utf-8")

    readme_txt = (
        f"AEGIS-LoRa v{version} (Windows Bundle)\r\n"
        "=====================================\r\n\r\n"
        "Quick start:\r\n"
        "  - Double-click AEGIS-LoRa.bat to launch the SolidJS 2.0 App & Pico 2 W Flasher.\r\n"
        "  - Double-click Flash-Pico.bat with a Pico 2 W in BOOTSEL mode to flash RP2350 firmware.\r\n"
        "  - Double-click AEGIS-Chat.bat for the terminal chat room.\r\n"
    ).encode("utf-8")

    with zipfile.ZipFile(out_path, "w") as zf:
        _write_zip_entry(zf, f"{prefix}/AEGIS-LoRa.pyz", zipapp_bytes, mode=0o755, dt_tuple=dt_tuple)
        _write_zip_entry(zf, f"{prefix}/AEGIS-LoRa.bat", app_bat, mode=0o644, dt_tuple=dt_tuple)
        _write_zip_entry(zf, f"{prefix}/AEGIS-Chat.bat", chat_bat, mode=0o644, dt_tuple=dt_tuple)
        _write_zip_entry(zf, f"{prefix}/Flash-Pico.bat", flash_bat, mode=0o644, dt_tuple=dt_tuple)
        _write_zip_entry(zf, f"{prefix}/README.txt", readme_txt, mode=0o644, dt_tuple=dt_tuple)


def package_release(*, version: str, out_dir: Path) -> list[Path]:
    zipapp_path, radio_uf2, bench_uf2, _sums, icon_path = _require_inputs()
    zipapp_bytes = zipapp_path.read_bytes()
    icon_bytes = icon_path.read_bytes()
    readme_path = ROOT_DIR / "README.md"
    readme_bytes = readme_path.read_bytes() if readme_path.is_file() else None

    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    now = int(time.time())
    lt = time.gmtime(now)
    dt_tuple = (lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour, lt.tm_min, lt.tm_sec)

    # 1. Universal single-file zipapp + .pyz
    uni_path = out_dir / "aegis-lora"
    shutil.copy2(zipapp_path, uni_path)
    uni_path.chmod(0o755)

    pyz_path = out_dir / "aegis-lora.pyz"
    shutil.copy2(zipapp_path, pyz_path)
    pyz_path.chmod(0o755)

    # 2. Debian package (.deb)
    deb_path = out_dir / f"aegis-lora_{version}_all.deb"
    build_deb(
        deb_path,
        version=version,
        zipapp_bytes=zipapp_bytes,
        icon_bytes=icon_bytes,
        readme_bytes=readme_bytes,
        mtime=now,
    )

    # 3. Portable Linux tarball
    tar_path = out_dir / f"aegis-lora-{version}-linux.tar.gz"
    build_linux_tarball(
        tar_path,
        version=version,
        zipapp_bytes=zipapp_bytes,
        icon_bytes=icon_bytes,
        mtime=now,
    )

    # 4. macOS .app zip
    mac_path = out_dir / f"AEGIS-LoRa-{version}-macOS.zip"
    build_macos_zip(
        mac_path,
        version=version,
        zipapp_bytes=zipapp_bytes,
        icon_bytes=icon_bytes,
        dt_tuple=dt_tuple,
    )

    # 5. Windows .zip
    win_path = out_dir / f"AEGIS-LoRa-{version}-Windows.zip"
    build_windows_zip(
        win_path,
        version=version,
        zipapp_bytes=zipapp_bytes,
        dt_tuple=dt_tuple,
    )

    # 6. Standalone verified RP2350 UF2 images
    shutil.copy2(radio_uf2, out_dir / "aegis-radio.uf2")
    shutil.copy2(bench_uf2, out_dir / "aegis-bench-noradio.uf2")

    # 7. Combined SHA256SUMS.txt
    files = sorted(p for p in out_dir.iterdir() if p.is_file() and p.name != "SHA256SUMS.txt")
    sum_lines = []
    for f in files:
        digest = hashlib.sha256(f.read_bytes()).hexdigest()
        sum_lines.append(f"{digest}  {f.name}")
    sums_txt = out_dir / "SHA256SUMS.txt"
    sums_txt.write_text("\n".join(sum_lines) + "\n", encoding="utf-8")
    return files + [sums_txt]


def main() -> int:
    parser = argparse.ArgumentParser(description="Build AEGIS-LoRa multi-platform release apps")
    parser.add_argument(
        "--version",
        default=DEFAULT_APP_VERSION,
        help=f"Release version string (default: {DEFAULT_APP_VERSION})",
    )
    parser.add_argument("--out-dir", default=str(DIST_DIR / "release"), help="Output directory")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    created = package_release(version=args.version.lstrip("v"), out_dir=out_dir)
    for item in created:
        print(f"  {item.name:36s} {item.stat().st_size:8d} B")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
