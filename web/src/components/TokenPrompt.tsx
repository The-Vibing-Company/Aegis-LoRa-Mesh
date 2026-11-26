import { Show, createSignal } from "solid-js";
import { useStation } from "../store.ts";

export function TokenPrompt() {
  const station = useStation();
  const [tokenInput, setTokenInput] = createSignal("");
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal("");

  const handleSubmit = async (e: Event) => {
    e.preventDefault();
    const val = tokenInput().trim();
    if (!val) {
      setError("Paste the local API token printed by aegis serve.");
      return;
    }
    setBusy(true);
    setError("");
    try {
      await station.submitToken(val);
      setTokenInput("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to verify token");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div class="stage-scroll">
      <div class="instrument-card instrument-card-narrow">
        <div>
          <h1 class="card-title">Connect to local AEGIS daemon</h1>
          <p class="card-subtitle">
            Enter the 256-bit Bearer token printed by <span class="mono">aegis serve</span> (or open
            the <span class="mono">#token=...</span> URL printed by <span class="mono">aegis-lora</span>).
            The token stays in browser memory only and is never written to storage.
          </p>
        </div>

        <Show when={station.authReason()}>
          <div class="danger-box">{station.authReason()}</div>
        </Show>

        <Show when={error()}>
          <div class="danger-box">{error()}</div>
        </Show>

        <form class="field" style={{ gap: "12px" }} onSubmit={(e) => void handleSubmit(e)}>
          <label class="field">
            <span class="field-label">Local API token</span>
            <input
              type="password"
              class="input mono"
              autocomplete="off"
              spellcheck={false}
              placeholder="64-character hex token"
              value={tokenInput()}
              onInput={(e) => setTokenInput(e.currentTarget.value)}
            />
          </label>

          <div class="row-between">
            <span class="board-port">Loopback HTTP only · RAM token</span>
            <button type="submit" class="btn btn-mint" disabled={busy()}>
              {busy() ? "Connecting..." : "Connect session"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
