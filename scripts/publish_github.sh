#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

REPO_NAME="${REPO_NAME:-AEGIS-LoRa}"
VISIBILITY="${VISIBILITY:---public}"
if [[ -z "${VERSION:-}" ]]; then
  VERSION="$(PYTHONPATH="$ROOT_DIR/host" python3 -c 'import aegis_host; print(aegis_host.__version__)')"
fi
VERSION="${VERSION#v}"
TAG="v${VERSION}"
REBUILD=0

for arg in "$@"; do
  case "$arg" in
    --rebuild) REBUILD=1 ;;
    --private) VISIBILITY="--private" ;;
    --public) VISIBILITY="--public" ;;
    *)
      echo "Unknown option: $arg (supported: --rebuild, --public, --private)" >&2
      exit 2
      ;;
  esac
done

command -v gh >/dev/null 2>&1 || {
  echo "Error: 'gh' CLI is not installed. Install from https://cli.github.com/ and run 'gh auth login'." >&2
  exit 1
}

gh auth status >/dev/null 2>&1 || {
  echo "Error: 'gh' CLI is not authenticated. Run 'gh auth login' first." >&2
  exit 1
}

if [[ "$REBUILD" -eq 1 || ! -f "dist/release/SHA256SUMS.txt" ]]; then
  VERSION="$VERSION" ./scripts/package_apps.sh
fi

git branch -M main 2>/dev/null || true

git add -A
if ! git diff --cached --quiet || ! git rev-parse --verify HEAD >/dev/null 2>&1; then
  git commit -m "AEGIS-LoRa ${TAG}: firmware, SolidJS 2.0 app, terminal TUI, and multi-platform release bundles"
fi

if ! git remote get-url origin >/dev/null 2>&1; then
  gh repo create "$REPO_NAME" "$VISIBILITY" --source=. --remote=origin --push
else
  git push -u origin main
fi

if ! git rev-parse "$TAG" >/dev/null 2>&1; then
  git tag -a "$TAG" -m "AEGIS-LoRa ${TAG}"
fi
git push origin "$TAG"

NOTES_FILE="$(mktemp)"
trap 'rm -f -- "$NOTES_FILE"' EXIT
cat > "$NOTES_FILE" <<EOF
## AEGIS-LoRa ${TAG}

Plug-and-play desktop/web app, terminal split-pane chat room, and RP2350 UF2 flasher for Raspberry Pi Pico 2 W + Adafruit RFM95W (SX1276, 915 MHz).

### Included Packages
- **Debian / Ubuntu / Raspberry Pi OS:** \`aegis-lora_${VERSION}_all.deb\`
- **Linux Portable Desktop Bundle:** \`aegis-lora-${VERSION}-linux.tar.gz\`
- **macOS Application Bundle:** \`AEGIS-LoRa-${VERSION}-macOS.zip\`
- **Windows Bundle:** \`AEGIS-LoRa-${VERSION}-Windows.zip\`
- **Universal Single-File Executable:** \`aegis-lora\` / \`aegis-lora.pyz\`
- **RP2350 Firmware UF2s:** \`aegis-radio.uf2\`, \`aegis-bench-noradio.uf2\`

Verify downloads with \`sha256sum -c SHA256SUMS.txt\`.
EOF

if gh release view "$TAG" >/dev/null 2>&1; then
  gh release upload "$TAG" dist/release/* --clobber
  gh release edit "$TAG" --title "AEGIS-LoRa ${TAG}" --notes-file "$NOTES_FILE"
else
  gh release create "$TAG" dist/release/* --title "AEGIS-LoRa ${TAG}" --notes-file "$NOTES_FILE"
fi

echo "Repository: $(gh repo view --json url -q .url)"
echo "Release:    $(gh release view "$TAG" --json url -q .url)"
