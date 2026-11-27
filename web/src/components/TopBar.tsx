import { For, Show } from "solid-js";
import { isBoardUnlocked, isDio0Ok, useStation } from "../store.ts";
import {
  IconClock,
  IconDownload,
  IconLock,
  IconMoon,
  IconPower,
  IconRefresh,
  IconShieldLogo,
  IconSignal,
  IconSun,
  IconUnlock,
} from "./Icons.tsx";

export function TopBar() {
  const station = useStation();

  const sseLabel = () => {
    switch (station.sseState()) {
      case "live":
        return "Live";
      case "reconnecting":
        return "Syncing";
      case "auth_required":
        return "Auth";
      default:
        return "Offline";
    }
  };

  const sseTone = () => {
    switch (station.sseState()) {
      case "live":
        return "pill-mint";
      case "reconnecting":
        return "pill-amber";
      case "auth_required":
        return "pill-crimson";
      default:
        return "";
    }
  };

  const status = () => station.activeStatus();
  const unlocked = () => isBoardUnlocked(status());
  const dioOk = () => isDio0Ok(status());

  return (
    <header class="mui-topbar">
      <div class="mui-topbar-left">
        <div class="mui-brand-title">
          <Show when={!station.hasToken()}>
            <IconShieldLogo size={22} />
          </Show>
          <span class="mui-brand-name">AEGIS-LoRa</span>
          <span class="mui-brand-tag mono">PQ-LoRa</span>
        </div>

        <Show when={station.hasToken() && station.data.boards.length > 0}>
          <div class="mui-board-switcher">
            <select
              class="mui-board-select"
              aria-label="Active Pico 2 W board"
              value={station.activeBoardId() ?? ""}
              onChange={(e) => void station.selectBoard(e.currentTarget.value)}
            >
              <For each={station.data.boards}>
                {(b) => {
                  const st = () => station.data.statuses[b.board_id];
                  const lockTag = () =>
                    isBoardUnlocked(st())
                      ? "Unlocked"
                      : st()?.provisioned === false
                        ? "New"
                        : "Locked";
                  return (
                    <option value={b.board_id} selected={station.activeBoardId() === b.board_id}>
                      {st()?.label || b.label || b.board_id} ({lockTag()})
                    </option>
                  );
                }}
              </For>
            </select>
          </div>
        </Show>

        <span class={["pill", sseTone()]}>
          <span
            class={[
              "led",
              station.sseState() === "live"
                ? "led-mint"
                : station.sseState() === "reconnecting"
                  ? "led-amber"
                  : "led-crimson",
            ]}
            aria-hidden="true"
          />
          <span>{sseLabel()}</span>
        </span>

        <Show when={status()}>
          <span class={["pill hide-sm", unlocked() ? "pill-mint" : "pill-amber"]}>
            {unlocked() ? <IconUnlock size={12} /> : <IconLock size={12} />}
            <span>{unlocked() ? "Vault Open" : "Locked"}</span>
          </span>

          <span class={["pill hide-sm", status()?.rf_enabled ? "pill-mint" : ""]}>
            <IconSignal size={12} />
            <span>
              {status()?.rf_enabled ? "RF ON" : "EMCON"} · +{status()?.tx_power_dbm ?? 2}dBm{" "}
              {status()?.rf_mode === "fhss" ? "FHSS" : "915M"}
            </span>
          </span>

          <Show when={!dioOk()}>
            <span class="pill pill-crimson">DIO0 Fault</span>
          </Show>
        </Show>
      </div>

      <div class="mui-topbar-right">
        <Show when={station.hasToken() && station.updateCheck()?.update_available}>
          <button
            type="button"
            class="btn btn-sm btn-mint"
            onClick={() => station.setActiveView("flash")}
            title="New AEGIS-LoRa OTA update available"
          >
            <IconDownload size={14} />
            <span class="hide-md">Update {station.updateCheck()?.tag}</span>
          </button>
        </Show>

        <Show when={station.hasToken()}>
          <button
            type="button"
            class="btn btn-sm"
            disabled={station.busyRescan()}
            onClick={() => void station.rescanBoards()}
            title="Rescan USB serial and BOOTSEL boards"
          >
            <IconRefresh size={14} />
            <span class="hide-md">{station.busyRescan() ? "Scanning..." : "Rescan"}</span>
          </button>

          <button
            type="button"
            class="btn btn-sm"
            disabled={station.busySyncAll() || station.data.boards.length === 0}
            onClick={() => void station.syncAllClocks()}
            title="Sync UTC clock on all attached boards"
          >
            <IconClock size={14} />
            <span class="hide-md">{station.busySyncAll() ? "Syncing..." : "Sync UTC"}</span>
          </button>
        </Show>

        <button
          type="button"
          class="btn btn-sm"
          onClick={() => station.toggleTheme()}
          title={station.theme() === "dark" ? "Switch to light theme" : "Switch to MUI dark theme"}
        >
          {station.theme() === "dark" ? <IconSun size={14} /> : <IconMoon size={14} />}
        </button>

        <Show when={station.hasToken()}>
          <button
            type="button"
            class="btn btn-sm"
            onClick={() => station.logoutToken()}
            title="Clear API token from browser memory"
          >
            <IconPower size={14} />
          </button>
        </Show>
      </div>
    </header>
  );
}
