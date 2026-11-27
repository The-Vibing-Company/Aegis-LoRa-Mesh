import { For, Show, createSignal } from "solid-js";
import { api } from "../api.ts";
import { isBoardUnlocked, isDio0Ok, useStation } from "../store.ts";
import {
  IconChat,
  IconClock,
  IconCpu,
  IconDownload,
  IconEdit,
  IconFlash,
  IconKey,
  IconLock,
  IconNodes,
  IconPair,
  IconRadio,
  IconRefresh,
  IconSignal,
  IconUnlock,
} from "./Icons.tsx";
import { OnboardingStage } from "./OnboardingStage.tsx";

export function HomeDashboard() {
  const station = useStation();
  const [rfBusy, setRfBusy] = createSignal(false);
  const [lockBusy, setLockBusy] = createSignal(false);
  const [editingName, setEditingName] = createSignal(false);
  const [nameDraft, setNameDraft] = createSignal("");
  const [renameBusy, setRenameBusy] = createSignal(false);

  const board = () => station.activeBoard();
  const status = () => station.activeStatus();
  const unlocked = () => isBoardUnlocked(status());
  const dioOk = () => isDio0Ok(status());

  const startRename = () => {
    const cur = status()?.label || board()?.label || board()?.board_id || "";
    setNameDraft(cur);
    setEditingName(true);
  };

  const commitRename = async (e: Event) => {
    e.preventDefault();
    const bid = station.activeBoardId();
    if (!bid) return;
    setRenameBusy(true);
    try {
      await station.renameBoard(bid, nameDraft().trim());
      setEditingName(false);
    } catch (err) {
      station.pushToast("error", "Rename failed", err instanceof Error ? err.message : String(err));
    } finally {
      setRenameBusy(false);
    }
  };

  const resetBoardName = async () => {
    const bid = station.activeBoardId();
    if (!bid) return;
    setRenameBusy(true);
    try {
      await station.renameBoard(bid, "");
      setEditingName(false);
    } catch (err) {
      station.pushToast("error", "Reset failed", err instanceof Error ? err.message : String(err));
    } finally {
      setRenameBusy(false);
    }
  };

  const toggleRf = async () => {
    const bid = station.activeBoardId();
    const st = status();
    if (!bid || !st) return;
    setRfBusy(true);
    try {
      const next = !st.rf_enabled;
      await api.rfEnable(bid, next);
      await station.loadBoardDetails(bid, false);
      station.pushToast(next ? "success" : "info", next ? "RF enabled" : "EMCON active (RF off)");
    } catch (err) {
      station.pushToast("error", "RF toggle failed", err instanceof Error ? err.message : String(err));
    } finally {
      setRfBusy(false);
    }
  };

  const lockActive = async () => {
    const bid = station.activeBoardId();
    if (!bid) return;
    setLockBusy(true);
    try {
      await api.lock(bid);
      await station.loadBoardDetails(bid, false);
      station.pushToast("info", "Vault locked");
    } catch (err) {
      station.pushToast("error", "Lock failed", err instanceof Error ? err.message : String(err));
    } finally {
      setLockBusy(false);
    }
  };

  return (
    <Show
      when={station.data.boards.length > 0 && board()}
      fallback={<OnboardingStage />}
    >
      <div class="mui-page">
        <Show when={station.data.portErrors.length > 0}>
          <div class="warning-box">
            <strong>USB port notice</strong>
            <For each={station.data.portErrors}>
              {(item) => <div class="mono" style={{ "font-size": "12px" }}>{item.error}</div>}
            </For>
          </div>
        </Show>

        {/* Active Node Hero Card */}
        <section class="mui-hero-card">
          <div class="mui-hero-main">
            <div class="mui-hero-avatar">
              {(status()?.label || board()?.label || "AE").slice(0, 2).toUpperCase()}
            </div>
            <div class="mui-hero-meta">
              <div class="mui-hero-title-row">
                <h1 class="mui-hero-title">
                  {status()?.label || board()?.label || board()?.board_id}
                </h1>
                <button
                  type="button"
                  class="btn btn-xs"
                  onClick={startRename}
                  title="Rename this board"
                >
                  <IconEdit size={12} />
                  <span>Rename</span>
                </button>
                <span class={["pill", unlocked() ? "pill-mint" : "pill-amber"]}>
                  {unlocked() ? <IconUnlock size={12} /> : <IconLock size={12} />}
                  <span>
                    {unlocked()
                      ? "Unlocked"
                      : status()?.provisioned === false
                        ? "Unprovisioned"
                        : "Locked"}
                  </span>
                </span>
                <span class={["pill", dioOk() ? "pill-mint" : "pill-crimson"]}>
                  {dioOk() ? "SX1276 Ready" : `DIO0 Fault (${status()?.radio_stage || "?"})`}
                </span>
              </div>
              <Show when={editingName()}>
                <form class="row-gap" style={{ "margin-top": "6px" }} onSubmit={(e) => void commitRename(e)}>
                  <input
                    type="text"
                    class="input input-sm"
                    style={{ "max-width": "240px" }}
                    maxlength={32}
                    placeholder="Custom board name (max 32 chars)"
                    value={nameDraft()}
                    onInput={(e) => setNameDraft(e.currentTarget.value)}
                  />
                  <button type="submit" class="btn btn-xs btn-mint" disabled={renameBusy()}>
                    {renameBusy() ? "Saving..." : "Save"}
                  </button>
                  <Show when={board()?.firmware_label && board()?.label !== board()?.firmware_label}>
                    <button
                      type="button"
                      class="btn btn-xs"
                      disabled={renameBusy()}
                      onClick={() => void resetBoardName()}
                    >
                      Reset ({board()?.firmware_label})
                    </button>
                  </Show>
                  <button
                    type="button"
                    class="btn btn-xs"
                    onClick={() => setEditingName(false)}
                  >
                    Cancel
                  </button>
                </form>
              </Show>
              <div class="mui-hero-sub mono">
                <span>ID: {board()?.board_id}</span>
                <span>Port: {board()?.port}</span>
                <span>FW: {status()?.image || "radio"} {status()?.firmware_version || ""}</span>
                <Show when={station.updateStatus()?.version}>
                  <span>App: v{station.updateStatus()?.version}</span>
                </Show>
              </div>
            </div>
          </div>

          <div class="mui-hero-actions">
            <button
              type="button"
              class="btn btn-mint"
              onClick={() => station.setActiveView("chat")}
            >
              <IconChat size={15} />
              <span>{unlocked() ? "Open Messages" : "Unlock Vault"}</span>
            </button>

            <Show when={unlocked()}>
              <button
                type="button"
                class="btn"
                onClick={() => station.setPairingOpen(true)}
              >
                <IconPair size={15} />
                <span>Pair Contact</span>
              </button>
              <button
                type="button"
                class={["btn", status()?.rf_enabled ? "btn-danger" : ""]}
                disabled={rfBusy()}
                onClick={() => void toggleRf()}
              >
                <IconRadio size={15} />
                <span>
                  {rfBusy() ? "Updating..." : status()?.rf_enabled ? "Disable RF" : "Enable RF"}
                </span>
              </button>
              <button
                type="button"
                class="btn"
                disabled={lockBusy()}
                onClick={() => void lockActive()}
              >
                <IconLock size={15} />
                <span>{lockBusy() ? "Locking..." : "Lock"}</span>
              </button>
            </Show>

            <button
              type="button"
              class={["btn", station.updateCheck()?.update_available ? "btn-mint" : ""]}
              onClick={() => station.setActiveView("flash")}
            >
              <IconDownload size={15} />
              <span>
                {station.updateCheck()?.update_available
                  ? `Update ${station.updateCheck()?.tag}`
                  : "OTA / Flash"}
              </span>
            </button>
          </div>
        </section>

        {/* Modular 2x2 MeshtasticUI Dashboard Grid */}
        <div class="mui-grid-2">
          {/* Card 1: Radio Link */}
          <article class="mui-card">
            <div class="mui-card-head">
              <div class="mui-card-title">
                <IconSignal size={16} />
                <span>LoRa Radio Configuration</span>
              </div>
              <button
                type="button"
                class="btn btn-xs"
                onClick={() => station.setActiveView("radio")}
              >
                Configure
              </button>
            </div>
            <div class="mui-stat-grid">
              <div class="mui-stat">
                <span class="mui-stat-label">Transceiver</span>
                <span class={["mui-stat-val", status()?.rf_enabled ? "txt-mint" : "txt-amber"]}>
                  {status()?.rf_enabled ? "RF Active" : "EMCON (Off)"}
                </span>
              </div>
              <div class="mui-stat">
                <span class="mui-stat-label">TX Power</span>
                <span class="mui-stat-val mono">+{status()?.tx_power_dbm ?? 2} dBm</span>
              </div>
              <div class="mui-stat">
                <span class="mui-stat-label">Channel Mode</span>
                <span class="mui-stat-val">
                  {status()?.rf_mode === "fhss" ? "50-ch FHSS" : "Fixed 915 MHz"}
                </span>
              </div>
              <div class="mui-stat">
                <span class="mui-stat-label">Modem Preset</span>
                <span class="mui-stat-val" style={{ "text-transform": "capitalize" }}>
                  {status()?.preset || "fast"}
                </span>
              </div>
            </div>
            <div class="mui-card-foot mono">
              <span>
                Mesh Key:{" "}
                <strong class={status()?.has_mesh_rf_key ? "txt-mint" : "txt-amber"}>
                  {status()?.has_mesh_rf_key ? "Installed" : "Not set"}
                </strong>
              </span>
              <span>Cover: {status()?.cover_traffic ? `${status()?.cover_mean_secs ?? 30}s` : "Off"}</span>
            </div>
          </article>

          {/* Card 2: Packet Telemetry */}
          <article class="mui-card">
            <div class="mui-card-head">
              <div class="mui-card-title">
                <IconCpu size={16} />
                <span>Packet &amp; Relay Telemetry</span>
              </div>
              <span class="pill mono">{status()?.radio_stage || "idle"}</span>
            </div>
            <div class="mui-stat-grid">
              <div class="mui-stat">
                <span class="mui-stat-label">TX ACK / Attempts</span>
                <span class="mui-stat-val mono">
                  {status()?.counters?.tx_ok ?? 0} / {status()?.counters?.tx_attempts ?? 0}
                </span>
              </div>
              <div class="mui-stat">
                <span class="mui-stat-label">Authenticated RX</span>
                <span class="mui-stat-val mono txt-mint">{status()?.counters?.rx_ok ?? 0}</span>
              </div>
              <div class="mui-stat">
                <span class="mui-stat-label">Blind Relays</span>
                <span class="mui-stat-val mono">{status()?.counters?.forwards ?? 0}</span>
              </div>
              <div class="mui-stat">
                <span class="mui-stat-label">CRC / Auth Drops</span>
                <span class="mui-stat-val mono">
                  {status()?.counters?.rx_crc_bad ?? 0} / {status()?.counters?.auth_fail ?? 0}
                </span>
              </div>
            </div>
            <div class="mui-card-foot mono">
              <span>Replay drops: {status()?.counters?.replay_drop ?? 0}</span>
              <span>Chaff TX: {status()?.counters?.chaff_tx ?? 0}</span>
            </div>
          </article>

          {/* Card 3: Vault & UTC Clock */}
          <article class="mui-card">
            <div class="mui-card-head">
              <div class="mui-card-title">
                <IconKey size={16} />
                <span>Vault &amp; Time Sync</span>
              </div>
              <span class={["pill", status()?.time_valid ? "pill-mint" : "pill-amber"]}>
                {status()?.time_valid ? "UTC Synced" : "Unsynced"}
              </span>
            </div>
            <div class="mui-stat-grid">
              <div class="mui-stat">
                <span class="mui-stat-label">Paired Contacts</span>
                <span class="mui-stat-val mono">{status()?.contacts_count ?? station.activeContacts().length}</span>
              </div>
              <div class="mui-stat">
                <span class="mui-stat-label">Locked Blind Relay</span>
                <span class="mui-stat-val">
                  {status()?.relay_while_locked ? "Enabled" : "Disabled"}
                </span>
              </div>
            </div>
            <div class="mui-card-foot">
              <span class="mono" style={{ "font-size": "12px", color: "var(--muted)" }}>
                {status()?.unix_seconds
                  ? new Date((status()?.unix_seconds ?? 0) * 1000).toISOString()
                  : "Sync UTC clock for 50-channel FHSS"}
              </span>
              <button
                type="button"
                class="btn btn-xs"
                disabled={station.busySyncAll()}
                onClick={() => void station.syncAllClocks()}
              >
                <IconClock size={12} />
                <span>Sync All</span>
              </button>
            </div>
          </article>

          {/* Card 4: Attached Boards & BOOTSEL */}
          <article class="mui-card">
            <div class="mui-card-head">
              <div class="mui-card-title">
                <IconNodes size={16} />
                <span>USB Fleet ({station.data.boards.length})</span>
              </div>
              <div class="row-gap">
                <button
                  type="button"
                  class="btn btn-xs"
                  onClick={() => void station.rescanBoards()}
                >
                  <IconRefresh size={12} />
                </button>
                <button
                  type="button"
                  class="btn btn-xs"
                  onClick={() => {
                    void station.refreshFlashStatus();
                    station.setActiveView("flash");
                  }}
                >
                  <IconFlash size={12} />
                  <span>Flash</span>
                </button>
              </div>
            </div>

            <div class="mui-mini-list">
              <For each={station.data.boards}>
                {(b) => {
                  const st = () => station.data.statuses[b.board_id];
                  const active = () => station.activeBoardId() === b.board_id;
                  return (
                    <button
                      type="button"
                      class={["mui-mini-row", { active: active() }]}
                      onClick={() => void station.selectBoard(b.board_id)}
                    >
                      <span class="mui-mini-name">{st()?.label || b.label || b.board_id}</span>
                      <div class="row-gap">
                        <span class={["pill", isBoardUnlocked(st()) ? "pill-mint" : "pill-amber"]}>
                          {isBoardUnlocked(st()) ? "Open" : "Locked"}
                        </span>
                        <span class="mono" style={{ "font-size": "11px", color: "var(--muted)" }}>
                          {b.port.split("/").pop()}
                        </span>
                      </div>
                    </button>
                  );
                }}
              </For>
            </div>

            <Show when={station.data.bootselDevices.length > 0}>
              <div class="bootsel-banner" style={{ margin: "4px 0 0" }}>
                <span>{station.data.bootselDevices.length} RP2350 BOOTSEL detected</span>
                <button
                  type="button"
                  class="btn btn-xs btn-amber"
                  onClick={() => station.setActiveView("flash")}
                >
                  Open Flasher
                </button>
              </div>
            </Show>
          </article>
        </div>
      </div>
    </Show>
  );
}
