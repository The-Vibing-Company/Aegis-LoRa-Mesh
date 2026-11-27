"""Unit tests for the SHA-256 verified AEGIS-LoRa OTA updater and API endpoints."""

from __future__ import annotations

import hashlib
import http.server
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
import zipapp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aegis_host import AegisApiClient, AegisApiServer, BoardRegistry
from aegis_host.updater import (
    UpdateError,
    apply_ota_update,
    check_for_update,
    detect_install_info,
    is_newer_version,
    parse_semver,
    parse_sha256sums,
    validate_repo,
)


def _make_sample_zipapp(version_label: str) -> bytes:
    buf = io.BytesIO()
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp) / "stage"
        stage.mkdir()
        (stage / "__main__.py").write_text(
            "import sys\n"
            "if '--help' in sys.argv:\n"
            "    print('aegis test binary help')\n"
            "elif '--version' in sys.argv:\n"
            f"    print('aegis-lora {version_label}')\n",
            encoding="utf-8",
        )
        out = Path(tmp) / "app.pyz"
        zipapp.create_archive(stage, target=out, interpreter="/usr/bin/env python3", compressed=True)
        return out.read_bytes()


class _MockReleaseServer:
    def __init__(
        self,
        *,
        tag: str,
        asset_bytes: bytes,
        sums_text: str | None = None,
    ) -> None:
        self.tag = tag
        self.asset_bytes = asset_bytes
        digest = hashlib.sha256(asset_bytes).hexdigest()
        self.sums_text = (
            sums_text
            if sums_text is not None
            else f"{digest}  aegis-lora\n"
        )
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                base_url = f"http://127.0.0.1:{outer.port}"
                if self.path == "/repos/test-owner/AEGIS-LoRa/releases/latest":
                    payload = json.dumps(
                        {
                            "tag_name": outer.tag,
                            "html_url": f"https://github.com/test-owner/AEGIS-LoRa/releases/tag/{outer.tag}",
                            "body": "Security fixes & OTA updater",
                            "published_at": "2026-11-27T12:00:00Z",
                            "assets": [
                                {
                                    "name": "aegis-lora",
                                    "size": len(outer.asset_bytes),
                                    "browser_download_url": f"{base_url}/download/aegis-lora",
                                },
                                {
                                    "name": "SHA256SUMS.txt",
                                    "size": len(outer.sums_text.encode("utf-8")),
                                    "browser_download_url": f"{base_url}/download/SHA256SUMS.txt",
                                },
                            ],
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if self.path == "/download/aegis-lora":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(outer.asset_bytes)))
                    self.end_headers()
                    self.wfile.write(outer.asset_bytes)
                    return
                if self.path == "/download/SHA256SUMS.txt":
                    raw = outer.sums_text.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._srv.server_address[1])
        self._thr = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self) -> _MockReleaseServer:
        self._thr.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._srv.shutdown()
        self._srv.server_close()
        self._thr.join(timeout=2.0)


class UpdaterTests(unittest.TestCase):
    def test_semver_and_sha256sums_helpers(self) -> None:
        self.assertGreater(parse_semver("v0.2.0"), parse_semver("0.2.0-rc1"))
        self.assertTrue(is_newer_version("v0.2.0", "0.1.0"))
        self.assertFalse(is_newer_version("v0.1.0", "0.1.0"))
        self.assertFalse(is_newer_version("v0.0.9", "0.1.0"))

        sums = parse_sha256sums(
            f"{'aa' * 32}  dist/aegis-lora\n{'bb' * 32} *SHA256SUMS.txt\ninvalid line\n"
        )
        self.assertEqual(sums["aegis-lora"], "aa" * 32)
        self.assertEqual(sums["SHA256SUMS.txt"], "bb" * 32)

        self.assertEqual(validate_repo("owner/AEGIS-LoRa"), "owner/AEGIS-LoRa")
        with self.assertRaises(UpdateError):
            validate_repo("not a repo!!")

        info = detect_install_info()
        self.assertEqual(info["install_kind"], "source")
        self.assertFalse(info["can_self_update"])

    def test_ota_check_verify_and_atomic_replace(self) -> None:
        old_bytes = _make_sample_zipapp("0.1.0")
        new_bytes = _make_sample_zipapp("9.9.9")

        with _MockReleaseServer(tag="v9.9.9", asset_bytes=new_bytes) as srv:
            api_base = f"http://127.0.0.1:{srv.port}"
            chk = check_for_update(
                repo="test-owner/AEGIS-LoRa",
                current_version="0.1.0",
                api_base_url=api_base,
            )
            self.assertTrue(chk["update_available"])
            self.assertEqual(chk["tag"], "v9.9.9")
            self.assertEqual(chk["asset_name"], "aegis-lora")

            with tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / "aegis-lora"
                target.write_bytes(old_bytes)
                target.chmod(0o755)

                stages: list[str] = []
                res = apply_ota_update(
                    repo="test-owner/AEGIS-LoRa",
                    target_path=target,
                    current_version="0.1.0",
                    api_base_url=api_base,
                    on_progress=lambda st, _d: stages.append(st),
                )
                self.assertTrue(res["updated"])
                self.assertEqual(res["new_version"], "9.9.9")
                self.assertEqual(target.read_bytes(), new_bytes)
                self.assertIn("verifying_sha256", stages)
                self.assertIn("done", stages)

                out = subprocess.check_output([sys.executable, str(target), "--version"], text=True)
                self.assertEqual(out.strip(), "aegis-lora 9.9.9")

                # Already up to date when current_version == 9.9.9
                noop = apply_ota_update(
                    repo="test-owner/AEGIS-LoRa",
                    target_path=target,
                    current_version="9.9.9",
                    api_base_url=api_base,
                )
                self.assertFalse(noop["updated"])
                self.assertTrue(noop["already_up_to_date"])

    def test_ota_rejects_sha256_mismatch_without_modifying_binary(self) -> None:
        old_bytes = _make_sample_zipapp("0.1.0")
        new_bytes = _make_sample_zipapp("9.9.9")
        bad_sums = f"{'ff' * 32}  aegis-lora\n"

        with _MockReleaseServer(tag="v9.9.9", asset_bytes=new_bytes, sums_text=bad_sums) as srv:
            api_base = f"http://127.0.0.1:{srv.port}"
            with tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / "aegis-lora"
                target.write_bytes(old_bytes)
                with self.assertRaises(UpdateError) as ctx:
                    apply_ota_update(
                        repo="test-owner/AEGIS-LoRa",
                        target_path=target,
                        current_version="0.1.0",
                        api_base_url=api_base,
                    )
                self.assertIn("SHA-256 verification failed", str(ctx.exception))
                self.assertEqual(target.read_bytes(), old_bytes)

    def test_api_update_status_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            sock_path = tmp_dir / "aegisd.sock"
            tok_path = tmp_dir / "api.token"
            registry = BoardRegistry()
            server = AegisApiServer(registry, socket_path=sock_path, token_file=tok_path, auto_hotplug=False)
            server.start()
            try:
                client = AegisApiClient(socket_path=sock_path, token_file=tok_path)
                health = client.health()
                self.assertIn("app_version", health)
                status = client.update_status()
                self.assertTrue(status["ok"])
                self.assertEqual(status["install_kind"], "source")
                self.assertIn("version", status)
            finally:
                server.shutdown()
                registry.close_all()


if __name__ == "__main__":
    unittest.main()
