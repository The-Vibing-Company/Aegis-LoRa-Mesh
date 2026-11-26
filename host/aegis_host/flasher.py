"""Pure-Python cross-platform RP2350 BOOTSEL UF2 flasher for AEGIS-LoRa.

Discovers RP2350 BOOTSEL mass-storage volumes across Linux, macOS, and Windows,
verifies bundled UF2 images against ``SHA256SUMS`` and ``verify_uf2()``, mounts
unmounted Linux BOOTSEL partitions via ``udisksctl`` when available, flashes the
UF2 image, and waits for reboot/disconnect.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import getpass
import hashlib
import hmac
from importlib import resources
import os
from pathlib import Path
import platform
import re
import subprocess
import time
from typing import Any, Callable

from .uf2 import Uf2Error, verify_uf2

IMAGE_FILENAME_MAP: dict[str, str] = {
    "radio": "aegis-radio.uf2",
    "bench": "aegis-bench-noradio.uf2",
    "bench-noradio": "aegis-bench-noradio.uf2",
}

CANONICAL_IMAGE_NAMES: tuple[str, ...] = ("radio", "bench")

_LINUX_BY_ID_RE = re.compile(r"^usb-RPI_RP2350_(.+)-0:0-part1$")
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+)$")


class FlashError(RuntimeError):
    """Raised when a bundled image or BOOTSEL flash operation fails."""


@dataclass(frozen=True, slots=True)
class BundledImage:
    """Metadata for a verified bundled UF2 firmware image."""

    name: str
    filename: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class BootselDevice:
    """Represents a discovered RP2350 BOOTSEL device."""

    serial: str
    device_path: str
    mountpoint: str | None
    platform: str


def _resolve_image_filename(image_name: str) -> str:
    key = image_name.strip().lower()
    if key not in IMAGE_FILENAME_MAP:
        allowed = ", ".join(sorted(IMAGE_FILENAME_MAP))
        raise FlashError(f"Unknown firmware image {image_name!r}; expected one of: {allowed}")
    return IMAGE_FILENAME_MAP[key]


def _resolve_assets_root(assets_dir: str | Path | None = None) -> Any:
    if assets_dir is not None:
        return Path(assets_dir)

    try:
        pkg_assets = resources.files("aegis_host").joinpath("firmware_assets")
        if pkg_assets.is_dir() and (
            pkg_assets.joinpath("SHA256SUMS").is_file()
            or any(pkg_assets.joinpath(fn).is_file() for fn in IMAGE_FILENAME_MAP.values())
        ):
            return pkg_assets
    except Exception:
        pass

    return Path(__file__).resolve().parents[2] / "dist"


def _parse_sha256sums(text: str) -> dict[str, str]:
    sums: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHA256_LINE_RE.match(line)
        if not match:
            continue
        digest = match.group(1).lower()
        target = match.group(2).strip()
        basename = target.replace("\\", "/").rsplit("/", 1)[-1]
        sums[basename] = digest
    return sums


def load_bundled_uf2(
    image_name: str = "radio",
    *,
    assets_dir: str | Path | None = None,
) -> tuple[bytes, str, str]:
    """Load and verify a bundled UF2 image against ``SHA256SUMS`` and ``verify_uf2``.

    Returns ``(uf2_bytes, actual_sha256, filename)``.
    """
    filename = _resolve_image_filename(image_name)
    root = _resolve_assets_root(assets_dir)

    sums_node = root.joinpath("SHA256SUMS")
    if not sums_node.is_file():
        raise FlashError(f"Missing SHA256SUMS manifest in firmware assets ({root})")
    try:
        sums_text = sums_node.read_text(encoding="utf-8")
    except OSError as exc:
        raise FlashError(f"Failed to read SHA256SUMS: {exc}") from exc

    checksums = _parse_sha256sums(sums_text)
    expected_sha256 = checksums.get(filename)
    if not expected_sha256:
        raise FlashError(f"No SHA256SUMS entry found for {filename}")

    uf2_node = root.joinpath(filename)
    if not uf2_node.is_file():
        raise FlashError(f"Missing bundled firmware image {filename} in {root}")
    try:
        uf2_bytes = uf2_node.read_bytes()
    except OSError as exc:
        raise FlashError(f"Failed to read firmware image {filename}: {exc}") from exc

    actual_sha256 = hashlib.sha256(uf2_bytes).hexdigest().lower()
    if not hmac.compare_digest(actual_sha256, expected_sha256):
        raise FlashError(
            f"SHA-256 mismatch for {filename}: expected {expected_sha256}, got {actual_sha256}"
        )

    try:
        verify_uf2(uf2_bytes)
    except Uf2Error as exc:
        raise FlashError(f"UF2 structural verification failed for {filename}: {exc}") from exc

    return uf2_bytes, actual_sha256, filename


def list_bundled_images(*, assets_dir: str | Path | None = None) -> list[BundledImage]:
    """Return verified metadata for available bundled images (``radio``, ``bench``)."""
    root = _resolve_assets_root(assets_dir)
    sums_node = root.joinpath("SHA256SUMS")
    if not sums_node.is_file():
        return []
    try:
        checksums = _parse_sha256sums(sums_node.read_text(encoding="utf-8"))
    except OSError:
        return []

    images: list[BundledImage] = []
    for name in CANONICAL_IMAGE_NAMES:
        filename = IMAGE_FILENAME_MAP[name]
        if filename not in checksums or not root.joinpath(filename).is_file():
            continue
        uf2_bytes, sha256_hex, _ = load_bundled_uf2(name, assets_dir=assets_dir)
        images.append(
            BundledImage(
                name=name,
                filename=filename,
                sha256=sha256_hex,
                size_bytes=len(uf2_bytes),
            )
        )
    return images


def _is_rp2350_bootsel_dir(path: Path) -> bool:
    info_path = path / "INFO_UF2.TXT"
    try:
        if not info_path.is_file():
            return False
        text = info_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return "RP2350" in text.upper()


def _linux_find_mountpoint(device_path: str) -> str | None:
    # 1) Pure-Python /proc/mounts check (fast and works without subprocess tools).
    real_dev = os.path.realpath(device_path)
    try:
        proc_mounts = Path("/proc/mounts")
        if proc_mounts.is_file():
            for line in proc_mounts.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 2:
                    src = os.path.realpath(parts[0]) if parts[0].startswith("/") else parts[0]
                    if src == real_dev or parts[0] == device_path:
                        return parts[1].replace("\\040", " ")
    except OSError:
        pass

    # 2) findmnt / lsblk fallback.
    for cmd in (
        ["findmnt", "-n", "-o", "TARGET", device_path],
        ["lsblk", "-no", "MOUNTPOINT", device_path],
    ):
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=2.0)
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    mp = line.strip()
                    if mp:
                        return mp
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def _default_linux_mount_roots() -> list[Path]:
    roots: list[Path] = []
    users: list[str] = []
    for candidate in (os.environ.get("USER"), os.environ.get("LOGNAME")):
        if candidate and candidate not in users:
            users.append(candidate)
    try:
        cur_user = getpass.getuser()
        if cur_user and cur_user not in users:
            users.append(cur_user)
    except Exception:
        pass

    for user in users:
        roots.append(Path("/run/media") / user)
        roots.append(Path("/media") / user)
    roots.append(Path("/media"))
    roots.append(Path("/mnt"))
    return roots


def _safe_iterdir(directory: Path) -> list[Path]:
    try:
        if not directory.is_dir():
            return []
        return sorted(directory.iterdir(), key=lambda p: p.name)
    except OSError:
        return []


def discover_bootsel_devices(
    *,
    platform_name: str | None = None,
    by_id_dir: str | Path = "/dev/disk/by-id",
    mount_roots: list[str | Path] | None = None,
    volumes_dir: str | Path = "/Volumes",
    drive_letters: list[str] | None = None,
    find_mountpoint_fn: Callable[[str], str | None] | None = None,
) -> list[BootselDevice]:
    """Discover connected RP2350 BOOTSEL devices across Linux, macOS, and Windows."""
    plat = platform_name or platform.system()
    devices: list[BootselDevice] = []
    seen_mountpoints: set[str] = set()
    seen_devices: set[str] = set()

    if plat == "Linux":
        mp_lookup = find_mountpoint_fn or _linux_find_mountpoint
        by_id_path = Path(by_id_dir)
        for entry in _safe_iterdir(by_id_path):
            match = _LINUX_BY_ID_RE.match(entry.name)
            if not match:
                continue
            serial = match.group(1)
            try:
                dev_path = os.path.realpath(entry)
            except OSError:
                dev_path = str(entry)
            if not Path(dev_path).exists():
                dev_path = str(entry)
            mountpoint = mp_lookup(dev_path)
            if mountpoint is not None:
                mountpoint = str(Path(mountpoint))
                seen_mountpoints.add(os.path.realpath(mountpoint))
            seen_devices.add(dev_path)
            devices.append(
                BootselDevice(
                    serial=serial,
                    device_path=dev_path,
                    mountpoint=mountpoint,
                    platform=plat,
                )
            )

        roots = [Path(r) for r in mount_roots] if mount_roots is not None else _default_linux_mount_roots()
        for root in roots:
            for candidate in _safe_iterdir(root):
                if not _is_rp2350_bootsel_dir(candidate):
                    continue
                real_mp = os.path.realpath(candidate)
                if real_mp in seen_mountpoints:
                    continue
                seen_mountpoints.add(real_mp)
                mp_str = str(candidate)
                devices.append(
                    BootselDevice(
                        serial=candidate.name,
                        device_path=mp_str,
                        mountpoint=mp_str,
                        platform=plat,
                    )
                )
        return devices

    if plat == "Darwin":
        vol_root = Path(volumes_dir)
        for candidate in _safe_iterdir(vol_root):
            if not _is_rp2350_bootsel_dir(candidate):
                continue
            real_mp = os.path.realpath(candidate)
            if real_mp in seen_mountpoints:
                continue
            seen_mountpoints.add(real_mp)
            mp_str = str(candidate)
            devices.append(
                BootselDevice(
                    serial=candidate.name,
                    device_path=mp_str,
                    mountpoint=mp_str,
                    platform=plat,
                )
            )
        return devices

    if plat == "Windows":
        drives = (
            [Path(d) for d in drive_letters]
            if drive_letters is not None
            else [Path(f"{letter}:\\") for letter in "DEFGHIJKLMNOPQRSTUVWXYZ"]
        )
        for candidate in drives:
            if not _is_rp2350_bootsel_dir(candidate):
                continue
            mp_str = str(candidate)
            if mp_str in seen_mountpoints:
                continue
            seen_mountpoints.add(mp_str)
            label = candidate.drive.rstrip(":\\") or candidate.name or mp_str
            devices.append(
                BootselDevice(
                    serial=label,
                    device_path=mp_str,
                    mountpoint=mp_str,
                    platform=plat,
                )
            )
        return devices

    return devices


def _mount_linux_bootsel(device_path: str) -> str:
    try:
        proc = subprocess.run(
            ["udisksctl", "mount", "-b", device_path, "--no-user-interaction"],
            capture_output=True,
            text=True,
            timeout=15.0,
        )
    except FileNotFoundError as exc:
        raise FlashError(
            f"Device {device_path} is not mounted and 'udisksctl' was not found. "
            f"Mount {device_path} manually (e.g. 'sudo mount {device_path} /mnt') and retry."
        ) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise FlashError(
            f"Failed to invoke udisksctl for {device_path}: {exc}. "
            f"Mount {device_path} manually and retry."
        ) from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise FlashError(
            f"Failed to mount {device_path} via udisksctl ({detail or f'exit {proc.returncode}'}). "
            f"Mount {device_path} manually and retry."
        )

    for line in proc.stdout.splitlines():
        if " at " in line:
            mountpoint = line.split(" at ", 1)[1].strip().rstrip(".")
            if mountpoint:
                return mountpoint
    raise FlashError(
        f"udisksctl succeeded for {device_path} but did not report mountpoint: {proc.stdout!r}"
    )


def _emit_progress(
    cb: Callable[[str, str], None] | None,
    stage: str,
    detail: str,
) -> None:
    if cb is not None:
        cb(stage, detail)


def flash_bootsel_device(
    dev: BootselDevice,
    uf2_bytes: bytes,
    filename: str,
    *,
    dry_run: bool = False,
    on_progress: Callable[[str, str], None] | None = None,
    wait_reboot_s: float = 5.0,
) -> dict[str, Any]:
    """Flash a verified UF2 payload onto one discovered RP2350 BOOTSEL device."""
    _emit_progress(on_progress, "verifying", f"Verifying {filename} ({len(uf2_bytes)} bytes)")
    try:
        verify_uf2(uf2_bytes)
    except Uf2Error as exc:
        raise FlashError(f"Invalid UF2 payload {filename}: {exc}") from exc

    mountpoint = dev.mountpoint
    if mountpoint is None:
        if dev.platform == "Linux" and dev.device_path:
            _emit_progress(on_progress, "mounting", f"Mounting {dev.device_path}")
            mountpoint = _mount_linux_bootsel(dev.device_path)
            dev = replace(dev, mountpoint=mountpoint)
        else:
            raise FlashError(f"BOOTSEL device {dev.serial} ({dev.device_path}) is not mounted")

    mp_path = Path(mountpoint)
    if not _is_rp2350_bootsel_dir(mp_path):
        raise FlashError(
            f"Mountpoint {mountpoint!r} does not contain a valid RP2350 INFO_UF2.TXT"
        )

    if dry_run:
        _emit_progress(on_progress, "done", f"Dry-run verified for {dev.serial} at {mountpoint}")
        return {
            "serial": dev.serial,
            "device_path": dev.device_path,
            "mountpoint": mountpoint,
            "flashed": False,
            "dry_run": True,
            "rebooted": False,
        }

    _emit_progress(on_progress, "writing", f"Writing {filename} to {mountpoint}")
    dest = mp_path / Path(filename).name
    try:
        with open(dest, "wb") as handle:
            handle.write(uf2_bytes)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                # RP2350 bootrom may reset immediately upon receiving the final UF2 block.
                pass
    except OSError as exc:
        raise FlashError(f"Failed writing UF2 to {dest}: {exc}") from exc

    if hasattr(os, "sync"):
        try:
            os.sync()
        except OSError:
            pass

    _emit_progress(on_progress, "rebooting", f"Waiting for {dev.serial} to reboot")
    deadline = time.monotonic() + max(0.0, float(wait_reboot_s))
    rebooted = False
    while True:
        info_gone = not (mp_path / "INFO_UF2.TXT").exists()
        dev_gone = dev.device_path.startswith("/dev/") and not Path(dev.device_path).exists()
        if info_gone or dev_gone:
            rebooted = True
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.1)

    _emit_progress(
        on_progress,
        "done",
        f"Flashed {dev.serial} ({'rebooted' if rebooted else 'sync complete'})",
    )
    return {
        "serial": dev.serial,
        "device_path": dev.device_path,
        "mountpoint": mountpoint,
        "flashed": True,
        "rebooted": rebooted,
    }


def flash_all(
    image: str = "radio",
    *,
    devices: list[str] | None = None,
    dry_run: bool = False,
    on_progress: Callable[[str, str, str], None] | None = None,
    wait_reboot_s: float = 5.0,
    assets_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Load and verify a bundled UF2 image once, then flash all matching BOOTSEL devices."""
    uf2_bytes, sha256_hex, filename = load_bundled_uf2(image, assets_dir=assets_dir)
    discovered = discover_bootsel_devices()
    if devices is not None:
        wanted = set(devices)
        targets = [
            dev
            for dev in discovered
            if dev.serial in wanted
            or dev.device_path in wanted
            or (dev.mountpoint is not None and dev.mountpoint in wanted)
        ]
    else:
        targets = discovered

    flashed: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for dev in targets:
        dev_cb: Callable[[str, str], None] | None = None
        if on_progress is not None:
            serial = dev.serial
            dev_cb = lambda stage, detail, _s=serial: on_progress(_s, stage, detail)
        try:
            res = flash_bootsel_device(
                dev,
                uf2_bytes,
                filename,
                dry_run=dry_run,
                on_progress=dev_cb,
                wait_reboot_s=wait_reboot_s,
            )
            flashed.append(res)
        except Exception as exc:
            failed.append(
                {
                    "serial": dev.serial,
                    "device_path": dev.device_path,
                    "mountpoint": dev.mountpoint,
                    "error": str(exc),
                }
            )

    return {
        "image": image,
        "filename": filename,
        "sha256": sha256_hex,
        "dry_run": dry_run,
        "flashed": flashed,
        "failed": failed,
    }


__all__ = [
    "BootselDevice",
    "BundledImage",
    "FlashError",
    "discover_bootsel_devices",
    "flash_all",
    "flash_bootsel_device",
    "list_bundled_images",
    "load_bundled_uf2",
]
