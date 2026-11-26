#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
DIST_DIR="$ROOT_DIR/dist"
WEB_DIR="$ROOT_DIR/web"
HOST_PKG="$ROOT_DIR/host/aegis_host"
OUT_APP="$DIST_DIR/aegis-lora"

echo "==> 1/4 Building SolidJS 2.0 frontend bundle (web/dist)"
(cd "$WEB_DIR" && npx tsc --noEmit && npm run build)

echo "==> 2/4 Verifying firmware UF2 artifacts"
[[ -f "$DIST_DIR/aegis-radio.uf2" ]] || { echo "Missing $DIST_DIR/aegis-radio.uf2" >&2; exit 1; }
[[ -f "$DIST_DIR/aegis-bench-noradio.uf2" ]] || { echo "Missing $DIST_DIR/aegis-bench-noradio.uf2" >&2; exit 1; }
[[ -f "$DIST_DIR/SHA256SUMS" ]] || { echo "Missing $DIST_DIR/SHA256SUMS" >&2; exit 1; }
PYTHONPATH="$ROOT_DIR/host" python3 -m aegis_host uf2 --verify-only "$DIST_DIR/aegis-radio.uf2" >/dev/null
PYTHONPATH="$ROOT_DIR/host" python3 -m aegis_host uf2 --verify-only "$DIST_DIR/aegis-bench-noradio.uf2" >/dev/null

echo "==> 3/4 Staging single-file zipapp"
STAGE_DIR="$(mktemp -d)"
trap 'rm -rf -- "$STAGE_DIR"' EXIT

mkdir -p "$STAGE_DIR/aegis_host/web_assets" "$STAGE_DIR/aegis_host/firmware_assets"
cp "$HOST_PKG"/*.py "$STAGE_DIR/aegis_host/"
cp -R "$WEB_DIR/dist/." "$STAGE_DIR/aegis_host/web_assets/"
cp "$DIST_DIR/aegis-radio.uf2" "$STAGE_DIR/aegis_host/firmware_assets/"
cp "$DIST_DIR/aegis-bench-noradio.uf2" "$STAGE_DIR/aegis_host/firmware_assets/"
cp "$DIST_DIR/SHA256SUMS" "$STAGE_DIR/aegis_host/firmware_assets/"

cat > "$STAGE_DIR/__main__.py" <<'EOF'
import sys
from aegis_host.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
EOF

echo "==> 4/4 Packaging single-file executable dist/aegis-lora"
python3 -m zipapp "$STAGE_DIR" -p "/usr/bin/env python3" -c -o "$OUT_APP"
chmod +x "$OUT_APP"
sha256sum "$OUT_APP" > "$DIST_DIR/aegis-lora.sha256"

ls -lh "$OUT_APP"
cat "$DIST_DIR/aegis-lora.sha256"
