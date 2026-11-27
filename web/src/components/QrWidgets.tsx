import { For, Show, createEffect, createSignal, onCleanup } from "solid-js";
import {
  QrPairingCollector,
  decodeQrFromCanvas,
  decodeQrFromImageFile,
  renderQrToCanvas,
  type QrCollectorSnapshot,
} from "../qr.ts";
import { IconCamera, IconCheck, IconClose, IconQr } from "./Icons.tsx";

export function QrDisplay(props: {
  frames: string[];
  staticPayload?: string;
  title: string;
  subtitle?: string;
  filename?: string;
  size?: number;
}) {
  const [frameIdx, setFrameIdx] = createSignal(0);
  const [playing, setPlaying] = createSignal(true);
  const [singleStatic, setSingleStatic] = createSignal(false);
  const [renderError, setRenderError] = createSignal("");
  let canvasRef: HTMLCanvasElement | undefined;

  const activeFrames = () => {
    if (singleStatic() && props.staticPayload) {
      return [props.staticPayload];
    }
    return props.frames;
  };

  createEffect(
    () => [props.frames.length, singleStatic()] as const,
    () => {
      setFrameIdx(0);
    }
  );

  createEffect(
    () => [activeFrames(), frameIdx()] as const,
    ([frames, idx]) => {
      const payload = frames[idx] ?? frames[0];
      if (!canvasRef || !payload) return;
      setRenderError("");
      void renderQrToCanvas(canvasRef, payload, props.size ?? 248).catch((err) => {
        setRenderError(err instanceof Error ? err.message : String(err));
      });
    }
  );

  createEffect(
    () => [activeFrames().length, playing()] as const,
    ([len, isPlaying]) => {
      if (len <= 1 || !isPlaying) return;
      const timer = window.setInterval(() => {
        setFrameIdx((i) => (i + 1) % len);
      }, 650);
      return () => window.clearInterval(timer);
    }
  );

  const savePng = () => {
    if (!canvasRef) return;
    const idx = frameIdx() + 1;
    const total = activeFrames().length;
    const base = props.filename || "aegis-qr";
    const name = total > 1 ? `${base}-${idx}-of-${total}.png` : `${base}.png`;
    const url = canvasRef.toDataURL("image/png");
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    a.click();
  };

  return (
    <div class="qr-card">
      <div class="row-between">
        <div>
          <div class="row-gap" style={{ "font-weight": "600", "font-size": "13px" }}>
            <IconQr size={15} />
            <span>{props.title}</span>
          </div>
          <Show when={props.subtitle}>
            <div style={{ "font-size": "11px", color: "var(--muted)", "margin-top": "2px" }}>
              {props.subtitle}
            </div>
          </Show>
        </div>
        <Show when={activeFrames().length > 1}>
          <span class="pill pill-mint mono">
            Frame {frameIdx() + 1}/{activeFrames().length}
          </span>
        </Show>
      </div>

      <div class="qr-canvas-wrap">
        <canvas ref={(el) => (canvasRef = el)} class="qr-canvas" />
      </div>

      <Show when={renderError()}>
        <div class="danger-box">{renderError()}</div>
      </Show>

      <div class="qr-controls">
        <Show when={activeFrames().length > 1}>
          <div class="row-gap">
            <button
              type="button"
              class="btn btn-xs"
              onClick={() => setPlaying((v) => !v)}
            >
              {playing() ? "Pause" : "Play"}
            </button>
            <button
              type="button"
              class="btn btn-xs"
              onClick={() => {
                setPlaying(false);
                setFrameIdx((i) => (i - 1 + activeFrames().length) % activeFrames().length);
              }}
            >
              Prev
            </button>
            <button
              type="button"
              class="btn btn-xs"
              onClick={() => {
                setPlaying(false);
                setFrameIdx((i) => (i + 1) % activeFrames().length);
              }}
            >
              Next
            </button>
          </div>
        </Show>

        <div class="row-gap">
          <Show when={props.staticPayload && props.frames.length > 1}>
            <button
              type="button"
              class="btn btn-xs"
              onClick={() => setSingleStatic((v) => !v)}
            >
              {singleStatic() ? "Animated Chunks" : "Single Static QR"}
            </button>
          </Show>
          <button
            type="button"
            class="btn btn-xs"
            onClick={savePng}
          >
            Save QR PNG
          </button>
        </div>
      </div>

      <Show when={activeFrames().length > 1}>
        <div class="qr-frame-pills">
          <For each={activeFrames()}>
            {(_f, i) => (
              <button
                type="button"
                class={["qr-dot-btn mono", { active: frameIdx() === i() }]}
                onClick={() => {
                  setPlaying(false);
                  setFrameIdx(i());
                }}
              >
                {i() + 1}
              </button>
            )}
          </For>
        </div>
      </Show>
    </div>
  );
}

