import { For, Show, createEffect, createSignal } from "solid-js";
import { api } from "../api.ts";
import { useStation } from "../store.ts";

export function FlashPanel(props: { embedded?: boolean }) {
  const station = useStation();
  const [selectedImage, setSelectedImage] = createSignal<string>("radio");
  const [selectedDevices, setSelectedDevices] = createSignal<string[]>([]);
  const [selectedUpgrades, setSelectedUpgrades] = createSignal<string[]>([]);
  const [dryRun, setDryRun] = createSignal(false);
  const [resultText, setResultText] = createSignal("");
  const [errorText, setErrorText] = createSignal("");

  createEffect(
    () => station.data.bootselDevices.map((d) => d.device_path || d.serial),
    (paths) => {
      setSelectedDevices((prev) => {
        if (prev.length === 0) return paths;
        const kept = prev.filter((p) => paths.includes(p));
        return kept.length > 0 ? kept : paths;
      });
    }
  );

  createEffect(
    () => station.data.images.map((img) => img.name),
    (names) => {
      if (names.length > 0 && !names.includes(selectedImage())) {
        setSelectedImage(names.includes("radio") ? "radio" : names[0]);
      }
    }
  );

  createEffect(
    () => station.data.boards.map((b) => b.board_id),
    (boardIds) => {
      setSelectedUpgrades((prev) => {
        if (boardIds.length === 0) return [];
        if (prev.length === 0) return boardIds;
        const kept = prev.filter((id) => boardIds.includes(id));
        return kept.length > 0 ? kept : boardIds;
      });
    }
  );

  const toggleDevice = (id: string) => {
    setSelectedDevices((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]
    );
  };

  const toggleUpgradeBoard = (boardId: string) => {
    setSelectedUpgrades((prev) =>
      prev.includes(boardId) ? prev.filter((x) => x !== boardId) : [...prev, boardId]
    );
  };

  const runFlash = async (mode: "bootsel" | "upgrade") => {
    setErrorText("");
    setResultText("");
    station.setData((s) => {
      s.flashSteps = [];
    });
    station.setFlashing(true);
    try {
      const payload =
        mode === "bootsel"
          ? {
              image: selectedImage(),
              devices: dryRun() && selectedDevices().length === 0 ? undefined : selectedDevices(),
              dry_run: dryRun(),
            }
          : {
              image: selectedImage(),
              upgrade_boards:
                selectedUpgrades().length > 0
                  ? selectedUpgrades()
                  : station.data.boards.map((b) => b.board_id),
              dry_run: dryRun(),
            };
      const res = await api.flash(payload);
      const flashedCount = res.flashed?.length ?? 0;
      const failed = res.failed ?? [];
      if (failed.length > 0) {
        const failSummary = failed
          .map((f) => f.error || f.serial || f.device_path || "Flash failed")
          .join("; ");
        setErrorText(failSummary);
        station.pushToast("error", "Firmware flash had failures", failSummary);
      } else if (!dryRun() && flashedCount === 0) {
        const noDevMsg =
          "No RP2350 BOOTSEL devices were found to flash. Put the Pico 2 W into BOOTSEL mode and retry.";
        setErrorText(noDevMsg);
        station.pushToast("warn", "No boards flashed", noDevMsg);
      } else {
        const okMsg =
          res.detail ||
          (dryRun()
            ? `Dry-run verified ${res.filename || selectedImage()} UF2 integrity.`
            : `Flashed ${flashedCount} board${flashedCount === 1 ? "" : "s"} with ${res.filename || selectedImage()}.`);
        setResultText(okMsg);
        station.pushToast("success", dryRun() ? "Dry-run verified" : "Firmware flash finished", okMsg);
      }
      await station.refreshAll();
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setErrorText(msg);
      station.pushToast("error", "Firmware flash failed", msg);
    } finally {
      station.setFlashing(false);
    }
  };

  const activeImg = () =>
    station.data.images.find((i) => i.name === selectedImage()) ?? station.data.images[0];

  return (
    <div style={{ display: "flex", "flex-direction": "column", gap: "14px" }}>
      <div class="row-between">
        <div>
          <div style={{ "font-weight": "600" }}>RP2350 Firmware Flasher</div>
          <div class="card-subtitle">
            Flash <span class="mono">radio</span> or <span class="mono">bench</span> UF2 builds directly over USB.
          </div>
        </div>
        <button
          type="button"
          class="btn btn-sm"
          onClick={() => void station.refreshFlashStatus()}
        >
          Check BOOTSEL
        </button>
      </div>

      {/* Image Selector */}
      <div class="well-box" style={{ display: "flex", "flex-direction": "column", gap: "8px" }}>
        <div class="row-between">
          <span class="field-label">Firmware image</span>
          <div class="segmented" style={{ width: "200px" }}>
            <For each={station.data.images.length > 0 ? station.data.images : [{ name: "radio", filename: "aegis-radio.uf2", sha256: "", size_bytes: 0 }, { name: "bench", filename: "aegis-bench.uf2", sha256: "", size_bytes: 0 }]}>
              {(img) => (
                <button
                  type="button"
                  class={["seg-btn", { active: selectedImage() === img.name }]}
                  onClick={() => setSelectedImage(img.name)}
                >
                  {img.name}
                </button>
              )}
            </For>
          </div>
        </div>
        <Show when={activeImg()}>
          {(img) => (
            <div style={{ "font-size": "12px", color: "var(--muted)", display: "flex", "flex-direction": "column", gap: "2px" }}>
              <div class="row-between">
                <span class="mono">{img().filename}</span>
                <Show when={img().size_bytes > 0}>
                  <span class="mono">{Math.round(img().size_bytes / 1024)} KB</span>
                </Show>
              </div>
              <Show when={img().sha256}>
                <div class="mono" style={{ "font-size": "11px", "word-break": "break-all" }}>
                  SHA-256: {img().sha256}
                </div>
              </Show>
            </div>
          )}
        </Show>
      </div>

      {/* BOOTSEL devices */}
      <div class="well-box" style={{ display: "flex", "flex-direction": "column", gap: "8px" }}>
        <div class="row-between">
          <span style={{ "font-weight": "600", "font-size": "13px" }}>
            Detected BOOTSEL devices ({station.data.bootselDevices.length})
          </span>
          <Show when={station.data.bootselDevices.length > 0}>
            <span class="pill pill-amber">RP2350 ready</span>
          </Show>
        </div>

        <Show
          when={station.data.bootselDevices.length > 0}
          fallback={
            <div style={{ "font-size": "12px", color: "var(--muted)" }}>
              No Pico 2 W in BOOTSEL mode detected. Hold the white BOOTSEL button while plugging USB
              or click Enter BOOTSEL on an attached board.
            </div>
          }
        >
          <For each={station.data.bootselDevices}>
            {(dev) => {
              const key = dev.device_path || dev.serial;
              return (
                <label class="checkbox-row well-box" style={{ background: "var(--pane)", padding: "8px 10px" }}>
                  <input
                    type="checkbox"
                    checked={selectedDevices().includes(key)}
                    onChange={() => toggleDevice(key)}
                  />
                  <div style={{ display: "flex", "flex-direction": "column", gap: "2px", "min-width": "0" }}>
                    <span class="mono" style={{ "font-size": "12px", "font-weight": "600" }}>
                      {dev.platform || "RP2350"} {dev.serial ? `(${dev.serial})` : ""}
                    </span>
                    <span class="mono" style={{ "font-size": "11px", color: "var(--muted)" }}>
                      {dev.mountpoint || dev.device_path}
                    </span>
                  </div>
                </label>
              );
            }}
          </For>
        </Show>

        <div class="row-between">
          <label class="checkbox-row" style={{ "font-size": "12px" }}>
            <input
              type="checkbox"
              checked={dryRun()}
              onChange={(e) => setDryRun(e.currentTarget.checked)}
            />
            <span>Dry run (verify image only)</span>
          </label>
          <button
            type="button"
            class="btn btn-mint"
            disabled={station.flashing() || (station.data.bootselDevices.length === 0 && !dryRun())}
            onClick={() => void runFlash("bootsel")}
          >
            {station.flashing() ? "Flashing..." : "Flash connected Pico(s)"}
          </button>
        </div>
      </div>

      {/* Running firmware update */}
      <Show when={station.data.boards.length > 0}>
        <div class="well-box" style={{ display: "flex", "flex-direction": "column", gap: "8px" }}>
          <div style={{ "font-weight": "600", "font-size": "13px" }}>
            Update running firmware ({station.data.boards.length} attached)
          </div>
          <div style={{ "font-size": "12px", color: "var(--muted)" }}>
            Locks the selected running board(s), reboots into BOOTSEL automatically, writes UF2, and reconnects.
          </div>
          <div class="row-gap">
            <For each={station.data.boards}>
              {(b) => (
                <label class="pill" style={{ cursor: "pointer" }}>
                  <input
                    type="checkbox"
                    checked={selectedUpgrades().includes(b.board_id)}
                    onChange={() => toggleUpgradeBoard(b.board_id)}
                  />
                  <span>{b.label || b.board_id}</span>
                </label>
              )}
            </For>
          </div>
          <div class="row-between">
            <span style={{ "font-size": "12px", color: "var(--muted)" }}>
              Vault PIN will be required after reboot.
            </span>
            <button
              type="button"
              class="btn"
              disabled={station.flashing()}
              onClick={() => void runFlash("upgrade")}
            >
              {station.flashing() ? "Updating..." : "Update running firmware"}
            </button>
          </div>
        </div>
      </Show>

      {/* Live SSE progress */}
      <Show when={station.data.flashSteps.length > 0}>
        <div class="progress-list">
          <For each={station.data.flashSteps}>
            {(step) => (
              <div class="progress-row">
                <div class="row-gap">
                  <span
                    class={[
                      "pill",
                      step.step === "done"
                        ? "pill-pine"
                        : step.step === "error"
                          ? "pill-crimson"
                          : "pill-cobalt",
                    ]}
                  >
                    {step.step}
                  </span>
                  <span>{step.message || step.error || step.device || step.board_id || "Working"}</span>
                </div>
                <Show when={typeof step.progress === "number"}>
                  <span class="mono">{Math.round(step.progress!)}%</span>
                </Show>
              </div>
            )}
          </For>
        </div>
      </Show>

      <Show when={resultText()}>
        <div class="success-box">{resultText()}</div>
      </Show>
      <Show when={errorText()}>
        <div class="danger-box">{errorText()}</div>
      </Show>

      <Show when={!props.embedded}>
        <div class="row-between">
          <span style={{ "font-size": "12px", color: "var(--muted)" }}>
            Step order: verifying, mounting, writing, rebooting, done
          </span>
          <button
            type="button"
            class="btn"
            onClick={() => station.setFlashOpen(false)}
          >
            Close
          </button>
        </div>
      </Show>
    </div>
  );
}

