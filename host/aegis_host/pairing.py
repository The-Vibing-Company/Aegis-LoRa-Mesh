"""In-person pairing carrier, AEGIS1 codec, chunking, QR fallback, and SAS display."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any, Sequence

try:
    from PIL import Image  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional dependency
    Image = None  # type: ignore[assignment]

try:
    import zxingcpp  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional dependency
    zxingcpp = None  # type: ignore[assignment]

AEGIS_PREFIX = "AEGIS1:"
CHUNK_PREFIX = "AEGIS-CHUNK:"
PAIRING_VERSION = 2

RECORD_OFFER = 0x01
RECORD_RESPONSE = 0x02
RECORD_CONFIRM = 0x03

MLKEM_EK_LEN = 1184
MLKEM_CT_LEN = 1088
OFFER_LEN = 2 + 32 + 32 + MLKEM_EK_LEN + 32  # 1282
RESPONSE_CORE_LEN = 2 + 32 + 32 + MLKEM_CT_LEN + 32  # 1186
RESPONSE_LEN = RESPONSE_CORE_LEN + 64  # 1250
CONFIRM_LEN = 2 + 32 + 1 + 32  # 67

RECORD_SPECS: dict[int, tuple[str, int]] = {
    RECORD_OFFER: ("offer", OFFER_LEN),
    RECORD_RESPONSE: ("response", RESPONSE_LEN),
    RECORD_CONFIRM: ("confirm", CONFIRM_LEN),
}

_B64URL_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
_B64URL_VAL = {ch: idx for idx, ch in enumerate(_B64URL_ALPHABET)}
_CHUNK_RE = re.compile(r"^AEGIS-CHUNK:(\d+)/(\d+):(.*)$", re.DOTALL)

# 256-word phonetic wordlist matching crates/aegis-crypto/src/pairing.rs
SAS_WORDS: tuple[str, ...] = (
    "acorn", "adobe", "agate", "alder", "amber", "anchor", "anise", "anvil",
    "apron", "arbor", "arrow", "aspen", "atlas", "audio", "augur", "azure",
    "bacon", "badge", "balsa", "bamboo", "banjo", "barge", "basil", "basin",
    "beacon", "beech", "berry", "bevel", "birch", "bison", "blade", "blaze",
    "bloom", "bluff", "board", "boulder", "brace", "braid", "brass", "breeze",
    "brick", "briar", "brine", "brook", "brush", "bugle", "cabin", "cable",
    "cairn", "camel", "canal", "canoe", "canyon", "caper", "cargo", "carve",
    "cedar", "chalk", "champ", "chart", "chase", "chest", "chime", "chord",
    "cider", "cinder", "citron", "civic", "clamp", "clasp", "clear", "cliff",
    "cloak", "clock", "cloud", "clover", "coach", "coast", "cobra", "cobalt",
    "comet", "coral", "cornet", "cough", "covey", "craft", "crane", "crate",
    "creek", "crest", "crisp", "crown", "crypt", "cubic", "curry", "curve",
    "cycle", "cypress", "dagger", "daisy", "dance", "datum", "dawn", "delta",
    "depot", "derby", "desert", "dial", "diode", "disco", "diver", "dock",
    "dolphin", "domain", "donor", "draft", "drake", "drift", "drill", "drone",
    "druid", "dune", "duvet", "eagle", "earth", "easel", "ebony", "echo",
    "eddy", "elder", "ember", "emerald", "enamel", "epoch", "equal", "equip",
    "ermine", "etch", "event", "ever", "exile", "fable", "facet", "falcon",
    "farad", "feast", "fern", "ferry", "fiber", "field", "finch", "fjord",
    "flame", "flank", "flare", "flask", "flint", "float", "flock", "flora",
    "flute", "focus", "forge", "fort", "fossil", "foster", "fountain", "frame",
    "frost", "fudge", "fuel", "funnel", "fusion", "gable", "gale", "galley",
    "gamma", "garden", "garnet", "gauge", "gavel", "gazebo", "gecko", "geyser",
    "giant", "ginger", "glade", "glass", "gleam", "glide", "globe", "gloom",
    "glove", "gnome", "gold", "gorge", "grain", "grand", "granite", "grape",
    "graph", "gravel", "green", "grid", "grit", "grove", "guard", "guide",
    "guild", "gully", "gusto", "habit", "halo", "harbor", "harp", "haven",
    "hawk", "hazel", "hearth", "heath", "helix", "helm", "heron", "hickory",
    "hill", "hinge", "hobby", "hollow", "holly", "honey", "horizon", "horn",
    "hound", "hover", "humble", "humor", "huron", "husky", "hydra", "hyena",
    "iceberg", "icicle", "ideal", "igloo", "image", "impala", "index", "indigo",
    "infix", "ingot", "inlet", "inner", "input", "iron", "island", "ivory",
)
_SAS_WORD_SET = frozenset(SAS_WORDS)


class PairingFormatError(ValueError):
    """Raised when an AEGIS1 record, chunk, or carrier file is malformed."""


class QrUnavailableError(RuntimeError):
    """Raised when optional ``pillow`` / ``zxing-cpp`` QR dependencies are missing."""


@dataclass(frozen=True, slots=True)
class PairingRecord:
    """Decoded AEGIS1 pairing record."""

    record_type: int
    kind: str
    version: int
    raw: bytes
    fields: dict[str, bytes | int]


def _parse_record_bytes(raw: bytes) -> PairingRecord:
    if len(raw) < 2:
        raise PairingFormatError("Pairing record too short")
    record_type = raw[0]
    version = raw[1]
    if record_type not in RECORD_SPECS:
        raise PairingFormatError(f"Unknown pairing record type: 0x{record_type:02x}")
    kind, expected_len = RECORD_SPECS[record_type]
    if version != PAIRING_VERSION:
        raise PairingFormatError(
            f"Unsupported pairing version {version} (expected {PAIRING_VERSION})"
        )
    if len(raw) != expected_len:
        raise PairingFormatError(
            f"Invalid {kind} length {len(raw)} B (expected {expected_len} B)"
        )

    if record_type == RECORD_OFFER:
        fields: dict[str, bytes | int] = {
            "ed25519_pub": raw[2:34],
            "x25519_pub": raw[34:66],
            "mlkem_ek": raw[66 : 66 + MLKEM_EK_LEN],
            "nonce": raw[66 + MLKEM_EK_LEN :],
        }
    elif record_type == RECORD_RESPONSE:
        fields = {
            "ed25519_pub": raw[2:34],
            "x25519_pub": raw[34:66],
            "mlkem_ct": raw[66 : 66 + MLKEM_CT_LEN],
            "nonce": raw[66 + MLKEM_CT_LEN : RESPONSE_CORE_LEN],
            "sig": raw[RESPONSE_CORE_LEN:],
        }
    else:
        role = raw[34]
        if role not in (0, 1):
            raise PairingFormatError(f"Invalid confirm role byte: {role}")
        fields = {
            "transcript": raw[2:34],
            "role": role,
            "mac": raw[35:67],
        }

    return PairingRecord(
        record_type=record_type,
        kind=kind,
        version=version,
        raw=raw,
        fields=fields,
    )


def encode_aegis1_record(raw: bytes) -> str:
    """Validate raw pairing record bytes and encode as unpadded ``AEGIS1:...`` base64url."""
    _parse_record_bytes(raw)
    b64 = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"{AEGIS_PREFIX}{b64}"


def decode_aegis1_record(aegis_str: str) -> PairingRecord:
    """Validate an ``AEGIS1:`` unpadded base64url string and decode its record."""
    trimmed = aegis_str.strip()
    if not trimmed.startswith(AEGIS_PREFIX):
        raise PairingFormatError(f"Expected {AEGIS_PREFIX!r} prefix")
    body = trimmed[len(AEGIS_PREFIX) :]
    if not body or len(body) % 4 == 1:
        raise PairingFormatError("Invalid unpadded base64url length")

    for ch in body:
        if ch not in _B64URL_VAL:
            raise PairingFormatError(f"Invalid base64url character {ch!r} in AEGIS1 payload")

    rem = len(body) % 4
    if rem == 3 and (_B64URL_VAL[body[-1]] & 0x03) != 0:
        raise PairingFormatError("Non-canonical trailing bits in base64url payload")
    if rem == 2 and (_B64URL_VAL[body[-1]] & 0x0F) != 0:
        raise PairingFormatError("Non-canonical trailing bits in base64url payload")

    padded = body + ("=" * ((4 - rem) % 4))
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    return _parse_record_bytes(raw)


def chunk_aegis_string(aegis_str: str, *, max_chunk_chars: int = 600) -> list[str]:
    """Split a validated ``AEGIS1:...`` string into ``AEGIS-CHUNK:i/N:...`` frames."""
    if max_chunk_chars < 16:
        raise ValueError("max_chunk_chars must be >= 16")
    decode_aegis1_record(aegis_str)
    trimmed = aegis_str.strip()
    slices = [
        trimmed[i : i + max_chunk_chars]
        for i in range(0, len(trimmed), max_chunk_chars)
    ]
    total = len(slices)
    return [f"{CHUNK_PREFIX}{idx}/{total}:{part}" for idx, part in enumerate(slices, start=1)]


class ChunkReassembler:
    """Stateful reassembler for multi-part ``AEGIS-CHUNK:i/N:...`` QR payloads."""

    def __init__(self) -> None:
        self._total: int | None = None
        self._parts: dict[int, str] = {}

    @property
    def total(self) -> int | None:
        return self._total

    @property
    def received_count(self) -> int:
        return len(self._parts)

    @property
    def is_complete(self) -> bool:
        return self._total is not None and len(self._parts) == self._total

    @property
    def missing_indices(self) -> list[int]:
        if self._total is None:
            return []
        return [idx for idx in range(1, self._total + 1) if idx not in self._parts]

    def add_chunk(self, payload: str) -> bool:
        """Add one chunk (or a single ``AEGIS1:`` payload). Returns True when complete."""
        stripped = payload.strip()
        if stripped.startswith(AEGIS_PREFIX):
            decode_aegis1_record(stripped)
            if self._total is not None and (self._total != 1 or self._parts.get(1) not in (None, stripped)):
                raise PairingFormatError("Conflicting unchunked AEGIS1 payload")
            self._total = 1
            self._parts[1] = stripped
            return True

        match = _CHUNK_RE.match(stripped)
        if match is None:
            raise PairingFormatError("Expected AEGIS-CHUNK:<idx>/<total>:<data> or AEGIS1:<data>")

        idx = int(match.group(1))
        total = int(match.group(2))
        data = match.group(3)
        if total < 1 or idx < 1 or idx > total:
            raise PairingFormatError(f"Invalid chunk index {idx}/{total}")
        if not data:
            raise PairingFormatError(f"Empty data in chunk {idx}/{total}")

        if self._total is None:
            self._total = total
        elif self._total != total:
            raise PairingFormatError(
                f"Mismatched chunk total {total} (expected {self._total})"
            )

        existing = self._parts.get(idx)
        if existing is not None and existing != data:
            raise PairingFormatError(f"Conflicting data for chunk {idx}/{total}")
        self._parts[idx] = data
        return self.is_complete

    def reassemble(self) -> str:
        """Return the validated reassembled ``AEGIS1:...`` string."""
        if not self.is_complete or self._total is None:
            missing = self.missing_indices
            raise PairingFormatError(f"Incomplete chunk set; missing chunks: {missing}")
        joined = "".join(self._parts[idx] for idx in range(1, self._total + 1))
        decode_aegis1_record(joined)
        return joined


def reassemble_aegis_chunks(chunks: Sequence[str]) -> str:
    """Reassemble and validate a sequence of ``AEGIS-CHUNK:`` or ``AEGIS1:`` strings."""
    if not chunks:
        raise PairingFormatError("No pairing chunks supplied")
    reassembler = ChunkReassembler()
    for chunk in chunks:
        reassembler.add_chunk(chunk)
    return reassembler.reassemble()


def export_aegis_file(
    path: str | Path,
    aegis_str: str,
    *,
    as_json: bool = True,
    sas_words: Sequence[str] | None = None,
    fingerprint_hex: str | None = None,
) -> Path:
    """Export a validated ``AEGIS1:`` payload to a local ``.aegis`` JSON or text file."""
    record = decode_aegis1_record(aegis_str)
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    cleaned = aegis_str.strip()
    if as_json:
        doc: dict[str, Any] = {
            "format": "aegis-pairing-v1",
            "kind": record.kind,
            "version": record.version,
            "payload": cleaned,
        }
        if sas_words is not None:
            doc["sas_words"] = list(sas_words)
        if fingerprint_hex is not None:
            doc["fingerprint_hex"] = fingerprint_hex
        dest.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    else:
        dest.write_text(cleaned + "\n", encoding="utf-8")
    return dest


def import_aegis_file(path: str | Path) -> str:
    """Load and validate an ``AEGIS1:`` payload from a local ``.aegis`` JSON or text file."""
    src = Path(path)
    raw_text = src.read_text(encoding="utf-8").strip()
    if raw_text.startswith("{"):
        try:
            doc = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise PairingFormatError(f"Invalid JSON in {src}: {exc}") from exc
        if not isinstance(doc, dict) or not isinstance(doc.get("payload"), str):
            raise PairingFormatError(f"Missing string 'payload' field in {src}")
        payload = doc["payload"].strip()
    else:
        payload = raw_text
    decode_aegis1_record(payload)
    return payload


def format_sas_banner(
    sas_words: Sequence[str],
    *,
    fingerprint_hex: str | None = None,
    peer_label: str | None = None,
    strict_wordlist: bool = False,
) -> str:
    """Format a prominent 6-word spoken SAS verification banner."""
    words = [w.strip().lower() for w in sas_words]
    if len(words) != 6 or any(not w for w in words):
        raise PairingFormatError(f"Expected 6 non-empty SAS words, got {len(words)}")
    if strict_wordlist:
        unknown = [w for w in words if w not in _SAS_WORD_SET]
        if unknown:
            raise PairingFormatError(f"Words not in AEGIS SAS wordlist: {unknown}")

    numbered = "  ".join(f"{idx}.{word.upper()}" for idx, word in enumerate(words, start=1))
    lines = [
        "IN-PERSON SPOKEN SAS VERIFICATION (COMPARE ALOUD!)",
    ]
    if peer_label:
        lines.append(f"Peer: {peer_label}")
    lines.append(f"SAS : {numbered}")
    if fingerprint_hex:
        lines.append(f"FP  : {fingerprint_hex}")
    lines.append("ABORT IMMEDIATELY IF ANY WORD DIFFERS ON EITHER BOARD.")

    width = max(len(line) for line in lines) + 4
    border = "+" + ("-" * (width - 2)) + "+"
    boxed = [border]
    for line in lines:
        boxed.append(f"| {line.ljust(width - 4)} |")
    boxed.append(border)
    return "\n".join(boxed)


def qr_backends_available() -> bool:
    """Return True if optional ``pillow`` and ``zxing-cpp`` packages are installed."""
    return Image is not None and zxingcpp is not None


def _require_qr_backends() -> None:
    if not qr_backends_available():
        raise QrUnavailableError(
            "QR support requires optional `pillow` and `zxing-cpp` packages "
            "(`pip install 'aegis_host[qr]'`); use `.aegis` file carrier as fallback."
        )


def write_qr_pngs(
    aegis_str: str,
    out_dir: str | Path,
    *,
    prefix: str = "aegis_qr",
    max_chunk_chars: int = 600,
    scale: int = 6,
) -> list[Path]:
    """Encode an ``AEGIS1:`` record into one or more QR PNG files."""
    _require_qr_backends()
    chunks = chunk_aegis_string(aegis_str, max_chunk_chars=max_chunk_chars)
    dest_dir = Path(out_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    total = len(chunks)
    for idx, chunk in enumerate(chunks, start=1):
        barcode = zxingcpp.write_barcode(zxingcpp.BarcodeFormat.QRCode, chunk)
        img = Image.fromarray(barcode)
        if scale > 1:
            img = img.resize((img.width * scale, img.height * scale), Image.Resampling.NEAREST)
        out_path = dest_dir / f"{prefix}_{idx}_of_{total}.png"
        img.save(out_path)
        written.append(out_path)
    return written


def read_qr_pngs(paths: Sequence[str | Path]) -> str:
    """Decode QR PNG image(s) and reassemble into a validated ``AEGIS1:`` string."""
    _require_qr_backends()
    if not paths:
        raise PairingFormatError("No QR PNG paths provided")
    reassembler = ChunkReassembler()
    for path in paths:
        img = Image.open(path)
        results = zxingcpp.read_barcodes(img)
        if not results:
            raise PairingFormatError(f"No QR barcode found in {path}")
        for res in results:
            reassembler.add_chunk(res.text)
    return reassembler.reassemble()


def export_pairing_carrier(
    aegis_str: str,
    out_path: str | Path,
    *,
    prefer_qr: bool = True,
    max_chunk_chars: int = 600,
) -> dict[str, Any]:
    """Export pairing record as QR PNGs if available, falling back to ``.aegis`` file."""
    record = decode_aegis1_record(aegis_str)
    target = Path(out_path)
    if prefer_qr and qr_backends_available():
        out_dir = target if target.suffix == "" else target.parent
        prefix = target.stem if target.suffix else f"aegis_{record.kind}"
        paths = write_qr_pngs(aegis_str, out_dir, prefix=prefix, max_chunk_chars=max_chunk_chars)
        return {"mode": "qr", "kind": record.kind, "paths": [str(p) for p in paths]}

    file_path = target if target.suffix else target.with_suffix(".aegis")
    saved = export_aegis_file(file_path, aegis_str)
    return {"mode": "file", "kind": record.kind, "paths": [str(saved)]}