export function QrScanner(props: {
  expectMain?: boolean;
  expectConfirm?: boolean;
  buttonLabel: string;
  onComplete: (res: { mainRecord: string | null; confirmRecord: string | null }) => void;
}) {
  const collector = new QrPairingCollector();
  const [cameraOpen, setCameraOpen] = createSignal(false);
  const [cameraError, setCameraError] = createSignal("");
  const [snap, setSnap] = createSignal<QrCollectorSnapshot>(collector.snapshot());
  const [lastHit, setLastHit] = createSignal("");

  let videoRef: HTMLVideoElement | undefined;
  let stream: MediaStream | null = null;
  let rafId = 0;
  let completed = false;
  let lastScanMs = 0;

  const stopCamera = () => {
    if (rafId) {
      window.cancelAnimationFrame(rafId);
      rafId = 0;
    }
    if (stream) {
      for (const track of stream.getTracks()) {
        track.stop();
      }
      stream = null;
    }
    if (videoRef) {
      videoRef.srcObject = null;
    }
    setCameraOpen(false);
  };

  onCleanup(() => stopCamera());

  const checkDone = (s: QrCollectorSnapshot) => {
    const needMain = props.expectMain ?? true;
    const needConf = props.expectConfirm ?? false;
    const mainOk = !needMain || s.mainRecord !== null;
    const confOk = !needConf || s.confirmRecord !== null;
    if (!completed && mainOk && confOk) {
      completed = true;
      stopCamera();
      props.onComplete({
        mainRecord: s.mainRecord,
        confirmRecord: s.confirmRecord,
      });
    }
  };

  const processScannedText = (text: string) => {
    const res = collector.feed(text);
    setSnap(res.snapshot);
    if (res.kind !== "ignored") {
      setLastHit(
        res.kind === "confirm"
          ? "Captured Confirm QR"
          : res.kind === "main"
            ? "Captured full AEGIS1 record"
            : `Captured chunk ${res.snapshot.receivedIndices.length}/${res.snapshot.totalChunks}`
      );
      checkDone(res.snapshot);
    }
  };

  const scanLoop = (now: number) => {
    if (!cameraOpen() || !videoRef) return;
    if (now - lastScanMs >= 80 && videoRef.readyState >= 2 && videoRef.videoWidth > 0) {
      lastScanMs = now;
      const canvas = document.createElement("canvas");
      canvas.width = videoRef.videoWidth;
      canvas.height = videoRef.videoHeight;
      const ctx = canvas.getContext("2d", { willReadFrequently: true });
      if (ctx) {
        ctx.drawImage(videoRef, 0, 0, canvas.width, canvas.height);
        const found = decodeQrFromCanvas(canvas);
        if (found) {
          processScannedText(found);
        }
      }
    }
    if (cameraOpen()) {
      rafId = window.requestAnimationFrame(scanLoop);
    }
  };

  const startCamera = async () => {
    setCameraError("");
    completed = false;
    collector.reset();
    setSnap(collector.snapshot());
    setLastHit("");

    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      setCameraError(
        "Camera access is unavailable in this browser context. Upload QR PNG image(s) below instead."
      );
      return;
    }

    try {
      stream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: "environment" },
        audio: false,
      });
      setCameraOpen(true);
      if (videoRef) {
        videoRef.srcObject = stream;
        await videoRef.play();
      }
      rafId = window.requestAnimationFrame(scanLoop);
    } catch (err) {
      stopCamera();
      setCameraError(
        `Could not open webcam (${err instanceof Error ? err.message : String(err)}). You can upload QR image file(s) instead.`
      );
    }
  };

  const handleImageFiles = async (files: FileList | null) => {
    if (!files || files.length === 0) return;
    setCameraError("");
    let anyDecoded = false;
    for (const file of Array.from(files)) {
      try {
        const decoded = await decodeQrFromImageFile(file);
        if (decoded) {
          anyDecoded = true;
          processScannedText(decoded);
        }
      } catch (err) {
        setCameraError(err instanceof Error ? err.message : String(err));
      }
    }
    if (!anyDecoded && !completed) {
      setCameraError("No readable QR code found in selected image(s).");
    }
  };

  return (
    <div class="qr-scanner-box">
      <div class="row-between">
        <div class="row-gap">
          <Show
            when={cameraOpen()}
            fallback={
              <button
                type="button"
                class="btn btn-sm btn-mint"
                onClick={() => void startCamera()}
              >
                <IconCamera size={14} />
                <span>{props.buttonLabel}</span>
              </button>
            }
          >
            <button
              type="button"
              class="btn btn-sm btn-danger"
              onClick={stopCamera}
            >
              <IconClose size={14} />
              <span>Stop Camera</span>
            </button>
          </Show>

          <label class="btn btn-sm" style={{ cursor: "pointer" }}>
            <IconQr size={14} />
            <span>Upload QR Image(s)</span>
            <input
              type="file"
              accept="image/*"
              multiple
              style={{ display: "none" }}
              onChange={(e) => {
                void handleImageFiles(e.currentTarget.files);
                e.currentTarget.value = "";
              }}
            />
          </label>
        </div>

        <Show when={lastHit()}>
          <span class="pill pill-mint">
            <IconCheck size={11} />
            <span>{lastHit()}</span>
          </span>
        </Show>
      </div>

      <Show when={cameraOpen()}>
        <div class="qr-viewfinder">
          <video ref={(el) => (videoRef = el)} class="qr-video" playsinline muted />
          <div class="qr-reticle" aria-hidden="true" />
        </div>
      </Show>

      <Show when={snap().totalChunks > 1 || snap().confirmRecord !== null}>
        <div class="qr-frame-pills">
          <Show when={snap().totalChunks > 1}>
            <For each={Array.from({ length: snap().totalChunks }, (_, i) => i + 1)}>
              {(idx) => (
                <span
                  class={[
                    "pill mono",
                    snap().receivedIndices.includes(idx) ? "pill-mint" : "",
                  ]}
                >
                  {idx}/{snap().totalChunks}{" "}
                  {snap().receivedIndices.includes(idx) ? "✓" : "…"}
                </span>
              )}
            </For>
          </Show>
          <Show when={snap().confirmRecord !== null}>
            <span class="pill pill-mint">
              <IconCheck size={11} />
              <span>Confirm QR ✓</span>
            </span>
          </Show>
        </div>
      </Show>

      <Show when={cameraError()}>
        <div class="warning-box">{cameraError()}</div>
      </Show>
    </div>
  );
}
