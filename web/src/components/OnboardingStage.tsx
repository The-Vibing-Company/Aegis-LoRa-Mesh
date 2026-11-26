import { For, Show } from "solid-js";
import { useStation } from "../store.ts";
import { FlashPanel } from "./FlashModal.tsx";

export function OnboardingStage() {
  const station = useStation();

  return (
    <div class="stage-scroll">
      <div class="instrument-card">
        <div class="row-between">
          <div>
            <h1 class="card-title">Plug in your Pico 2 W</h1>
            <p class="card-subtitle">
              No AEGIS-LoRa serial nodes are attached yet. Connect a flashed RP2350 node or flash one below.
            </p>
          </div>
          <button
            type="button"
            class="btn btn-mint"
            disabled={station.busyRescan()}
            onClick={() => void station.rescanBoards()}
          >
            {station.busyRescan() ? "Scanning..." : "Rescan USB"}
          </button>
        </div>

        <Show when={station.data.portErrors.length > 0}>
          <div class="warning-box">
            <strong>USB serial port notices</strong>
            <For each={station.data.portErrors}>
              {(item) => <div class="mono" style={{ "font-size": "12px" }}>{item.error}</div>}
            </For>
          </div>
        </Show>

        <div class="steps-grid">
          <div class="step-box">
            <span class="step-num">Step 1</span>
            <span class="step-heading">Connect hardware</span>
            <span class="step-body">
              Attach a Pico 2 W + RFM95W 915 MHz node over USB data cable. Verify antenna is fitted before high TX power.
            </span>
          </div>
          <div class="step-box">
            <span class="step-num">Step 2</span>
            <span class="step-heading">BOOTSEL if blank</span>
            <span class="step-body">
              For a brand-new board, hold the white BOOTSEL button while plugging USB so RP2350 mounts as a drive.
            </span>
          </div>
          <div class="step-box">
            <span class="step-num">Step 3</span>
            <span class="step-heading">Unlock &amp; pair</span>
            <span class="step-body">
              Once flashed and detected, provision an Argon2id PIN, sync UTC clocks, and pair via 6-word SAS.
            </span>
          </div>
        </div>

        <FlashPanel embedded={true} />
      </div>
    </div>
  );
}
