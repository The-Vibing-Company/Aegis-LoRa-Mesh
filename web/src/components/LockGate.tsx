import { Show, createSignal } from "solid-js";
import { api } from "../api.ts";
import { useStation } from "../store.ts";

export function LockGate() {
  const station = useStation();

  // Unlock state
  const [pin, setPin] = createSignal("");
  const [unlockBusy, setUnlockBusy] = createSignal(false);
  const [unlockError, setUnlockError] = createSignal("");

  // Provision state
  const [label, setLabel] = createSignal("");
  const [newPin, setNewPin] = createSignal("");
  const [confirmPin, setConfirmPin] = createSignal("");
  const [duressPin, setDuressPin] = createSignal("");
  const [relayWhileLocked, setRelayWhileLocked] = createSignal(false);
  const [provBusy, setProvBusy] = createSignal(false);
  const [provError, setProvError] = createSignal("");

  const handleUnlock = async (e: Event) => {
    e.preventDefault();
    const bid = station.activeBoardId();
    if (!bid) return;
    if (!pin()) {
      setUnlockError("Enter your vault PIN.");
      return;
    }
    setUnlockBusy(true);
    setUnlockError("");
    try {
      await api.unlock(bid, pin());
      setPin("");
      station.pushToast("success", "Vault unlocked", `Board ${bid} ready`);
      await station.loadBoardDetails(bid);
    } catch (err) {
      setUnlockError(err instanceof Error ? err.message : "Unlock failed");
    } finally {
      setUnlockBusy(false);
    }
  };

  const handleProvision = async (e: Event) => {
    e.preventDefault();
    const bid = station.activeBoardId();
    if (!bid) return;
    const cleanLabel = label().trim();
    if (!cleanLabel) {
      setProvError("Enter a station label (for example: alice or relay-01).");
      return;
    }
    if (newPin().length < 4) {
      setProvError("PIN must be at least 4 characters.");
      return;
    }
    if (newPin() !== confirmPin()) {
      setProvError("PIN confirmation does not match.");
      return;
    }
    if (duressPin() && duressPin() === newPin()) {
      setProvError("Duress PIN must differ from primary PIN.");
      return;
    }
    setProvBusy(true);
    setProvError("");
    try {
      await api.provision(bid, {
        label: cleanLabel,
        pin: newPin(),
        duress_pin: duressPin() || undefined,
        relay_while_locked: relayWhileLocked(),
      });
      setLabel("");
      setNewPin("");
      setConfirmPin("");
      setDuressPin("");
      station.pushToast("success", "Vault provisioned", `${cleanLabel} is unlocked`);
      await station.loadBoardDetails(bid);
    } catch (err) {
      setProvError(err instanceof Error ? err.message : "Provisioning failed");
    } finally {
      setProvBusy(false);
    }
  };

  const status = () => station.activeStatus();
  const board = () => station.activeBoard();

  return (
    <div class="stage-scroll">
      <div class="instrument-card instrument-card-narrow">
        <Show when={status()?.locked_out_wiped}>
          <div class="danger-box">
            <strong>Vault wiped or faulted</strong>
            <span>
              This board&apos;s cryptographic vault was wiped (panic/duress trigger or flash fault).
              Re-provision a fresh identity below to initialize new keys.
            </span>
          </div>
        </Show>

        <Show
          when={status()?.provisioned && !status()?.locked_out_wiped}
          fallback={
            <>
              <div>
                <h1 class="card-title">
                  Provision new vault ({board()?.label || board()?.board_id})
                </h1>
                <p class="card-subtitle">
                  Creates an Argon2id-protected identity keypair inside RP2350 flash. Keys never
                  leave the microcontroller.
                </p>
              </div>

              <Show when={provError()}>
                <div class="danger-box">{provError()}</div>
              </Show>

              <form class="field" style={{ gap: "12px" }} onSubmit={(e) => void handleProvision(e)}>
                <label class="field">
                  <span class="field-label">Node label</span>
                  <input
                    type="text"
                    class="input"
                    placeholder="alice"
                    maxlength={32}
                    value={label()}
                    onInput={(e) => setLabel(e.currentTarget.value)}
                  />
                </label>

                <label class="field">
                  <span class="field-label">Vault PIN (Argon2id)</span>
                  <input
                    type="password"
                    class="input mono"
                    autocomplete="new-password"
                    placeholder="Minimum 4 characters"
                    value={newPin()}
                    onInput={(e) => setNewPin(e.currentTarget.value)}
                  />
                </label>

                <label class="field">
                  <span class="field-label">Confirm PIN</span>
                  <input
                    type="password"
                    class="input mono"
                    autocomplete="new-password"
                    value={confirmPin()}
                    onInput={(e) => setConfirmPin(e.currentTarget.value)}
                  />
                </label>

                <label class="field">
                  <span class="field-label">Duress PIN (optional — triggers silent wipe)</span>
                  <input
                    type="password"
                    class="input mono"
                    autocomplete="new-password"
                    placeholder="Leave blank to disable"
                    value={duressPin()}
                    onInput={(e) => setDuressPin(e.currentTarget.value)}
                  />
                </label>

                <label class="checkbox-row">
                  <input
                    type="checkbox"
                    checked={relayWhileLocked()}
                    onChange={(e) => setRelayWhileLocked(e.currentTarget.checked)}
                  />
                  <span>
                    Allow blind mesh relay while locked (forwards encrypted packets without
                    unlocking contacts)
                  </span>
                </label>

                <div class="row-between">
                  <span class="board-port mono">{board()?.port}</span>
                  <button type="submit" class="btn btn-mint" disabled={provBusy()}>
                    {provBusy() ? "Provisioning..." : "Provision and unlock"}
                  </button>
                </div>
              </form>
            </>
          }
        >
          <>
            <div>
              <h1 class="card-title">
                Vault locked: {status()?.label || board()?.label || board()?.board_id}
              </h1>
              <p class="card-subtitle">
                Enter the Argon2id vault PIN to decrypt contacts and enable messaging on{" "}
                <span class="mono">{board()?.port || board()?.board_id}</span>.
              </p>
            </div>

            <Show when={unlockError()}>
              <div class="danger-box">{unlockError()}</div>
            </Show>

            <form class="field" style={{ gap: "12px" }} onSubmit={(e) => void handleUnlock(e)}>
              <label class="field">
                <span class="field-label">Vault PIN</span>
                <input
                  type="password"
                  class="input mono"
                  autocomplete="current-password"
                  placeholder="Enter PIN"
                  value={pin()}
                  onInput={(e) => setPin(e.currentTarget.value)}
                />
              </label>

              <div class="row-between">
                <span class="board-port mono">
                  {status()?.relay_while_locked ? "Blind relay active" : "Relay off while locked"}
                </span>
                <button type="submit" class="btn btn-mint" disabled={unlockBusy()}>
                  {unlockBusy() ? "Deriving key..." : "Unlock vault"}
                </button>
              </div>
            </form>
          </>
        </Show>
      </div>
    </div>
  );
}
