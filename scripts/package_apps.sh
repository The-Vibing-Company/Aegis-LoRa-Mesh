#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="${VERSION:-0.1.0}"

"$ROOT_DIR/scripts/build_bundle.sh"
echo "==> Packaging release installers into dist/release/ (v${VERSION})"
python3 "$ROOT_DIR/scripts/package_apps.py" --version "$VERSION"