export function OtaUpdatePanel() {
  const station = useStation();
  const [repoInput, setRepoInput] = createSignal("");
  const [editRepo, setEditRepo] = createSignal(false);

  const statusInfo = () => station.updateStatus();
  const chk = () => station.updateCheck();
  const activeRepo = () =>
    repoInput().trim() || statusInfo()?.default_repo || "fedoragobrowse-design/AEGIS-LoRa";

  return (
    <div style={{ display: "flex", "flex-direction": "column", gap: "12px" }}>
      <div class="row-between">
        <div>
          <div style={{ "font-weight": "600" }}>App &amp; CLI OTA Updates</div>
          <div class="card-subtitle">
            On-demand GitHub Releases check verified strictly by <span class="mono">SHA256SUMS.txt</span> before install.
          </div>
        </div>
        <span class="pill pill-mint mono">
          v{statusInfo()?.version || station.health()?.app_version || "0.1.0"}
        </span>
      </div>

      <div class="well-box" style={{ display: "flex", "flex-direction": "column", gap: "8px" }}>
        <div class="row-between" style={{ "font-size": "12px" }}>
          <span class="field-label">Install mode</span>
          <span class="pill mono">{statusInfo()?.install_kind || "detecting..."}</span>
        </div>
        <div style={{ "font-size": "12px", color: "var(--muted)" }} class="mono">
          {statusInfo()?.executable_path || "..."}
        </div>
        <div class="row-between" style={{ "font-size": "12px" }}>
          <span class="mono" style={{ color: "var(--muted)" }}>
            Repo: {activeRepo()}
          </span>
          <button
            type="button"
            class="btn btn-xs"
            onClick={() => {
              if (!repoInput()) setRepoInput(activeRepo());
              setEditRepo((v) => !v);
            }}
          >
            {editRepo() ? "Done" : "Change Repo"}
          </button>
        </div>
        <Show when={editRepo()}>
          <input
            type="text"
            class="input input-sm mono"
            placeholder="owner/AEGIS-LoRa"
            value={repoInput()}
            onInput={(e) => setRepoInput(e.currentTarget.value)}
          />
        </Show>
        <Show when={statusInfo()?.update_hint}>
          <div style={{ "font-size": "12px", color: "var(--muted)" }}>
            {statusInfo()?.update_hint}
          </div>
        </Show>
      </div>

      <div class="row-gap">
        <button
          type="button"
          class="btn"
          disabled={station.updateBusy()}
          onClick={() => void station.checkForUpdates(repoInput().trim() || undefined)}
        >
          {station.updateBusy() ? "Checking..." : "Check for Updates"}
        </button>

        <Show when={chk()?.update_available && chk()?.can_self_update}>
          <button
            type="button"
            class="btn btn-mint"
            disabled={station.updateBusy()}
            onClick={() =>
              void station.applyOtaUpdate({
                repo: repoInput().trim() || undefined,
                restart: true,
              })
            }
          >
            {station.updateBusy()
              ? "Installing OTA..."
              : `Download & Install ${chk()?.tag}`}
          </button>
        </Show>
      </div>

      <Show when={chk()}>
        {(res) => (
          <div class={res().update_available ? "well-box" : "success-box"} style={{ display: "flex", "flex-direction": "column", gap: "6px", "font-size": "12px" }}>
            <div class="row-between">
              <strong>
                {res().update_available
                  ? `Update Available: v${res().current_version} -> ${res().tag}`
                  : `Up to date: v${res().current_version} (latest ${res().tag})`}
              </strong>
              <span class="pill pill-mint">SHA-256 Verified</span>
            </div>
            <Show when={res().asset_name}>
              <div class="mono" style={{ color: "var(--muted)" }}>
                Asset: {res().asset_name}
                {res().asset_size ? ` (${Math.round((res().asset_size ?? 0) / 1024)} KB)` : ""}
              </div>
            </Show>
            <Show when={res().release_notes}>
              <pre class="mono" style={{ margin: "4px 0 0", "white-space": "pre-wrap", "font-size": "11px", color: "var(--muted)" }}>
                {res().release_notes}
              </pre>
            </Show>
            <Show when={res().update_available && !res().can_self_update}>
              <div class="warning-box">
                <span>{res().update_hint}</span>
                <Show when={res().deb_name}>
                  <span class="mono">Latest .deb: {res().deb_name}</span>
                </Show>
                <span class="mono">Release: {res().release_url}</span>
              </div>
            </Show>
          </div>
        )}
      </Show>

      <Show when={station.data.updateSteps.length > 0}>
        <div class="progress-list">
          <For each={station.data.updateSteps}>
            {(step) => (
              <div class="progress-row">
                <div class="row-gap">
                  <span
                    class={[
                      "pill",
                      step.stage === "done"
                        ? "pill-mint"
                        : step.stage === "error"
                          ? "pill-crimson"
                          : "pill-cobalt",
                    ]}
                  >
                    {step.stage}
                  </span>
                  <span>{step.detail}</span>
                </div>
              </div>
            )}
          </For>
        </div>
      </Show>

      <Show when={station.updateError()}>
        <div class="danger-box">{station.updateError()}</div>
      </Show>
    </div>
  );
}

export function FlashView() {
  return (
    <div class="mui-page">
      <div class="mui-card">
        <FlashPanel embedded={true} />
      </div>
      <div class="mui-card">
        <OtaUpdatePanel />
      </div>
    </div>
  );
}

export function FlashModal() {
  const station = useStation();

  return (
    <Show when={station.flashOpen()}>
      <div
        class="modal-backdrop"
        role="dialog"
        aria-modal="true"
        aria-label="Flash Pico firmware"
        onClick={(e) => {
          if (e.target === e.currentTarget) station.setFlashOpen(false);
        }}
      >
        <div class="modal-panel">
          <div class="modal-header">
            <h2 class="modal-title">Flash Pico 2 W firmware</h2>
            <button
              type="button"
              class="btn btn-sm"
              onClick={() => station.setFlashOpen(false)}
            >
              Close
            </button>
          </div>
          <div class="modal-body">
            <FlashPanel />
          </div>
        </div>
      </div>
    </Show>
  );
}
