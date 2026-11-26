import { Show, createEffect, createSignal } from "solid-js";
import { api } from "../api.ts";
import { isDio0Ok, useStation } from "../store.ts";
import {
  IconClock,
  IconCpu,
  IconFlash,
  IconKey,
  IconRadio,
  IconSignal,
} from "./Icons.tsx";
import { OnboardingStage } from "./OnboardingStage.tsx";

export function RfDrawer() {
  const station = useStation();

  const [txPower, setTxPower] = createSignal<number>(2);
  const [confirmPower, setConfirmPower] = createSignal<boolean>(false);
  const [rfMode, setRfMode] = createSignal<string>("fixed");
  const [preset, setPreset] = createSignal<string>("fast");
  const [coverTraffic, setCoverTraffic] = createSignal<boolean>(false);
  const [coverMeanSecs, setCoverMeanSecs] = createSignal<number>(30);
  const [relayWhileLocked, setRelayWhileLocked] = createSignal<boolean>(false);

  const [meshKeyHex, setMeshKeyHex] = createSignal<string>("");
  const [showMeshKey, setShowMeshKey] = createSignal<boolean>(false);

  const [busyRfToggle, setBusyRfToggle] = createSignal(false);
  const [busyApplyRf, setBusyApplyRf] = createSignal(false);
  const [busyMeshKey, setBusyMeshKey] = createSignal(false);
  const [busyTime, setBusyTime] = createSignal(false);
  const [busyPowerOp, setBusyPowerOp] = createSignal(false);
  const [wipeStep, setWipeStep] = createSignal<0 | 1 | 2>(0);
  const [wipePhrase, setWipePhrase] = createSignal("");

  createEffect(
    () => {
      const st = station.activeStatus();
      const bid = station.activeBoardId();
      return st && bid
        ? {
            bid,
            tx_power_dbm: st.tx_power_dbm ?? 2,
            rf_mode: st.rf_mode || "fixed",
            preset: st.preset || "fast",
            cover_traffic: Boolean(st.cover_traffic),
            cover_mean_secs: st.cover_mean_secs ?? 30,
            relay_while_locked: Boolean(st.relay_while_locked),
          }
        : null;
    },
    (snap) => {
      if (!snap) return;
      setTxPower(snap.tx_power_dbm);
      setConfirmPower(snap.tx_power_dbm > 2);
      setRfMode(snap.rf_mode);
      setPreset(snap.preset);
      setCoverTraffic(snap.cover_traffic);
      setCoverMeanSecs(Math.max(15, Math.min(120, snap.cover_mean_secs || 30)));
      setRelayWhileLocked(snap.relay_while_locked);
      setWipeStep(0);
      setWipePhrase("");
    }
  );

  const status = () => station.activeStatus();
  const bid = () => station.activeBoardId();
  const dioOk = () => isDio0Ok(status());

  const toggleRf = async () => {
    const id = bid();
    const st = status();
    if (!id || !st) return;
    setBusyRfToggle(true);
    try {
      const next = !st.rf_enabled;
      await api.rfEnable(id, next);
      await station.loadBoardDetails(id, false);
      station.pushToast(
        next ? "success" : "info",
        next ? "RF transceiver enabled" : "EMCON active (RF disabled)"
      );
    } catch (err) {
      station.pushToast("error", "RF toggle failed", err instanceof Error ? err.message : String(err));
    } finally {
      setBusyRfToggle(false);
    }
  };

  const applyRfConfig = async () => {
    const id = bid();
    if (!id) return;
    const dbm = txPower();
    if (dbm > 2 && !confirmPower()) {
      station.pushToast(
        "warn",
        "Antenna confirmation required",
        "Confirm that a 915 MHz antenna is attached before setting TX power above +2 dBm."
      );
      return;
    }
    setBusyApplyRf(true);
    try {
      await api.rfConfig(id, {
        tx_power_dbm: dbm,
        confirm_power: dbm > 2 ? confirmPower() : false,
        rf_mode: rfMode(),
        preset: preset(),
        cover_traffic: coverTraffic(),
        cover_mean_secs: coverMeanSecs(),
        relay_while_locked: relayWhileLocked(),
      });
      await station.loadBoardDetails(id, false);
      station.pushToast("success", "Radio parameters applied");
    } catch (err) {
      station.pushToast("error", "Failed to apply radio config", err instanceof Error ? err.message : String(err));
    } finally {
      setBusyApplyRf(false);
    }
  };

  const generateMeshKey = async () => {
    const id = bid();
    if (!id) return;
    setBusyMeshKey(true);
    try {
      const res = await api.meshKey(id, { generate: true });
      if (res.key_hex) {
        setMeshKeyHex(res.key_hex);
        setShowMeshKey(true);
      }
      await station.loadBoardDetails(id, false);
      station.pushToast("success", "Generated 256-bit mesh RF key");
    } catch (err) {
      station.pushToast("error", "Mesh key error", err instanceof Error ? err.message : String(err));
    } finally {
      setBusyMeshKey(false);
    }
  };

  const applyMeshKeyHex = async () => {
    const id = bid();
    if (!id) return;
    const clean = meshKeyHex().trim().toLowerCase();
    if (!/^[0-9a-f]{64}$/.test(clean)) {
      station.pushToast("warn", "Invalid key format", "Enter exactly 64 hexadecimal characters.");
      return;
    }
    setBusyMeshKey(true);
    try {
      await api.meshKey(id, { key_hex: clean });
      await station.loadBoardDetails(id, false);
      station.pushToast("success", "Mesh RF key installed");
    } catch (err) {
      station.pushToast("error", "Mesh key error", err instanceof Error ? err.message : String(err));
    } finally {
      setBusyMeshKey(false);
    }
  };

  const copyMeshKey = async () => {
    const val = meshKeyHex().trim();
    if (!val) return;
    try {
      await navigator.clipboard.writeText(val);
      station.pushToast("info", "Mesh key copied to clipboard");
    } catch {
      station.pushToast("warn", "Clipboard unavailable", "Select and copy the key manually.");
    }
  };

  const syncSingleClock = async () => {
    const id = bid();
    if (!id) return;
    setBusyTime(true);
    try {
      await api.timeSync(id, Date.now());
      await station.loadBoardDetails(id, false);
      station.pushToast("success", "Board UTC clock synced");
    } catch (err) {
      station.pushToast("error", "UTC sync failed", err instanceof Error ? err.message : String(err));
    } finally {
      setBusyTime(false);
    }
  };

  const triggerBootsel = async () => {
    const id = bid();
    if (!id) return;
    setBusyPowerOp(true);
    try {
      await api.bootsel(id);
      station.pushToast("info", "Board rebooting into RP2350 BOOTSEL");
      await station.refreshAll();
    } catch (err) {
      station.pushToast("error", "BOOTSEL failed", err instanceof Error ? err.message : String(err));
    } finally {
      setBusyPowerOp(false);
    }
  };

  const triggerReboot = async () => {
    const id = bid();
    if (!id) return;
    setBusyPowerOp(true);
    try {
      await api.reboot(id);
      station.pushToast("info", "Board rebooting");
      await station.refreshAll();
    } catch (err) {
      station.pushToast("error", "Reboot failed", err instanceof Error ? err.message : String(err));
    } finally {
      setBusyPowerOp(false);
    }
  };

  const executePanicWipe = async () => {
    const id = bid();
    if (!id) return;
    if (wipePhrase().trim().toUpperCase() !== "WIPE") {
      station.pushToast("warn", "Confirmation mismatch", "Type WIPE to confirm vault destruction.");
      return;
    }
    setBusyPowerOp(true);
    try {
      await api.panicWipe(id);
      setWipeStep(0);
      setWipePhrase("");
      await station.loadBoardDetails(id);
      station.pushToast("warn", "Vault wiped", "All keys and contacts erased from flash.");
    } catch (err) {
      station.pushToast("error", "Panic wipe failed", err instanceof Error ? err.message : String(err));
    } finally {
      setBusyPowerOp(false);
    }
  };

  return (
    <Show when={status() && bid()} fallback={<OnboardingStage />}>
      <div class="mui-page">
        <div class="mui-grid-2">
          {/* Card 1: Transceiver & Power */}
          <section class="mui-card">
            <div class="mui-card-head">
              <div class="mui-card-title">
                <IconRadio size={16} />
                <span>Transceiver &amp; Output Power</span>
              </div>
              <span class={["pill", status()?.rf_enabled ? "pill-mint" : "pill-amber"]}>
                {status()?.rf_enabled ? "RF ON" : "EMCON (OFF)"}
              </span>
            </div>

            <p class="card-subtitle">
              Keep RF off when pairing contacts or changing hop mode, preset, or mesh key.
            </p>

            <button
              type="button"
              class={["btn", status()?.rf_enabled ? "btn-danger" : "btn-mint"]}
              disabled={busyRfToggle()}
              onClick={() => void toggleRf()}
            >
              <IconRadio size={15} />
              <span>
                {busyRfToggle()
                  ? "Updating..."
                  : status()?.rf_enabled
                    ? "Disable RF (Enter EMCON)"
                    : "Enable RF Transceiver"}
              </span>
            </button>

            <label class="field">
              <div class="row-between">
                <span class="field-label">TX Power (+2 to +20 dBm)</span>
                <span class="mono txt-mint" style={{ "font-weight": "600" }}>+{txPower()} dBm</span>
              </div>
              <input
                type="range"
                class="mui-range"
                min={2}
                max={20}
                step={1}
                value={txPower()}
                onInput={(e) => {
                  const next = Number(e.currentTarget.value);
                  setTxPower(next);
                  if (next <= 2) setConfirmPower(false);
                }}
              />
            </label>

            <Show when={txPower() > 2}>
              <div class="warning-box">
                <div>
                  Transmitting above +2 dBm without a 915 MHz antenna can damage the SX1276 PA.
                </div>
                <label class="checkbox-row">
                  <input
                    type="checkbox"
                    checked={confirmPower()}
                    onChange={(e) => setConfirmPower(e.currentTarget.checked)}
                  />
                  <span>915 MHz antenna attached and verified</span>
                </label>
              </div>
            </Show>
          </section>

          {/* Card 2: Channel Hopping, Preset & Privacy */}
          <section class="mui-card">
            <div class="mui-card-head">
              <div class="mui-card-title">
                <IconSignal size={16} />
                <span>Channel Mode &amp; Modulation</span>
              </div>
              <span class="pill mono">{rfMode() === "fhss" ? "50-ch FHSS" : "Fixed 915"}</span>
            </div>

            <div class="field">
              <span class="field-label">Channel Mode</span>
              <div class="segmented">
                <button
                  type="button"
                  class={["seg-btn", { active: rfMode() === "fixed" }]}
                  onClick={() => setRfMode("fixed")}
                >
                  Fixed 915 MHz
                </button>
                <button
                  type="button"
                  class={["seg-btn", { active: rfMode() === "fhss" }]}
                  onClick={() => setRfMode("fhss")}
                >
                  50-ch FHSS
                </button>
              </div>
            </div>

            <div class="field">
              <span class="field-label">Modem Preset (BW500)</span>
              <div class="segmented tri">
                <button
                  type="button"
                  class={["seg-btn", { active: preset() === "fast" }]}
                  onClick={() => setPreset("fast")}
                >
                  Fast (SF7)
                </button>
                <button
                  type="button"
                  class={["seg-btn", { active: preset() === "balanced" }]}
                  onClick={() => setPreset("balanced")}
                >
                  Balanced (SF9)
                </button>
                <button
                  type="button"
                  class={["seg-btn", { active: preset() === "long" }]}
                  onClick={() => setPreset("long")}
                >
                  Long (SF11)
                </button>
              </div>
            </div>

            <label class="checkbox-row">
              <input
                type="checkbox"
                checked={coverTraffic()}
                onChange={(e) => setCoverTraffic(e.currentTarget.checked)}
              />
              <span>Poisson cover traffic (chaff frames)</span>
            </label>

            <Show when={coverTraffic()}>
              <label class="field">
                <div class="row-between">
                  <span class="field-label">Mean cover interval</span>
                  <span class="mono">{coverMeanSecs()} s</span>
                </div>
                <input
                  type="range"
                  class="mui-range"
                  min={15}
                  max={120}
                  step={5}
                  value={coverMeanSecs()}
                  onInput={(e) => setCoverMeanSecs(Number(e.currentTarget.value))}
                />
              </label>
            </Show>

            <label class="checkbox-row">
              <input
                type="checkbox"
                checked={relayWhileLocked()}
                onChange={(e) => setRelayWhileLocked(e.currentTarget.checked)}
              />
              <span>Allow blind encrypted relay while vault is locked</span>
            </label>

            <button
              type="button"
              class="btn btn-mint"
              disabled={busyApplyRf() || (txPower() > 2 && !confirmPower())}
              onClick={() => void applyRfConfig()}
            >
              {busyApplyRf() ? "Applying..." : "Apply Radio Config"}
            </button>
          </section>

          {/* Card 3: Mesh RF Key & UTC Time Sync */}
          <section class="mui-card">
            <div class="mui-card-head">
              <div class="mui-card-title">
                <IconKey size={16} />
                <span>Mesh FHSS Key &amp; Clock</span>
              </div>
              <span class={["pill", status()?.has_mesh_rf_key ? "pill-mint" : "pill-amber"]}>
                {status()?.has_mesh_rf_key ? "Key Installed" : "No Key"}
              </span>
            </div>

            <div class="field">
              <span class="field-label">256-bit Shared Mesh RF Key</span>
              <input
                type={showMeshKey() ? "text" : "password"}
                class="input input-sm mono"
                placeholder="64-hex shared key (same on all mesh nodes)"
                value={meshKeyHex()}
                onInput={(e) => setMeshKeyHex(e.currentTarget.value)}
              />
            </div>

            <div class="row-gap">
              <button
                type="button"
                class="btn btn-sm"
                disabled={busyMeshKey()}
                onClick={() => void generateMeshKey()}
              >
                Generate via TRNG
              </button>
              <button
                type="button"
                class="btn btn-sm btn-mint"
                disabled={busyMeshKey() || !meshKeyHex().trim()}
                onClick={() => void applyMeshKeyHex()}
              >
                Save Key
              </button>
              <button
                type="button"
                class="btn btn-sm"
                onClick={() => setShowMeshKey((v) => !v)}
              >
                {showMeshKey() ? "Hide" : "Show"}
              </button>
              <Show when={meshKeyHex().trim()}>
                <button
                  type="button"
                  class="btn btn-sm"
                  onClick={() => void copyMeshKey()}
                >
                  Copy
                </button>
              </Show>
            </div>

            <div class="mui-divider" />

            <div class="row-between">
              <div>
                <div style={{ "font-weight": "600", "font-size": "13px" }}>UTC Time Synchronization</div>
                <div class="mono" style={{ "font-size": "11px", color: "var(--muted)" }}>
                  {status()?.unix_seconds
                    ? new Date((status()?.unix_seconds ?? 0) * 1000).toISOString()
                    : "Required for 50-channel FHSS slot sync"}
                </div>
              </div>
              <span class={["pill", status()?.time_valid ? "pill-mint" : "pill-amber"]}>
                {status()?.time_valid ? "Valid" : "Unsynced"}
              </span>
            </div>

            <div class="row-gap">
              <button
                type="button"
                class="btn btn-sm"
                disabled={busyTime()}
                onClick={() => void syncSingleClock()}
              >
                <IconClock size={14} />
                <span>{busyTime() ? "Syncing..." : "Sync Active Board"}</span>
              </button>
              <button
                type="button"
                class="btn btn-sm"
                disabled={station.busySyncAll()}
                onClick={() => void station.syncAllClocks()}
              >
                <IconClock size={14} />
                <span>Sync All Boards</span>
              </button>
            </div>
          </section>

          {/* Card 4: Live Hardware Telemetry & Lifecycle */}
          <section class="mui-card">
            <div class="mui-card-head">
              <div class="mui-card-title">
                <IconCpu size={16} />
                <span>Hardware Telemetry &amp; Lifecycle</span>
              </div>
              <span class={["pill", dioOk() ? "pill-mint" : "pill-crimson"]}>
                {dioOk() ? "DIO0 OK" : "DIO0 Fault"}
              </span>
            </div>

            <div class="mui-stat-grid">
              <div class="mui-stat">
                <span class="mui-stat-label">Radio Stage</span>
                <span class="mui-stat-val mono">{status()?.radio_stage || "unknown"}</span>
              </div>
              <div class="mui-stat">
                <span class="mui-stat-label">Firmware</span>
                <span class="mui-stat-val mono">
                  {status()?.image || "?"} {status()?.firmware_version || ""}
                </span>
              </div>
              <div class="mui-stat">
                <span class="mui-stat-label">TX / ACK</span>
                <span class="mui-stat-val mono">
                  {status()?.counters?.tx_attempts ?? 0} / {status()?.counters?.tx_ok ?? 0}
                </span>
              </div>
              <div class="mui-stat">
                <span class="mui-stat-label">RX / Relay</span>
                <span class="mui-stat-val mono">
                  {status()?.counters?.rx_ok ?? 0} / {status()?.counters?.forwards ?? 0}
                </span>
              </div>
            </div>

            <div class="row-gap">
              <button
                type="button"
                class="btn btn-sm"
                onClick={() => {
                  void station.refreshFlashStatus();
                  station.setActiveView("flash");
                }}
              >
                <IconFlash size={14} />
                <span>Update Firmware</span>
              </button>
              <button
                type="button"
                class="btn btn-sm"
                disabled={busyPowerOp()}
                onClick={() => void triggerBootsel()}
              >
                Enter BOOTSEL
              </button>
              <button
                type="button"
                class="btn btn-sm"
                disabled={busyPowerOp()}
                onClick={() => void triggerReboot()}
              >
                Reboot
              </button>
            </div>

            <Show
              when={wipeStep() > 0}
              fallback={
                <button
                  type="button"
                  class="btn btn-sm btn-danger"
                  onClick={() => setWipeStep(1)}
                >
                  Panic Wipe Vault
                </button>
              }
            >
              <div class="danger-box">
                <strong>Permanent vault wipe</strong>
                <span>
                  Erases identity keys, Double Ratchet state, and all contacts from RP2350 flash.
                </span>
                <Show when={wipeStep() === 1}>
                  <div class="row-gap">
                    <button
                      type="button"
                      class="btn btn-xs btn-danger"
                      onClick={() => setWipeStep(2)}
                    >
                      Continue to final confirm
                    </button>
                    <button
                      type="button"
                      class="btn btn-xs"
                      onClick={() => setWipeStep(0)}
                    >
                      Cancel
                    </button>
                  </div>
                </Show>
                <Show when={wipeStep() === 2}>
                  <div class="field">
                    <span class="field-label">Type WIPE to erase flash vault</span>
                    <input
                      type="text"
                      class="input input-sm mono"
                      placeholder="WIPE"
                      value={wipePhrase()}
                      onInput={(e) => setWipePhrase(e.currentTarget.value)}
                    />
                  </div>
                  <div class="row-gap">
                    <button
                      type="button"
                      class="btn btn-xs btn-danger"
                      disabled={busyPowerOp()}
                      onClick={() => void executePanicWipe()}
                    >
                      {busyPowerOp() ? "Wiping..." : "Destroy Vault Now"}
                    </button>
                    <button
                      type="button"
                      class="btn btn-xs"
                      onClick={() => {
                        setWipeStep(0);
                        setWipePhrase("");
                      }}
                    >
                      Cancel
                    </button>
                  </div>
                </Show>
              </div>
            </Show>
          </section>
        </div>
      </div>
    </Show>
  );
}
