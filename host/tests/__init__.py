"""Unit tests for aegis_host."""

from pathlib import Path
import sys

_HOST_ROOT = str(Path(__file__).resolve().parent.parent)
if _HOST_ROOT not in sys.path:
    sys.path.insert(0, _HOST_ROOT)
