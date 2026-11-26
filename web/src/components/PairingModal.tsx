import { For, Show, createEffect, createSignal } from "solid-js";
import { api } from "../api.ts";
import { useStation } from "../store.ts";

function downloadTextFile(filename: string, content: string) {
  const blob = new Blob([content], { type: "text/plain;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

function SasSlab(props: { words: string[]; fingerprint: string; subtitle?: string }) {
  return (
    <div class="sas-slab">
      <div class="sas-header">
        <div>
          <div style={{ "font-weight": "600", "font-size": "14px" }}>
            Spoken 6-word SAS verification
          </div>
          <div style={{ "font-size": "12px", color: "var(--muted)" }}>
            {props.subtitle || "Read these six words aloud in person or over a trusted voice channel."}
          </div>
        </div>
        <span class="pill pill-pine">Verify match</span>
      </div>

      <div class="sas-grid">
        <For each={props.words}>
          {(word, idx) => (
            <div class="sas-slot">
              <span class="sas-idx">{idx() + 1}.</span>
              <span class="sas-word">{word}</span>
            </div>
          )}
        </For>
      </div>

      <div class="sas-fp">Fingerprint: {props.fingerprint}</div>
    </div>
  );
}

export function PairingModal() {
  const station = useStation();
  const [tab, setTab] = createSignal<"offer" | "accept" | "local">("offer");

  // Start offer tab
  const [offerRecord, setOfferRecord] = createSignal("");
  const [peerResponseInput, setPeerResponseInput] = createSignal("");
  const [offerMyConfirmRecord, setOfferMyConfirmRecord] = createSignal("");
  const [offerPeerConfirmInput, setOfferPeerConfirmInput] = createSignal("");
  const [offerSasWords, setOfferSasWords] = createSignal<string[]>([]);
  const [offerFp, setOfferFp] = createSignal("");
  const [offerReplace, setOfferReplace] = createSignal(false);
  const [offerContactId, setOfferContactId] = createSignal<number | null>(null);
  const [offerAlias, setOfferAlias] = createSignal("");

  // Accept offer tab
  const [incomingOfferInput, setIncomingOfferInput] = createSignal("");
  const [acceptResponseRecord, setAcceptResponseRecord] = createSignal("");
  const [acceptMyConfirmRecord, setAcceptMyConfirmRecord] = createSignal("");
  const [acceptPeerConfirmInput, setAcceptPeerConfirmInput] = createSignal("");
  const [acceptSasWords, setAcceptSasWords] = createSignal<string[]>([]);
  const [acceptFp, setAcceptFp] = createSignal("");
  const [acceptReplace, setAcceptReplace] = createSignal(false);
  const [acceptContactId, setAcceptContactId] = createSignal<number | null>(null);
  const [acceptAlias, setAcceptAlias] = createSignal("");

  // Pair local boards tab
  const [boardA, setBoardA] = createSignal("");
  const [boardB, setBoardB] = createSignal("");
  const [aliasA, setAliasA] = createSignal("");
  const [aliasB, setAliasB] = createSignal("");
  const [localReplace, setLocalReplace] = createSignal(false);
  const [localResult, setLocalResult] = createSignal<{
    contact_id_a: number;
    contact_id_b: number;
    fingerprint: string;
    sas_words: string[];
  } | null>(null);

  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal("");

  createEffect(
    () => station.unlockedBoards().map((b) => b.board_id),
    (ids) => {
      if (ids.length > 0 && (!boardA() || !ids.includes(boardA()))) {
        setBoardA(ids[0]);
      }
      if (ids.length > 1 && (!boardB() || !ids.includes(boardB()) || boardB() === boardA())) {
        setBoardB(ids.find((id) => id !== (boardA() || ids[0])) ?? ids[1]);
      }
    }
  );

  const copyRecord = async (text: string, label: string) => {
    try {
      await navigator.clipboard.writeText(text);
      station.pushToast("info", `${label} copied`);
    } catch {
      station.pushToast("warn", "Clipboard unavailable", "Select and copy the record text manually.");
    }
  };

  const readAegisFile = (file: File, setter: (v: string) => void) => {
    const reader = new FileReader();
    reader.onload = () => {
      const content = typeof reader.result === "string" ? reader.result.trim() : "";
      setter(content);
    };
    reader.readAsText(file);
  };

  const startOffer = async () => {
    const bid = station.activeBoardId();
    if (!bid) return;
    setBusy(true);
    setError("");
    setOfferContactId(null);
    setOfferMyConfirmRecord("");
    setOfferPeerConfirmInput("");
    setOfferSasWords([]);
    setOfferFp("");
    try {
      const res = await api.pairOffer(bid);
      setOfferRecord(res.record);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const importPeerResponse = async () => {
    const bid = station.activeBoardId();
    const rec = peerResponseInput().trim();
    if (!bid || !rec) return;
    setBusy(true);
    setError("");
    try {
      const res = await api.pairImportResponse(bid, rec);
      setOfferMyConfirmRecord(res.confirm);
      setOfferSasWords(res.sas_words ?? []);
      setOfferFp(res.fingerprint ?? "");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const confirmInitiator = async () => {
    const bid = station.activeBoardId();
    const rec = offerPeerConfirmInput().trim();
    if (!bid || !rec) return;
    setBusy(true);
    setError("");
    try {
      const res = await api.pairConfirm(bid, rec, offerReplace());
      setOfferContactId(res.contact_id);
      if (offerAlias().trim()) {
        await api.renameContact(bid, res.contact_id, offerAlias().trim());
      }
      await station.loadBoardDetails(bid, false);
      station.pushToast("success", `Paired contact #${res.contact_id}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const respondToOffer = async () => {
    const bid = station.activeBoardId();
    const rec = incomingOfferInput().trim();
    if (!bid || !rec) return;
    setBusy(true);
    setError("");
    setAcceptContactId(null);
    setAcceptPeerConfirmInput("");
    try {
      const res = await api.pairRespond(bid, rec);
      setAcceptResponseRecord(res.response);
      setAcceptMyConfirmRecord(res.confirm);
      setAcceptSasWords(res.sas_words ?? []);
      setAcceptFp(res.fingerprint ?? "");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const confirmResponder = async () => {
    const bid = station.activeBoardId();
    const rec = acceptPeerConfirmInput().trim();
    if (!bid || !rec) return;
    setBusy(true);
    setError("");
    try {
      const res = await api.pairConfirm(bid, rec, acceptReplace());
      setAcceptContactId(res.contact_id);
      if (acceptAlias().trim()) {
        await api.renameContact(bid, res.contact_id, acceptAlias().trim());
      }
      await station.loadBoardDetails(bid, false);
      station.pushToast("success", `Paired contact #${res.contact_id}`);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const abortPairing = async () => {
    const bid = station.activeBoardId();
    if (!bid) return;
    setBusy(true);
    setError("");
    try {
      await api.pairAbort(bid);
      setOfferRecord("");
      setPeerResponseInput("");
      setOfferMyConfirmRecord("");
      setOfferPeerConfirmInput("");
      setOfferSasWords([]);
      setOfferFp("");
      setOfferContactId(null);
      setIncomingOfferInput("");
      setAcceptResponseRecord("");
      setAcceptMyConfirmRecord("");
      setAcceptPeerConfirmInput("");
      setAcceptSasWords([]);
      setAcceptFp("");
      setAcceptContactId(null);
      station.pushToast("info", "Pairing session aborted");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const disableRfForPairing = async () => {
    const bid = station.activeBoardId();
    if (!bid) return;
    setBusy(true);
    setError("");
    try {
      await api.rfEnable(bid, false);
      await station.loadBoardDetails(bid, false);
      station.pushToast("info", "RF disabled for pairing");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  const runPairLocal = async () => {
    if (!boardA() || !boardB() || boardA() === boardB()) {
      setError("Select two distinct unlocked boards.");
      return;
    }
    setBusy(true);
    setError("");
    setLocalResult(null);
    try {
      const res = await api.pairLocal({
        board_a: boardA(),
        board_b: boardB(),
        alias_a: aliasA().trim() || undefined,
        alias_b: aliasB().trim() || undefined,
        replace: localReplace(),
      });
      setLocalResult({
        contact_id_a: res.contact_id_a,
        contact_id_b: res.contact_id_b,
        fingerprint: res.fingerprint,
        sas_words: res.sas_words ?? [],
      });
      await Promise.all([
        station.loadBoardDetails(boardA(), false),
        station.loadBoardDetails(boardB(), false),
      ]);
      station.pushToast("success", "Paired both local boards");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Show when={station.pairingOpen()}>
      <div
        class="modal-backdrop"
        role="dialog"
        aria-modal="true"
        aria-label="Pair contact"
        onClick={(e) => {
          if (e.target === e.currentTarget) station.setPairingOpen(false);
        }}
      >
        <div class="modal-panel">
          <div class="modal-header">
            <h2 class="modal-title">
              Pair contact ({station.activeStatus()?.label || station.activeBoardId()})
            </h2>
            <button
              type="button"
              class="btn btn-sm"
              onClick={() => station.setPairingOpen(false)}
            >
              Close
            </button>
          </div>

          <div class="tabs-bar" role="tablist">
            <button
              type="button"
              role="tab"
              aria-selected={tab() === "offer" ? "true" : "false"}
              class={["tab-btn", { active: tab() === "offer" }]}
              onClick={() => {
                setTab("offer");
                setError("");
              }}
            >
              Start offer
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={tab() === "accept" ? "true" : "false"}
              class={["tab-btn", { active: tab() === "accept" }]}
              onClick={() => {
                setTab("accept");
                setError("");
              }}
            >
              Accept offer
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={tab() === "local" ? "true" : "false"}
              class={["tab-btn", { active: tab() === "local" }]}
              onClick={() => {
                setTab("local");
                setError("");
              }}
            >
              Pair local boards
            </button>
          </div>

          <div class="modal-body">
            <Show when={station.activeStatus()?.rf_enabled}>
              <div class="warning-box">
                <div class="row-between">
                  <span>
                    RF must be temporarily disabled on the active board while pairing.
                  </span>
                  <button
                    type="button"
                    class="btn btn-xs btn-amber"
                    disabled={busy()}
                    onClick={() => void disableRfForPairing()}
                  >
                    Disable RF now
                  </button>
                </div>
              </div>
            </Show>

            <Show when={error()}>
              <div class="danger-box">{error()}</div>
            </Show>

            {/* Tab 1: Start offer */}
            <Show when={tab() === "offer"}>
              <div class="well-box" style={{ display: "flex", "flex-direction": "column", gap: "10px" }}>
                <div class="row-between">
                  <span style={{ "font-weight": "600" }}>Step 1: Generate pairing offer</span>
                  <div class="row-gap">
                    <button
                      type="button"
                      class="btn btn-sm btn-mint"
                      disabled={busy()}
                      onClick={() => void startOffer()}
                    >
                      Generate offer
                    </button>
                    <button
                      type="button"
                      class="btn btn-sm"
                      disabled={busy()}
                      onClick={() => void abortPairing()}
                    >
                      Abort
                    </button>
                  </div>
                </div>

                <Show when={offerRecord()}>
                  <textarea
                    class="textarea mono"
                    readonly
                    rows={3}
                    value={offerRecord()}
                  />
                  <div class="row-gap">
                    <button
                      type="button"
                      class="btn btn-xs"
                      onClick={() => void copyRecord(offerRecord(), "Offer")}
                    >
                      Copy AEGIS1 offer
                    </button>
                    <button
                      type="button"
                      class="btn btn-xs"
                      onClick={() => downloadTextFile("aegis-offer.aegis", offerRecord() + "\n")}
                    >
                      Download offer.aegis
                    </button>
                  </div>
                </Show>
              </div>

              <div class="well-box" style={{ display: "flex", "flex-direction": "column", gap: "10px" }}>
                <div class="row-between">
                  <span style={{ "font-weight": "600" }}>Step 2: Import peer response</span>
                  <label class="btn btn-xs" style={{ cursor: "pointer" }}>
                    Upload .aegis file
                    <input
                      type="file"
                      accept=".aegis,.txt,text/plain"
                      style={{ display: "none" }}
                      onChange={(e) => {
                        const file = e.currentTarget.files?.[0];
                        if (file) readAegisFile(file, setPeerResponseInput);
                      }}
                    />
                  </label>
                </div>

                <textarea
                  class="textarea mono"
                  rows={3}
                  placeholder="Paste AEGIS1:... response record from peer"
                  value={peerResponseInput()}
                  onInput={(e) => setPeerResponseInput(e.currentTarget.value)}
                />

                <div>
                  <button
                    type="button"
                    class="btn btn-sm btn-primary"
                    disabled={busy() || !peerResponseInput().trim()}
                    onClick={() => void importPeerResponse()}
                  >
                    Import response &amp; compute SAS
                  </button>
                </div>
              </div>

              <Show when={offerSasWords().length > 0}>
                <SasSlab words={offerSasWords()} fingerprint={offerFp()} />

                <div class="well-box" style={{ display: "flex", "flex-direction": "column", gap: "10px" }}>
                  <div style={{ "font-weight": "600" }}>
                    Step 3: Share your confirm record &amp; paste peer&apos;s confirm record
                  </div>
                  <div style={{ "font-size": "12px", color: "var(--muted)" }}>
                    Send your confirm record below to your peer so they can finalize pairing on their board.
                  </div>
                  <textarea
                    class="textarea mono"
                    readonly
                    rows={2}
                    value={offerMyConfirmRecord()}
                  />
                  <div class="row-gap">
                    <button
                      type="button"
                      class="btn btn-xs"
                      onClick={() => void copyRecord(offerMyConfirmRecord(), "Confirm record")}
                    >
                      Copy your confirm record
                    </button>
                    <button
                      type="button"
                      class="btn btn-xs"
                      onClick={() =>
                        downloadTextFile("aegis-confirm.aegis", offerMyConfirmRecord() + "\n")
                      }
                    >
                      Download confirm.aegis
                    </button>
                  </div>

                  <div class="row-between" style={{ "margin-top": "4px" }}>
                    <span class="field-label">Peer&apos;s confirm record</span>
                    <label class="btn btn-xs" style={{ cursor: "pointer" }}>
                      Upload confirm .aegis
                      <input
                        type="file"
                        accept=".aegis,.txt,text/plain"
                        style={{ display: "none" }}
                        onChange={(e) => {
                          const file = e.currentTarget.files?.[0];
                          if (file) readAegisFile(file, setOfferPeerConfirmInput);
                        }}
                      />
                    </label>
                  </div>
                  <textarea
                    class="textarea mono"
                    rows={2}
                    placeholder="Paste peer AEGIS1:... confirm record"
                    value={offerPeerConfirmInput()}
                    onInput={(e) => setOfferPeerConfirmInput(e.currentTarget.value)}
                  />

                  <div class="row-gap">
                    <label class="field" style={{ flex: "1" }}>
                      <span class="field-label">Peer alias (optional)</span>
                      <input
                        type="text"
                        class="input input-sm"
                        placeholder="e.g. bob"
                        value={offerAlias()}
                        onInput={(e) => setOfferAlias(e.currentTarget.value)}
                      />
                    </label>
                    <label class="checkbox-row" style={{ "padding-top": "18px" }}>
                      <input
                        type="checkbox"
                        checked={offerReplace()}
                        onChange={(e) => setOfferReplace(e.currentTarget.checked)}
                      />
                      <span>Replace if existing</span>
                    </label>
                  </div>

                  <div class="row-between">
                    <span style={{ "font-size": "12px", color: "var(--muted)" }}>
                      Verify the 6-word SAS matches your peer before confirming.
                    </span>
                    <button
                      type="button"
                      class="btn btn-pine"
                      disabled={busy() || !offerPeerConfirmInput().trim()}
                      onClick={() => void confirmInitiator()}
                    >
                      Confirm pairing
                    </button>
                  </div>

                  <Show when={offerContactId() !== null}>
                    <div class="success-box">
                      Saved as contact #{offerContactId()}. Share your confirm record above with your
                      peer if they have not confirmed yet.
                    </div>
                  </Show>
                </div>
              </Show>
            </Show>

            {/* Tab 2: Accept offer */}
            <Show when={tab() === "accept"}>
              <div class="well-box" style={{ display: "flex", "flex-direction": "column", gap: "10px" }}>
                <div class="row-between">
                  <span style={{ "font-weight": "600" }}>Step 1: Paste or upload peer offer</span>
                  <label class="btn btn-xs" style={{ cursor: "pointer" }}>
                    Upload .aegis file
                    <input
                      type="file"
                      accept=".aegis,.txt,text/plain"
                      style={{ display: "none" }}
                      onChange={(e) => {
                        const file = e.currentTarget.files?.[0];
                        if (file) readAegisFile(file, setIncomingOfferInput);
                      }}
                    />
                  </label>
                </div>

                <textarea
                  class="textarea mono"
                  rows={3}
                  placeholder="Paste AEGIS1:... offer record"
                  value={incomingOfferInput()}
                  onInput={(e) => setIncomingOfferInput(e.currentTarget.value)}
                />

                <div class="row-gap">
                  <button
                    type="button"
                    class="btn btn-sm btn-primary"
                    disabled={busy() || !incomingOfferInput().trim()}
                    onClick={() => void respondToOffer()}
                  >
                    Respond &amp; compute SAS
                  </button>
                  <button
                    type="button"
                    class="btn btn-sm"
                    disabled={busy()}
                    onClick={() => void abortPairing()}
                  >
                    Abort
                  </button>
                </div>
              </div>

              <Show when={acceptResponseRecord()}>
                <div class="well-box" style={{ display: "flex", "flex-direction": "column", gap: "8px" }}>
                  <div style={{ "font-weight": "600" }}>
                    Step 2: Send response &amp; your confirm record to initiator
                  </div>
                  <span class="field-label">Your response record</span>
                  <textarea
                    class="textarea mono"
                    readonly
                    rows={3}
                    value={acceptResponseRecord()}
                  />
                  <div class="row-gap">
                    <button
                      type="button"
                      class="btn btn-xs"
                      onClick={() => void copyRecord(acceptResponseRecord(), "Response")}
                    >
                      Copy AEGIS1 response
                    </button>
                    <button
                      type="button"
                      class="btn btn-xs"
                      onClick={() =>
                        downloadTextFile("aegis-response.aegis", acceptResponseRecord() + "\n")
                      }
                    >
                      Download response.aegis
                    </button>
                  </div>
                  <Show when={acceptMyConfirmRecord()}>
                    <span class="field-label">Your confirm record</span>
                    <textarea
                      class="textarea mono"
                      readonly
                      rows={2}
                      value={acceptMyConfirmRecord()}
                    />
                    <div class="row-gap">
                      <button
                        type="button"
                        class="btn btn-xs"
                        onClick={() => void copyRecord(acceptMyConfirmRecord(), "Confirm record")}
                      >
                        Copy your confirm record
                      </button>
                      <button
                        type="button"
                        class="btn btn-xs"
                        onClick={() =>
                          downloadTextFile("aegis-confirm.aegis", acceptMyConfirmRecord() + "\n")
                        }
                      >
                        Download confirm.aegis
                      </button>
                    </div>
                  </Show>
                </div>
              </Show>

              <Show when={acceptSasWords().length > 0}>
                <SasSlab words={acceptSasWords()} fingerprint={acceptFp()} />

                <div class="well-box" style={{ display: "flex", "flex-direction": "column", gap: "10px" }}>
                  <div class="row-between">
                    <span style={{ "font-weight": "600" }}>
                      Step 3: Paste initiator&apos;s confirm record &amp; verify SAS
                    </span>
                    <label class="btn btn-xs" style={{ cursor: "pointer" }}>
                      Load confirm.aegis
                      <input
                        type="file"
                        accept=".aegis,.txt,text/plain"
                        style={{ display: "none" }}
                        onChange={(e) => {
                          const file = e.currentTarget.files?.[0];
                          if (file) readAegisFile(file, setAcceptPeerConfirmInput);
                        }}
                      />
                    </label>
                  </div>
                  <textarea
                    class="textarea mono"
                    rows={2}
                    placeholder="Paste initiator AEGIS1:... confirm record"
                    value={acceptPeerConfirmInput()}
                    onInput={(e) => setAcceptPeerConfirmInput(e.currentTarget.value)}
                  />

                  <div class="row-gap">
                    <label class="field" style={{ flex: "1" }}>
                      <span class="field-label">Peer alias (optional)</span>
                      <input
                        type="text"
                        class="input input-sm"
                        placeholder="e.g. alice"
                        value={acceptAlias()}
                        onInput={(e) => setAcceptAlias(e.currentTarget.value)}
                      />
                    </label>
                    <label class="checkbox-row" style={{ "padding-top": "18px" }}>
                      <input
                        type="checkbox"
                        checked={acceptReplace()}
                        onChange={(e) => setAcceptReplace(e.currentTarget.checked)}
                      />
                      <span>Replace if existing</span>
                    </label>
                  </div>

                  <div class="row-between">
                    <span style={{ "font-size": "12px", color: "var(--muted)" }}>
                      Verify the 6-word SAS matches your peer before confirming.
                    </span>
                    <button
                      type="button"
                      class="btn btn-pine"
                      disabled={busy() || !acceptPeerConfirmInput().trim()}
                      onClick={() => void confirmResponder()}
                    >
                      Confirm pairing
                    </button>
                  </div>

                  <Show when={acceptContactId() !== null}>
                    <div class="success-box">
                      Saved as contact #{acceptContactId()}. Ready to message once RF is enabled.
                    </div>
                  </Show>
                </div>
              </Show>
            </Show>

            {/* Tab 3: Pair local boards */}
            <Show when={tab() === "local"}>
              <Show
                when={station.unlockedBoards().length >= 2}
                fallback={
                  <div class="warning-box">
                    Attach and unlock at least two boards to pair them directly over USB.
                  </div>
                }
              >
                <div class="well-box" style={{ display: "flex", "flex-direction": "column", gap: "10px" }}>
                  <div class="row-gap">
                    <label class="field" style={{ flex: "1" }}>
                      <span class="field-label">Board A</span>
                      <select
                        class="select"
                        value={boardA()}
                        onChange={(e) => setBoardA(e.currentTarget.value)}
                      >
                        <For each={station.unlockedBoards()}>
                          {(b) => (
                            <option value={b.board_id} selected={boardA() === b.board_id}>
                              {b.label || b.board_id} ({b.port.split("/").pop()})
                            </option>
                          )}
                        </For>
                      </select>
                    </label>

                    <label class="field" style={{ flex: "1" }}>
                      <span class="field-label">Board B</span>
                      <select
                        class="select"
                        value={boardB()}
                        onChange={(e) => setBoardB(e.currentTarget.value)}
                      >
                        <For each={station.unlockedBoards()}>
                          {(b) => (
                            <option value={b.board_id} selected={boardB() === b.board_id}>
                              {b.label || b.board_id} ({b.port.split("/").pop()})
                            </option>
                          )}
                        </For>
                      </select>
                    </label>
                  </div>

                  <div class="row-gap">
                    <label class="field" style={{ flex: "1" }}>
                      <span class="field-label">Alias for B on A (optional)</span>
                      <input
                        type="text"
                        class="input input-sm"
                        placeholder="e.g. bob"
                        value={aliasA()}
                        onInput={(e) => setAliasA(e.currentTarget.value)}
                      />
                    </label>
                    <label class="field" style={{ flex: "1" }}>
                      <span class="field-label">Alias for A on B (optional)</span>
                      <input
                        type="text"
                        class="input input-sm"
                        placeholder="e.g. alice"
                        value={aliasB()}
                        onInput={(e) => setAliasB(e.currentTarget.value)}
                      />
                    </label>
                  </div>

                  <div class="row-between">
                    <label class="checkbox-row">
                      <input
                        type="checkbox"
                        checked={localReplace()}
                        onChange={(e) => setLocalReplace(e.currentTarget.checked)}
                      />
                      <span>Replace existing contact if already paired</span>
                    </label>
                    <button
                      type="button"
                      class="btn btn-mint"
                      disabled={busy() || boardA() === boardB()}
                      onClick={() => void runPairLocal()}
                    >
                      {busy() ? "Pairing..." : "Pair local boards"}
                    </button>
                  </div>
                </div>

                <Show when={localResult()}>
                  {(res) => (
                    <div style={{ display: "flex", "flex-direction": "column", gap: "10px" }}>
                      <SasSlab
                        words={res().sas_words}
                        fingerprint={res().fingerprint}
                        subtitle="Local USB pairing complete. Both vaults now hold matching Double Ratchet roots."
                      />
                      <div class="success-box mono">
                        {boardA()} contact #{res().contact_id_a} paired with {boardB()} contact #
                        {res().contact_id_b}
                      </div>
                    </div>
                  )}
                </Show>
              </Show>
            </Show>
          </div>
        </div>
      </div>
    </Show>
  );
}
