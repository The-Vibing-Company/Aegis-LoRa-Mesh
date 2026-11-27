import QRCode from "qrcode";
import jsQR from "jsqr";

const AEGIS_PREFIX = "AEGIS1:";
const CHUNK_RE = /^AEGIS-CHUNK:(\d+)\/(\d+):([\s\S]+)$/;

export function isConfirmLength(record: string): boolean {
  const trimmed = record.trim();
  return trimmed.startsWith(AEGIS_PREFIX) && trimmed.length < 220;
}

export function chunkAegisRecord(record: string, maxChunkChars = 440): string[] {
  const trimmed = record.trim();
  if (!trimmed) return [];
  if (trimmed.length <= 480) {
    return [trimmed];
  }
  const slices: string[] = [];
  for (let i = 0; i < trimmed.length; i += maxChunkChars) {
    slices.push(trimmed.slice(i, i + maxChunkChars));
  }
  const total = slices.length;
  return slices.map((part, idx) => `AEGIS-CHUNK:${idx + 1}/${total}:${part}`);
}

/**
 * Responder displays response (multi-frame) + 97-char confirm (final frame)
 * so the initiator can capture both in a single continuous QR scan.
 */
export function buildResponderQrFrames(response: string, confirm: string): string[] {
  const frames = chunkAegisRecord(response, 440);
  const trimmedConf = confirm.trim();
  if (trimmedConf) {
    frames.push(trimmedConf);
  }
  return frames;
}

export interface QrCollectorSnapshot {
  totalChunks: number;
  receivedIndices: number[];
  mainRecord: string | null;
  confirmRecord: string | null;
}

export class QrPairingCollector {
  private totalChunks = 0;
  private parts = new Map<number, string>();
  private mainRecord: string | null = null;
  private confirmRecord: string | null = null;

  reset(): void {
    this.totalChunks = 0;
    this.parts.clear();
    this.mainRecord = null;
    this.confirmRecord = null;
  }

  snapshot(): QrCollectorSnapshot {
    const receivedIndices = Array.from(this.parts.keys()).sort((a, b) => a - b);
    return {
      totalChunks: this.totalChunks,
      receivedIndices,
      mainRecord: this.mainRecord,
      confirmRecord: this.confirmRecord,
    };
  }

  feed(rawText: string): {
    accepted: boolean;
    kind: "chunk" | "main" | "confirm" | "ignored";
    snapshot: QrCollectorSnapshot;
  } {
    const trimmed = rawText.trim();
    if (!trimmed) {
      return { accepted: false, kind: "ignored", snapshot: this.snapshot() };
    }

    if (trimmed.startsWith(AEGIS_PREFIX)) {
      if (isConfirmLength(trimmed)) {
        const changed = this.confirmRecord !== trimmed;
        this.confirmRecord = trimmed;
        return { accepted: changed, kind: "confirm", snapshot: this.snapshot() };
      }
      const changed = this.mainRecord !== trimmed;
      this.mainRecord = trimmed;
      this.totalChunks = 1;
      this.parts.clear();
      this.parts.set(1, trimmed);
      return { accepted: changed, kind: "main", snapshot: this.snapshot() };
    }

    const match = CHUNK_RE.exec(trimmed);
    if (!match) {
      return { accepted: false, kind: "ignored", snapshot: this.snapshot() };
    }

    const idx = Number(match[1]);
    const total = Number(match[2]);
    const data = match[3];
    if (!Number.isInteger(idx) || !Number.isInteger(total) || total < 1 || idx < 1 || idx > total) {
      return { accepted: false, kind: "ignored", snapshot: this.snapshot() };
    }

    if (this.totalChunks !== 0 && this.totalChunks !== total) {
      this.parts.clear();
      this.mainRecord = null;
    }
    this.totalChunks = total;
    const isNew = this.parts.get(idx) !== data;
    this.parts.set(idx, data);

    if (this.parts.size === total) {
      let joined = "";
      let ok = true;
      for (let i = 1; i <= total; i++) {
        const piece = this.parts.get(i);
        if (!piece) {
          ok = false;
          break;
        }
        joined += piece;
      }
      if (ok && joined.startsWith(AEGIS_PREFIX)) {
        if (isConfirmLength(joined)) {
          this.confirmRecord = joined;
          return { accepted: isNew, kind: "confirm", snapshot: this.snapshot() };
        }
        this.mainRecord = joined;
        return { accepted: isNew, kind: "main", snapshot: this.snapshot() };
      }
    }

    return { accepted: isNew, kind: "chunk", snapshot: this.snapshot() };
  }
}

export async function renderQrToCanvas(
  canvas: HTMLCanvasElement,
  payload: string,
  size = 256
): Promise<void> {
  await QRCode.toCanvas(canvas, payload, {
    width: size,
    margin: 3,
    errorCorrectionLevel: "L",
    color: {
      dark: "#000000",
      light: "#ffffff",
    },
  });
}

export function decodeQrFromCanvas(canvas: HTMLCanvasElement): string | null {
  const ctx = canvas.getContext("2d", { willReadFrequently: true });
  if (!ctx || canvas.width <= 0 || canvas.height <= 0) return null;
  const imageData = ctx.getImageData(0, 0, canvas.width, canvas.height);
  const res = jsQR(imageData.data, imageData.width, imageData.height, {
    inversionAttempts: "attemptBoth",
  });
  return res?.data ? res.data : null;
}

export async function decodeQrFromImageFile(file: File): Promise<string | null> {
  const url = URL.createObjectURL(file);
  try {
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const el = new Image();
      el.onload = () => resolve(el);
      el.onerror = () => reject(new Error(`Could not decode image file: ${file.name}`));
      el.src = url;
    });
    const maxDim = 1280;
    const scale = Math.min(1, maxDim / Math.max(img.width || 1, img.height || 1));
    const w = Math.max(1, Math.round((img.width || 1) * scale));
    const h = Math.max(1, Math.round((img.height || 1) * scale));
    const canvas = document.createElement("canvas");
    canvas.width = w;
    canvas.height = h;
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return null;
    ctx.drawImage(img, 0, 0, w, h);
    return decodeQrFromCanvas(canvas);
  } finally {
    URL.revokeObjectURL(url);
  }
}
