"""Tests for pure-Python cross-platform RP2350 BOOTSEL flasher."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import zipfile

_HOST_ROOT = str(Path(__file__).resolve().parent.parent)
if _HOST_ROOT not in sys.path:
    sys.path.insert(0, _HOST_ROOT)

from aegis_host.flasher import (
    BootselDevice,
    FlashError,
    discover_bootsel_devices,
    flash_all,
    flash_bootsel_device,
    list_bundled_images,
    load_bundled_uf2,
)
from aegis_host.uf2 import RP2350_ARM_S_FAMILY_ID, _pack_e10_abs_block, _pack_uf2_block, verify_uf2


def _make_valid_uf2(payload: bytes = b"AEGIS-TEST") -> bytes:
    e10 = _pack_e10_abs_block()
    blk = _pack_uf2_block(
        target_addr=0x10000000,
        payload=payload,
        block_no=0,
        num_blocks=1,
        family_id=RP2350_ARM_S_FAMILY_ID,
    )
    uf2_bytes = e10 + blk
    verify_uf2(uf2_bytes)
    return uf2_bytes


class TestFlasher(unittest.TestCase):
    def test_load_bundled_uf2_and_list_images_from_repo_dist(self) -> None:
        dist_dir = Path(__file__).resolve().parents[2] / "dist"
        if not (dist_dir / "SHA256SUMS").is_file():
            self.skipTest("dist/SHA256SUMS not present")

        uf2_radio, sha_radio, fn_radio = load_bundled_uf2("radio")
        self.assertEqual(fn_radio, "aegis-radio.uf2")
        self.assertEqual(sha_radio, hashlib.sha256(uf2_radio).hexdigest())
        self.assertTrue(len(uf2_radio) > 0)

        uf2_bench, sha_bench, fn_bench = load_bundled_uf2("bench")
        uf2_bench2, sha_bench2, fn_bench2 = load_bundled_uf2("bench-noradio")
        self.assertEqual(fn_bench, "aegis-bench-noradio.uf2")
        self.assertEqual(fn_bench2, "aegis-bench-noradio.uf2")
        self.assertEqual(sha_bench, sha_bench2)
        self.assertEqual(uf2_bench, uf2_bench2)

        imgs = list_bundled_images()
        self.assertEqual([img.name for img in imgs], ["radio", "bench"])
        self.assertEqual(imgs[0].size_bytes, len(uf2_radio))
        self.assertEqual(imgs[1].size_bytes, len(uf2_bench))

    def test_load_bundled_uf2_zipapp_resources_and_error_cases(self) -> None:
        valid_uf2 = _make_valid_uf2()
        valid_sha = hashlib.sha256(valid_uf2).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # Zipapp / importlib.resources Traversable support
            zip_path = tmp_dir / "aegis.pyz"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("aegis_host/firmware_assets/aegis-radio.uf2", valid_uf2)
                zf.writestr(
                    "aegis_host/firmware_assets/SHA256SUMS",
                    f"{valid_sha}  dist/aegis-radio.uf2\n",
                )

            zip_root = zipfile.Path(zip_path) / "aegis_host"
            with mock.patch("aegis_host.flasher.resources.files", return_value=zip_root):
                loaded, sha, fn = load_bundled_uf2("radio")
                self.assertEqual(loaded, valid_uf2)
                self.assertEqual(sha, valid_sha)
                self.assertEqual(fn, "aegis-radio.uf2")
                # Optional bench image missing should not break list_bundled_images()
                imgs = list_bundled_images()
                self.assertEqual(len(imgs), 1)
                self.assertEqual(imgs[0].name, "radio")

            # Missing SHA256SUMS
            empty_dir = tmp_dir / "empty"
            empty_dir.mkdir()
            with self.assertRaises(FlashError):
                load_bundled_uf2("radio", assets_dir=empty_dir)

            # Corrupt checksum mismatch
            bad_sha_dir = tmp_dir / "bad_sha"
            bad_sha_dir.mkdir()
            (bad_sha_dir / "aegis-radio.uf2").write_bytes(valid_uf2)
            (bad_sha_dir / "SHA256SUMS").write_text(
                f"{'0' * 64}  aegis-radio.uf2\n",
                encoding="utf-8",
            )
            with self.assertRaises(FlashError):
                load_bundled_uf2("radio", assets_dir=bad_sha_dir)

            # Matching SHA256 but structurally corrupt UF2
            bad_uf2_dir = tmp_dir / "bad_uf2"
            bad_uf2_dir.mkdir()
            corrupt = b"not-a-valid-uf2" * 64
            (bad_uf2_dir / "aegis-radio.uf2").write_bytes(corrupt)
            (bad_uf2_dir / "SHA256SUMS").write_text(
                f"{hashlib.sha256(corrupt).hexdigest()}  aegis-radio.uf2\n",
                encoding="utf-8",
            )
            with self.assertRaises(FlashError):
                load_bundled_uf2("radio", assets_dir=bad_uf2_dir)

            # Unknown image name
            with self.assertRaises(FlashError):
                load_bundled_uf2("unknown-img", assets_dir=bad_sha_dir)

    def test_discover_bootsel_devices_cross_platform_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # Linux: by-id + mount root deduplication
            by_id_dir = tmp_dir / "by-id"
            by_id_dir.mkdir()
            real_dev = tmp_dir / "sda1"
            real_dev.write_text("", encoding="utf-8")
            (by_id_dir / "usb-RPI_RP2350_E0C91234ABCD-0:0-part1").symlink_to(real_dev)
            (by_id_dir / "usb-Other_Device-0:0-part1").symlink_to(real_dev)

            mount_root = tmp_dir / "run_media_user"
            rp_mount = mount_root / "RP2350"
            rp_mount.mkdir(parents=True)
            (rp_mount / "INFO_UF2.TXT").write_text(
                "UF2 Bootloader v1.0\nModel: Raspberry Pi RP2350\nBoard-ID: RP2350\n",
                encoding="utf-8",
            )
            other_mount = mount_root / "USB_STICK"
            other_mount.mkdir()
            (other_mount / "INFO_UF2.TXT").write_text("Model: STM32\n", encoding="utf-8")

            # Deduplicated when find_mountpoint_fn returns the same mountpoint
            devs_dedup = discover_bootsel_devices(
                platform_name="Linux",
                by_id_dir=by_id_dir,
                mount_roots=[mount_root],
                find_mountpoint_fn=lambda _d: str(rp_mount),
            )
            self.assertEqual(len(devs_dedup), 1)
            self.assertEqual(devs_dedup[0].serial, "E0C91234ABCD")
            self.assertEqual(devs_dedup[0].mountpoint, str(rp_mount))
            self.assertEqual(devs_dedup[0].platform, "Linux")

            # Unmounted by-id + separate mounted directory
            devs_both = discover_bootsel_devices(
                platform_name="Linux",
                by_id_dir=by_id_dir,
                mount_roots=[mount_root],
                find_mountpoint_fn=lambda _d: None,
            )
            self.assertEqual(len(devs_both), 2)
            self.assertIsNone(devs_both[0].mountpoint)
            self.assertEqual(devs_both[1].mountpoint, str(rp_mount))

            # macOS (Darwin)
            vols = tmp_dir / "Volumes"
            (vols / "RP2350").mkdir(parents=True)
            (vols / "RP2350" / "INFO_UF2.TXT").write_text("Board-ID: RP2350\n", encoding="utf-8")
            (vols / "Macintosh HD").mkdir(parents=True)
            mac_devs = discover_bootsel_devices(platform_name="Darwin", volumes_dir=vols)
            self.assertEqual(len(mac_devs), 1)
            self.assertEqual(mac_devs[0].platform, "Darwin")
            self.assertEqual(mac_devs[0].mountpoint, str(vols / "RP2350"))

            # Windows
            drive_e = tmp_dir / "E_drive"
            drive_f = tmp_dir / "F_drive"
            drive_e.mkdir()
            drive_f.mkdir()
            (drive_e / "INFO_UF2.TXT").write_text("Model: Raspberry Pi RP2350\n", encoding="utf-8")
            win_devs = discover_bootsel_devices(
                platform_name="Windows",
                drive_letters=[str(drive_e), str(drive_f)],
            )
            self.assertEqual(len(win_devs), 1)
            self.assertEqual(win_devs[0].platform, "Windows")
            self.assertEqual(win_devs[0].mountpoint, str(drive_e))

    def test_flash_bootsel_device_dry_run_real_write_and_reboot(self) -> None:
        valid_uf2 = _make_valid_uf2()
        with tempfile.TemporaryDirectory() as tmp:
            mp = Path(tmp) / "RP2350"
            mp.mkdir()
            info_file = mp / "INFO_UF2.TXT"
            info_file.write_text("Model: Raspberry Pi RP2350\n", encoding="utf-8")

            dev = BootselDevice(
                serial="SER123",
                device_path=str(mp),
                mountpoint=str(mp),
                platform="Linux",
            )

            dry_stages: list[str] = []
            dry_res = flash_bootsel_device(
                dev,
                valid_uf2,
                "aegis-radio.uf2",
                dry_run=True,
                on_progress=lambda st, _d: dry_stages.append(st),
            )
            self.assertFalse(dry_res["flashed"])
            self.assertTrue(dry_res["dry_run"])
            self.assertFalse((mp / "aegis-radio.uf2").exists())
            self.assertEqual(dry_stages, ["verifying", "done"])

            # Real write + simulated reboot disconnect
            def _simulate_reboot() -> None:
                time.sleep(0.1)
                if info_file.exists():
                    info_file.unlink()

            t = threading.Thread(target=_simulate_reboot, daemon=True)
            t.start()
            stages: list[str] = []
            res = flash_bootsel_device(
                dev,
                valid_uf2,
                "aegis-radio.uf2",
                dry_run=False,
                on_progress=lambda st, _d: stages.append(st),
                wait_reboot_s=2.0,
            )
            t.join(timeout=2.0)

            self.assertTrue(res["flashed"])
            self.assertTrue(res["rebooted"])
            self.assertEqual(stages, ["verifying", "writing", "rebooting", "done"])
            self.assertEqual((mp / "aegis-radio.uf2").read_bytes(), valid_uf2)

            # Missing INFO_UF2.TXT after reboot -> FlashError
            with self.assertRaises(FlashError):
                flash_bootsel_device(dev, valid_uf2, "aegis-radio.uf2", wait_reboot_s=0.1)

    def test_flash_bootsel_device_linux_udisksctl_mount(self) -> None:
        valid_uf2 = _make_valid_uf2()
        with tempfile.TemporaryDirectory() as tmp:
            mp = Path(tmp) / "RP2350"
            mp.mkdir()
            (mp / "INFO_UF2.TXT").write_text("Model: Raspberry Pi RP2350\n", encoding="utf-8")

            dev = BootselDevice(
                serial="E0C999",
                device_path="/dev/sdb1",
                mountpoint=None,
                platform="Linux",
            )

            stages: list[str] = []
            fake_proc = mock.Mock(
                returncode=0,
                stdout=f"Mounted /dev/sdb1 at {mp}.\n",
                stderr="",
            )
            with mock.patch("aegis_host.flasher.subprocess.run", return_value=fake_proc) as m_run:
                res = flash_bootsel_device(
                    dev,
                    valid_uf2,
                    "aegis-radio.uf2",
                    on_progress=lambda st, _d: stages.append(st),
                    wait_reboot_s=0.05,
                )
            m_run.assert_called_once_with(
                ["udisksctl", "mount", "-b", "/dev/sdb1", "--no-user-interaction"],
                capture_output=True,
                text=True,
                timeout=15.0,
            )
            self.assertTrue(res["flashed"])
            self.assertEqual(res["mountpoint"], str(mp))
            self.assertIn("mounting", stages)
            self.assertEqual((mp / "aegis-radio.uf2").read_bytes(), valid_uf2)

            # Actionable error when udisksctl is missing
            with mock.patch("aegis_host.flasher.subprocess.run", side_effect=FileNotFoundError):
                with self.assertRaises(FlashError) as ctx:
                    flash_bootsel_device(dev, valid_uf2, "aegis-radio.uf2")
                self.assertIn("udisksctl", str(ctx.exception))

    def test_flash_all_filters_devices_and_captures_failures(self) -> None:
        valid_uf2 = _make_valid_uf2()
        valid_sha = hashlib.sha256(valid_uf2).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            assets = tmp_dir / "assets"
            assets.mkdir()
            (assets / "aegis-radio.uf2").write_bytes(valid_uf2)
            (assets / "SHA256SUMS").write_text(
                f"{valid_sha}  aegis-radio.uf2\n",
                encoding="utf-8",
            )

            mp1 = tmp_dir / "dev1"
            mp1.mkdir()
            (mp1 / "INFO_UF2.TXT").write_text("RP2350\n", encoding="utf-8")

            mp2 = tmp_dir / "dev2"
            mp2.mkdir()  # Missing INFO_UF2.TXT -> fails

            devs = [
                BootselDevice(serial="S1", device_path=str(mp1), mountpoint=str(mp1), platform="Linux"),
                BootselDevice(serial="S2", device_path=str(mp2), mountpoint=str(mp2), platform="Linux"),
            ]

            progress_events: list[tuple[str, str, str]] = []
            with mock.patch("aegis_host.flasher.discover_bootsel_devices", return_value=devs):
                out = flash_all(
                    "radio",
                    on_progress=lambda ser, st, det: progress_events.append((ser, st, det)),
                    wait_reboot_s=0.05,
                    assets_dir=assets,
                )
            self.assertEqual(out["image"], "radio")
            self.assertEqual(out["sha256"], valid_sha)
            self.assertEqual(len(out["flashed"]), 1)
            self.assertEqual(out["flashed"][0]["serial"], "S1")
            self.assertEqual(len(out["failed"]), 1)
            self.assertEqual(out["failed"][0]["serial"], "S2")
            self.assertTrue(any(p[0] == "S1" and p[1] == "done" for p in progress_events))

            # Filter to S1 only
            with mock.patch("aegis_host.flasher.discover_bootsel_devices", return_value=devs):
                filtered = flash_all(
                    "radio",
                    devices=["S1"],
                    dry_run=True,
                    assets_dir=assets,
                )
            self.assertEqual(len(filtered["flashed"]), 1)
            self.assertEqual(filtered["failed"], [])


if __name__ == "__main__":
    unittest.main()
