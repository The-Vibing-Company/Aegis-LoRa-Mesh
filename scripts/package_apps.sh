#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -z "${VERSION:-}" ]]; then
  VERSION="$(PYTHONPATH="$ROOT_DIR/host" python3 -c 'import aegis_host; print(aegis_host.__version__)')"
fi

"$ROOT_DIR/scripts/build_bundle.sh"
echo "==> Packaging release installers into dist/release/ (v${VERSION})"
python3 "$ROOT_DIR/scripts/package_apps.py" --version "$VERSION"
