#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SHA256SUMS_FILE="$SCRIPT_DIR/dist/SHA256SUMS"

IMAGE_NAME=""
UF2_PATH=""
DRY_RUN=0
NO_VERIFY=0
DEVICES=()

usage() {
  cat <<EOF
Usage: $(basename -- "$0") [OPTIONS] [radio|bench|bench-noradio]

Flash connected Raspberry Pi Pico 2 W (RP2350) boards in BOOTSEL mode.

Image selection:
  radio            Default. Flash dist/aegis-radio.uf2 (safe even if radio is unwired)
  bench            Flash dist/aegis-bench-noradio.uf2
  bench-noradio    Alias for bench
  --uf2 <path>     Flash an explicit .uf2 file (cannot be combined with radio/bench)

Options:
  --device <path>  Target a specific block device/partition (repeatable).
                   Default: all /dev/disk/by-id/usb-RPI_RP2350_*-0:0-part1
  --dry-run        Verify UF2/SHA-256 and list target boards without mounting or writing
  --no-verify      Skip checking dist/SHA256SUMS
  -h, --help       Show this help text

Examples:
  ./flash.sh
  ./flash.sh bench
  ./flash.sh --dry-run
  ./flash.sh --device /dev/disk/by-id/usb-RPI_RP2350_19E357DB25FB1C77-0:0-part1

Future reflashing once firmware is running (no BOOTSEL button needed):
  PYTHONPATH=host python3 -m aegis_host --port /dev/ttyACM0 bootsel
EOF
}

die() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    radio|bench|bench-noradio)
      [[ -z "$UF2_PATH" ]] || die "cannot combine '$1' with --uf2"
      [[ -z "$IMAGE_NAME" ]] || die "multiple image names specified ('$IMAGE_NAME' and '$1')"
      IMAGE_NAME="$1"
      shift
      ;;
    --uf2)
      [[ $# -ge 2 ]] || die "--uf2 requires a file path"
      [[ -z "$IMAGE_NAME" ]] || die "cannot combine --uf2 with '$IMAGE_NAME'"
      [[ -z "$UF2_PATH" ]] || die "--uf2 specified multiple times"
      UF2_PATH="$2"
      shift 2
      ;;
    --device)
      [[ $# -ge 2 ]] || die "--device requires a device path"
      DEVICES+=("$2")
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --no-verify)
      NO_VERIFY=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "unknown argument: $1 (try --help)"
      ;;
  esac
done

if [[ -z "$UF2_PATH" ]]; then
  case "${IMAGE_NAME:-radio}" in
    radio)
      UF2_PATH="$SCRIPT_DIR/dist/aegis-radio.uf2"
      ;;
    bench|bench-noradio)
      UF2_PATH="$SCRIPT_DIR/dist/aegis-bench-noradio.uf2"
      ;;
  esac
fi

[[ -f "$UF2_PATH" && -r "$UF2_PATH" && -s "$UF2_PATH" ]] || die "UF2 file missing, unreadable, or empty: $UF2_PATH"

ACTUAL_SHA256="$(sha256sum -- "$UF2_PATH" | awk '{print $1}')"
UF2_BASENAME="$(basename -- "$UF2_PATH")"

verify_sha256() {
  if [[ "$NO_VERIFY" -eq 1 ]]; then
    printf 'SHA-256 (%s): %s [verification skipped]\n' "$UF2_BASENAME" "$ACTUAL_SHA256"
    return 0
  fi

  if [[ ! -f "$SHA256SUMS_FILE" ]]; then
    printf 'SHA-256 (%s): %s [no %s found]\n' "$UF2_BASENAME" "$ACTUAL_SHA256" "$SHA256SUMS_FILE"
    return 0
  fi

  local expected="" line hash path
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ -z "$line" || "$line" == \#* ]] && continue
    hash="${line%%[[:space:]]*}"
    path="${line#"$hash"}"
    path="${path#"${path%%[![:space:]]*}"}"
    if [[ "$path" == "dist/$UF2_BASENAME" || "$path" == "$UF2_BASENAME" ]]; then
      expected="$hash"
      break
    fi
  done < "$SHA256SUMS_FILE"

  if [[ -z "$expected" ]]; then
    printf 'SHA-256 (%s): %s [not listed in dist/SHA256SUMS]\n' "$UF2_BASENAME" "$ACTUAL_SHA256"
    return 0
  fi

  if [[ "$ACTUAL_SHA256" != "$expected" ]]; then
    die "SHA-256 mismatch for $UF2_PATH: expected $expected, got $ACTUAL_SHA256"
  fi
  printf 'SHA-256 (%s): %s [verified]\n' "$UF2_BASENAME" "$ACTUAL_SHA256"
}

get_mountpoint() {
  local dev="$1" mnt=""
  if command -v findmnt >/dev/null 2>&1; then
    mnt="$(findmnt -rn -o TARGET -- "$dev" 2>/dev/null | head -n 1 || true)"
  fi
  if [[ -z "$mnt" ]] && command -v lsblk >/dev/null 2>&1; then
    mnt="$(lsblk -no MOUNTPOINT -- "$dev" 2>/dev/null | head -n 1 || true)"
  fi
  printf '%s' "$mnt"
}

extract_serial() {
  local dev="$1" base
  base="$(basename -- "$dev")"
  if [[ "$base" =~ ^usb-RPI_RP2350_([^-]+)-0:0-part1$ ]]; then
    printf '%s' "${BASH_REMATCH[1]}"
  else
    printf '%s' "$base"
  fi
}

