"""Minimal entrypoint for PyInstaller standalone binary builds."""

from __future__ import annotations

import sys
from aegis_host.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
