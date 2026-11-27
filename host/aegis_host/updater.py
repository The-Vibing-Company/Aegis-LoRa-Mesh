"""Zero-trust SHA-256 verified OTA updater for AEGIS-LoRa host CLI & Web App.

All network requests go directly to GitHub Releases *only* when explicitly
triggered by the user (``aegis-lora update``, ``/update``, or clicking
*Check for Updates* / *Install OTA Update* in the local Web UI). The browser
frontend never makes external network calls.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any, Callable
import zipfile
from zipimport import zipimporter

DEFAULT_UPDATE_REPO = os.environ.get("AEGIS_UPDATE_REPO") or "fedoragobrowse-design/AEGIS-LoRa"
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA256_LINE_RE = re.compile(r"^\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_MAX_SHA256SUMS_BYTES = 256 * 1024
_MAX_ASSET_BYTES = 250 * 1024 * 1024


class UpdateError(RuntimeError):
    """Raised when checking, verifying, or applying an OTA update fails."""


def _current_version() -> str:
    from . import __version__

    return __version__


def parse_semver(version: str) -> tuple[int, int, int, int, str]:
    """Parse ``vX.Y.Z[-pre]`` into a comparable tuple (stable > pre-release)."""
    clean = version.strip()
    if clean.startswith(("v", "V")):
        clean = clean[1:]
    core, sep, pre = clean.partition("-")
    parts = [p for p in core.split(".") if p != ""]
    nums: list[int] = []
    for p in parts[:3]:
        digits = "".join(ch for ch in p if ch.isdigit())
        nums.append(int(digits) if digits else 0)
    while len(nums) < 3:
        nums.append(0)
    is_stable = 1 if not sep or not pre else 0
    return (nums[0], nums[1], nums[2], is_stable, pre)


def is_newer_version(latest: str, current: str) -> bool:
    """Return True when ``latest`` represents a strictly newer semver than ``current``."""
    return parse_semver(latest) > parse_semver(current)


def validate_repo(repo: str | None) -> str:
    target = (repo or DEFAULT_UPDATE_REPO).strip()
    if not _REPO_RE.match(target):
        raise UpdateError(
            f"Invalid GitHub repository {target!r}; expected OWNER/REPO (e.g. {DEFAULT_UPDATE_REPO})"
        )
    return target


def _is_writable_target(path: Path) -> bool:
    if path.exists():
        if not os.access(path, os.W_OK):
            return False
    return os.access(path.parent, os.W_OK)


def _find_zipapp_archive() -> Path | None:
    loader = globals().get("__loader__")
    if isinstance(loader, zipimporter):
        archive = getattr(loader, "archive", None)
        if archive:
            p = Path(str(archive)).resolve()
            if p.is_file():
                return p
    here = Path(__file__).resolve()
    for parent in here.parents:
        if parent.is_file() and zipfile.is_zipfile(parent):
            return parent
    argv0 = Path(sys.argv[0]) if sys.argv else None
    if argv0 and argv0.is_file() and zipfile.is_zipfile(argv0):
        return argv0.resolve()
    return None


def detect_install_info() -> dict[str, Any]:
    """Inspect how ``aegis_host`` is running and whether it can self-update in place."""
    version = _current_version()
    if getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
        writable = _is_writable_target(exe_path)
        return {
            "version": version,
            "install_kind": "binary",
            "executable_path": str(exe_path),
            "can_self_update": writable,
            "update_hint": (
                "In-place binary OTA replacement supported."
                if writable
                else f"Run with elevated permissions or download the latest release archive to replace {exe_path}."
            ),
            "default_repo": DEFAULT_UPDATE_REPO,
        }

    zip_path = _find_zipapp_archive()
    if zip_path is not None:
        writable = _is_writable_target(zip_path)
        is_system_deb = str(zip_path).startswith("/usr/bin/") and not writable
        kind = "deb" if is_system_deb else "zipapp"
        if writable:
            hint = "In-place single-file executable OTA replacement supported (SHA-256 verified)."
        elif is_system_deb:
            hint = (
                f"Installed as system package at {zip_path}. Upgrade via `sudo apt install ./aegis-lora_<ver>_all.deb` "
                f"or run `sudo {zip_path} update --yes`."
            )
        else:
            hint = f"{zip_path} is not writable by current user; re-run with sudo (`sudo {zip_path} update`)."
        return {
            "version": version,
            "install_kind": kind,
            "executable_path": str(zip_path),
            "can_self_update": writable,
            "update_hint": hint,
            "default_repo": DEFAULT_UPDATE_REPO,
        }

    pkg_dir = Path(__file__).resolve().parents[2]
    return {
        "version": version,
        "install_kind": "source",
        "executable_path": str(pkg_dir),
        "can_self_update": False,
        "update_hint": (
            "Running from source checkout. Pull latest changes (`git pull && ./scripts/package_apps.sh`) "
            "or run the standalone `dist/release/aegis-lora` executable for OTA self-updates."
        ),
        "default_repo": DEFAULT_UPDATE_REPO,
    }


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse ``SHA256SUMS.txt`` content into ``{basename: lowercase_hex}``."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = _SHA256_LINE_RE.match(line)
        if not m:
            continue
        digest = m.group(1).lower()
        name = Path(m.group(2).strip()).name
        if name:
            out[name] = digest
    return out


def _select_release_assets(
    assets: list[dict[str, Any]],
    *,
    install_kind: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    by_name: dict[str, dict[str, Any]] = {}
    for item in assets:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            by_name[item["name"]] = item

    sums_asset = by_name.get("SHA256SUMS.txt")
    deb_asset = next((a for name, a in by_name.items() if name.endswith(".deb")), None)

    target_asset: dict[str, Any] | None = None
    if install_kind == "binary":
        sys_name = platform.system().lower()
        mach = platform.machine().lower()
        arch_tags = ["arm64", "aarch64"] if ("arm64" in mach or "aarch64" in mach) else ["x86_64", "amd64"]
        if sys_name == "linux":
            candidates = [f"aegis-lora-linux-{t}" for t in arch_tags] + ["aegis-lora-linux", "aegis-lora"]
        elif sys_name == "darwin":
            candidates = [f"aegis-lora-macos-{t}" for t in arch_tags] + ["aegis-lora-macos", "aegis-lora"]
        elif sys_name == "windows":
            candidates = ["aegis-lora-windows.exe", "aegis-lora.exe"]
        else:
            candidates = ["aegis-lora"]
        for cand in candidates:
            if cand in by_name:
                target_asset = by_name[cand]
                break
    if target_asset is None:
        for cand in ("aegis-lora", "aegis-lora.pyz"):
            if cand in by_name:
                target_asset = by_name[cand]
                break

    return target_asset, sums_asset, deb_asset


def _http_get_bytes(url: str, *, timeout_s: float, accept: str, max_bytes: int) -> bytes:
    if not (url.startswith("https://") or url.startswith("http://127.0.0.1") or url.startswith("http://localhost")):
        raise UpdateError(f"Refusing insecure non-HTTPS update URL: {url}")
    req = urllib.request.Request(
        url,
        headers={
            "Accept": accept,
            "User-Agent": f"AEGIS-LoRa/{_current_version()}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            chunks: list[bytes] = []
            total = 0
            while True:
                buf = resp.read(65536)
                if not buf:
                    break
                total += len(buf)
                if total > max_bytes:
                    raise UpdateError(f"Download exceeded safety limit ({max_bytes} bytes)")
                chunks.append(buf)
            return b"".join(chunks)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError(f"Release resource not found (HTTP 404): {url}") from exc
        raise UpdateError(f"HTTP {exc.code} fetching {url}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise UpdateError(f"Network error contacting update server: {exc.reason}") from exc


def _download_verified_file(
    url: str,
    dest_tmp: Path,
    *,
    expected_sha256: str,
    timeout_s: float,
) -> str:
    if not (url.startswith("https://") or url.startswith("http://127.0.0.1") or url.startswith("http://localhost")):
        raise UpdateError(f"Refusing insecure non-HTTPS asset URL: {url}")
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/octet-stream",
            "User-Agent": f"AEGIS-LoRa/{_current_version()}",
        },
    )
    hasher = hashlib.sha256()
    total = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            fd = os.open(dest_tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o700)
            try:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_ASSET_BYTES:
                        raise UpdateError("Release asset exceeded 250 MB safety limit")
                    hasher.update(chunk)
                    os.write(fd, chunk)
            finally:
                os.close(fd)
    except UpdateError:
        dest_tmp.unlink(missing_ok=True)
        raise
    except urllib.error.HTTPError as exc:
        dest_tmp.unlink(missing_ok=True)
        raise UpdateError(f"HTTP {exc.code} downloading update asset: {exc.reason}") from exc
    except Exception as exc:
        dest_tmp.unlink(missing_ok=True)
        raise UpdateError(f"Failed downloading update asset: {exc}") from exc

    actual = hasher.hexdigest().lower()
    if not hmac.compare_digest(actual, expected_sha256.lower()):
        dest_tmp.unlink(missing_ok=True)
        raise UpdateError(
            f"SHA-256 verification failed! Expected {expected_sha256}, got {actual}. "
            "Aborted without modifying your installation."
        )
    return actual


def check_for_update(
    *,
    repo: str | None = None,
    current_version: str | None = None,
    timeout_s: float = 12.0,
    api_base_url: str = "https://api.github.com",
) -> dict[str, Any]:
    """Query GitHub Releases ``latest`` endpoint and compare versions."""
    target_repo = validate_repo(repo)
    install = detect_install_info()
    cur_ver = (current_version or install["version"]).lstrip("vV")

    base = api_base_url.rstrip("/")
    url = f"{base}/repos/{target_repo}/releases/latest"
    raw = _http_get_bytes(
        url,
        timeout_s=timeout_s,
        accept="application/vnd.github+json",
        max_bytes=1024 * 1024,
    )
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateError(f"Invalid GitHub release JSON: {exc}") from exc
    if not isinstance(payload, dict) or not payload.get("tag_name"):
        raise UpdateError("Release response missing tag_name")

    tag = str(payload["tag_name"])
    latest_ver = tag.lstrip("vV")
    assets = payload.get("assets") if isinstance(payload.get("assets"), list) else []
    target_asset, sums_asset, deb_asset = _select_release_assets(
        assets,
        install_kind=str(install["install_kind"]),
    )

    notes_raw = str(payload.get("body") or "").strip()
    notes_preview = notes_raw[:800] + ("..." if len(notes_raw) > 800 else "")

    return {
        "ok": True,
        "repo": target_repo,
        "current_version": cur_ver,
        "latest_version": latest_ver,
        "tag": tag,
        "update_available": is_newer_version(latest_ver, cur_ver),
        "release_url": str(payload.get("html_url") or f"https://github.com/{target_repo}/releases/tag/{tag}"),
        "release_notes": notes_preview,
        "published_at": str(payload.get("published_at") or ""),
        "asset_name": target_asset.get("name") if target_asset else None,
        "asset_url": target_asset.get("browser_download_url") if target_asset else None,
        "asset_size": target_asset.get("size") if target_asset else None,
        "sha256sums_url": sums_asset.get("browser_download_url") if sums_asset else None,
        "deb_url": deb_asset.get("browser_download_url") if deb_asset else None,
        "deb_name": deb_asset.get("name") if deb_asset else None,
        "install_kind": install["install_kind"],
        "executable_path": install["executable_path"],
        "can_self_update": install["can_self_update"],
        "update_hint": install["update_hint"],
    }


def apply_ota_update(
    *,
    repo: str | None = None,
    target_path: str | Path | None = None,
    current_version: str | None = None,
    allow_downgrade: bool = False,
    force: bool = False,
    timeout_s: float = 60.0,
    api_base_url: str = "https://api.github.com",
    on_progress: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Download, SHA-256 verify, sanity-test, and atomically install an OTA update."""

    def _emit(stage: str, detail: str) -> None:
        if on_progress is not None:
            try:
                on_progress(stage, detail)
            except Exception:
                pass

    _emit("checking", "Checking GitHub Releases for latest version...")
    info = check_for_update(
        repo=repo,
        current_version=current_version,
        timeout_s=min(20.0, timeout_s),
        api_base_url=api_base_url,
    )

    if not info["update_available"] and not force and not allow_downgrade:
        _emit("done", f"Already up to date (v{info['current_version']}).")
        return {
            "ok": True,
            "updated": False,
            "already_up_to_date": True,
            "old_version": info["current_version"],
            "new_version": info["latest_version"],
            "tag": info["tag"],
            "install_kind": info["install_kind"],
            "installed_path": info["executable_path"],
            "release_url": info["release_url"],
            "restart_required": False,
        }

    dest = Path(target_path).resolve() if target_path is not None else Path(info["executable_path"]).resolve()
    if target_path is None and not info["can_self_update"]:
        raise UpdateError(str(info["update_hint"]))

    sums_url = info.get("sha256sums_url")
    asset_url = info.get("asset_url")
    asset_name = info.get("asset_name")
    if not sums_url or not asset_url or not asset_name:
        raise UpdateError(
            f"Release {info['tag']} is missing a compatible asset or SHA256SUMS.txt checksum manifest."
        )

    _emit("downloading_checksums", "Fetching SHA256SUMS.txt manifest...")
    sums_raw = _http_get_bytes(
        str(sums_url),
        timeout_s=min(20.0, timeout_s),
        accept="text/plain",
        max_bytes=_MAX_SHA256SUMS_BYTES,
    ).decode("utf-8", errors="replace")
    checksums = parse_sha256sums(sums_raw)
    expected_sha = checksums.get(str(asset_name))
    if not expected_sha:
        raise UpdateError(f"SHA256SUMS.txt does not contain an entry for {asset_name!r}")

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.parent / f".{dest.name}.ota.{os.getpid()}.tmp"
    _emit("downloading_asset", f"Downloading {asset_name} ({info['tag']})...")
    try:
        actual_sha = _download_verified_file(
            str(asset_url),
            tmp_path,
            expected_sha256=expected_sha,
            timeout_s=timeout_s,
        )
        _emit("verifying_sha256", f"SHA-256 verified ({actual_sha[:16]}...).")

        os.chmod(tmp_path, 0o755)
        is_zip = zipfile.is_zipfile(tmp_path) or str(asset_name) in ("aegis-lora", "aegis-lora.pyz")
        if is_zip:
            if not zipfile.is_zipfile(tmp_path):
                raise UpdateError("Downloaded update is not a valid zipapp archive.")
            cmd = [sys.executable, str(tmp_path), "--help"]
        else:
            cmd = [str(tmp_path), "--help"]

        _emit("verifying_binary", "Running pre-install --help sanity check...")
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            err_tail = (proc.stderr or "").strip()[:200]
            raise UpdateError(f"Downloaded binary failed --help sanity check (exit {proc.returncode}): {err_tail}")

        _emit("installing", f"Atomically replacing {dest}...")
        os.replace(tmp_path, dest)
        os.chmod(dest, 0o755)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    _emit("done", f"Installed {info['tag']} cleanly.")
    return {
        "ok": True,
        "updated": True,
        "already_up_to_date": False,
        "old_version": info["current_version"],
        "new_version": info["latest_version"],
        "tag": info["tag"],
        "asset_name": asset_name,
        "sha256": actual_sha,
        "installed_path": str(dest),
        "install_kind": info["install_kind"],
        "restart_required": True,
        "release_url": info["release_url"],
    }


__all__ = [
    "DEFAULT_UPDATE_REPO",
    "UpdateError",
    "apply_ota_update",
    "check_for_update",
    "detect_install_info",
    "is_newer_version",
    "parse_semver",
    "parse_sha256sums",
    "validate_repo",
]