flash_one() {
  local dev="$1" serial="$2" mnt="" udisks_out="" used_sudo=0 tmp_mnt=""

  if [[ ! -b "$dev" ]]; then
    printf 'FAIL [%s]: not a block device: %s\n' "$serial" "$dev" >&2
    return 1
  fi

  mnt="$(get_mountpoint "$dev")"
  if [[ -z "$mnt" ]]; then
    if command -v udisksctl >/dev/null 2>&1; then
      if ! udisks_out="$(udisksctl mount -b "$dev" --no-user-interaction 2>&1)"; then
        printf 'FAIL [%s]: udisksctl mount failed: %s\n' "$serial" "$udisks_out" >&2
        return 1
      fi
      mnt="$(get_mountpoint "$dev")"
      if [[ -z "$mnt" && "$udisks_out" =~ [[:space:]]at[[:space:]](.+)$ ]]; then
        mnt="${BASH_REMATCH[1]}"
        mnt="${mnt%.}"
      fi
    else
      tmp_mnt="$(mktemp -d)"
      if ! sudo mount -- "$dev" "$tmp_mnt"; then
        rmdir -- "$tmp_mnt" 2>/dev/null || true
        printf 'FAIL [%s]: sudo mount failed for %s\n' "$serial" "$dev" >&2
        return 1
      fi
      mnt="$tmp_mnt"
      used_sudo=1
    fi
  fi

  if [[ -z "$mnt" || ! -d "$mnt" ]]; then
    [[ -n "$tmp_mnt" ]] && rmdir -- "$tmp_mnt" 2>/dev/null || true
    printf 'FAIL [%s]: could not determine mountpoint for %s\n' "$serial" "$dev" >&2
    return 1
  fi

  if [[ ! -f "$mnt/INFO_UF2.TXT" ]]; then
    printf 'FAIL [%s]: %s does not contain INFO_UF2.TXT (refusing to write)\n' "$serial" "$mnt" >&2
    if [[ "$used_sudo" -eq 1 ]]; then
      sudo umount -- "$mnt" 2>/dev/null || true
      rmdir -- "$mnt" 2>/dev/null || true
    fi
    return 1
  fi

  printf 'Flashing [%s] (%s -> %s) ... ' "$serial" "$dev" "$mnt"
  if [[ "$used_sudo" -eq 1 ]]; then
    if ! sudo cp -- "$UF2_PATH" "$mnt/"; then
      printf 'FAILED\n'
      sudo umount -- "$mnt" 2>/dev/null || true
      rmdir -- "$mnt" 2>/dev/null || true
      return 1
    fi
  else
    if ! cp -- "$UF2_PATH" "$mnt/"; then
      printf 'FAILED\n'
      return 1
    fi
  fi

  sync

  local rebooted=0 attempt=0
  while [[ "$attempt" -lt 16 ]]; do
    if [[ ! -e "$dev" ]]; then
      rebooted=1
      break
    fi
    sleep 0.25
    ((attempt += 1))
  done

  if [[ "$used_sudo" -eq 1 ]]; then
    sudo umount -- "$mnt" 2>/dev/null || true
    rmdir -- "$mnt" 2>/dev/null || true
  fi

  if [[ "$rebooted" -eq 1 ]]; then
    printf 'OK (rebooted into firmware)\n'
    return 0
  fi

  printf 'WARNING: BOOTSEL device still present after 4s (check UF2/board)\n' >&2
  return 1
}

verify_sha256

if [[ ${#DEVICES[@]} -eq 0 ]]; then
  shopt -s nullglob
  DEVICES=(/dev/disk/by-id/usb-RPI_RP2350_*-0:0-part1)
  shopt -u nullglob
fi

if [[ ${#DEVICES[@]} -eq 0 ]]; then
  die "no RP2350 BOOTSEL partitions found under /dev/disk/by-id/usb-RPI_RP2350_*-0:0-part1"
fi

printf 'Target UF2: %s\n' "$UF2_PATH"
printf 'Detected RP2350 BOOTSEL device(s): %d\n' "${#DEVICES[@]}"

if [[ "$DRY_RUN" -eq 1 ]]; then
  for dev in "${DEVICES[@]}"; do
    serial="$(extract_serial "$dev")"
    mnt="$(get_mountpoint "$dev")"
    if [[ -n "$mnt" ]]; then
      printf '  [dry-run] %s (%s) [already mounted at %s] <- %s\n' "$serial" "$dev" "$mnt" "$UF2_BASENAME"
    else
      printf '  [dry-run] %s (%s) <- %s\n' "$serial" "$dev" "$UF2_BASENAME"
    fi
  done
  exit 0
fi

flashed=0
failed=0
for dev in "${DEVICES[@]}"; do
  serial="$(extract_serial "$dev")"
  if flash_one "$dev" "$serial"; then
    ((flashed += 1))
  else
    ((failed += 1))
  fi
done

printf 'Summary: %d flashed, %d failed\n' "$flashed" "$failed"
if [[ "$flashed" -gt 0 ]]; then
  printf 'Boards should appear as /dev/ttyACM* within a few seconds.\n'
  printf 'To re-enter BOOTSEL later without pressing the button:\n'
  printf '  PYTHONPATH=host python3 -m aegis_host --port /dev/ttyACM0 bootsel\n'
fi

[[ "$failed" -eq 0 ]]
