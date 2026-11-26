import { For, Show, createEffect, createSignal } from "solid-js";
import { api } from "../api.ts";
import { isBoardUnlocked, isDio0Ok, msgKey, useStation } from "../store.ts";
import {
  IconCheck,
  IconLock,
  IconPair,
  IconRadio,
  IconSend,
  IconTrash,
} from "./Icons.tsx";
import { LockGate } from "./LockGate.tsx";
import { OnboardingStage } from "./OnboardingStage.tsx";

function formatTime(tsMs: number): string {
  if (!tsMs) return "";
  return new Date(tsMs).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

function statusLabel(status: string): string {
  switch (status.toLowerCase()) {
    case "sending":
      return "Sending";
    case "acknowledged":
    case "delivered":
      return "Delivered";
    case "unconfirmed":
      return "Forwarded / Unconfirmed";
    case "failed":
      return "Failed";
    case "received":
      return "Verified";
    default:
      return status;
  }
}

function bubbleToneClass(status: string): string {
  const s = status.toLowerCase();
  if (s === "delivered" || s === "acknowledged") return "mui-bubble-ack";
  if (s === "failed") return "mui-bubble-fail";
  return "mui-bubble-pending";
}

export function ChatPane() {
  const station = useStation();
  const [draft, setDraft] = createSignal("");
  const [sending, setSending] = createSignal(false);
  const [enablingRf, setEnablingRf] = createSignal(false);
  let transcriptRef: HTMLDivElement | undefined;

  createEffect(
    () => [station.activeBoardId(), station.activeContactId(), station.activeMessages().length] as const,
    () => {
      if (transcriptRef) {
        transcriptRef.scrollTop = transcriptRef.scrollHeight;
      }
    }
  );

  const handleSend = async () => {
    const bid = station.activeBoardId();
    const cid = station.activeContactId();
    const text = draft().trim();
    if (!bid || cid === null || !text || sending()) return;
    setSending(true);
    setDraft("");
    try {
      await station.sendMessage(bid, cid, text);
    } catch {
      setDraft((prev) => prev || text);
    } finally {
      setSending(false);
    }
  };

  const quickEnableRf = async () => {
    const bid = station.activeBoardId();
    if (!bid) return;
    setEnablingRf(true);
    try {
      await api.rfEnable(bid, true);
      await station.loadBoardDetails(bid, false);
      station.pushToast("success", "RF transceiver enabled");
    } catch (err) {
      station.pushToast("error", "RF enable failed", err instanceof Error ? err.message : String(err));
    } finally {
      setEnablingRf(false);
    }
  };

  const lockActive = async () => {
    const bid = station.activeBoardId();
    if (!bid) return;
    try {
      await api.lock(bid);
      station.setData((s) => {
        if (s.statuses[bid]) {
          s.statuses[bid].unlocked = false;
          s.statuses[bid].locked = true;
        }
        s.contacts[bid] = [];
        for (const k of Object.keys(s.messages)) {
          if (k.startsWith(`${bid}:`)) delete s.messages[k];
        }
        for (const k of Object.keys(s.unread)) {
          if (k.startsWith(`${bid}:`)) delete s.unread[k];
        }
      });
      await station.loadBoardDetails(bid, false);
      station.pushToast("info", "Vault locked");
    } catch (err) {
      station.pushToast("error", "Lock failed", err instanceof Error ? err.message : String(err));
    }
  };

  const status = () => station.activeStatus();
  const contact = () => station.activeContact();
  const dioOk = () => isDio0Ok(status());
  const unlocked = () => isBoardUnlocked(status());

  return (
    <Show when={station.data.boards.length > 0} fallback={<OnboardingStage />}>
      <Show when={unlocked()} fallback={<LockGate />}>
        <div class="mui-chat-layout">
          {/* Peer Conversations Sidebar */}
          <aside class="mui-chat-sidebar" aria-label="Mesh conversations">
            <div class="mui-chat-sidehead">
              <span style={{ "font-weight": "600", "font-size": "13px" }}>
                Peers ({station.activeContacts().length})
              </span>
              <button
                type="button"
                class="btn btn-xs btn-mint"
                onClick={() => station.setPairingOpen(true)}
              >
                <IconPair size={12} />
                <span>Pair</span>
              </button>
            </div>

            <div class="mui-chat-peerlist">
              <Show
                when={station.activeContacts().length > 0}
                fallback={
                  <div style={{ padding: "12px", "font-size": "12px", color: "var(--muted)" }}>
                    No paired peers yet. Pair a contact to start messaging.
                  </div>
                }
              >
                <For each={station.activeContacts()}>
                  {(c) => {
                    const bid = () => station.activeBoardId()!;
                    const unread = () =>
                      station.data.unread[msgKey(bid(), c.contact_id)] ?? 0;
                    const active = () => station.activeContactId() === c.contact_id;
                    const label = () => c.alias || `Peer #${c.contact_id}`;
                    return (
                      <button
                        type="button"
                        class={["mui-peer-pill", { active: active(), blocked: c.blocked }]}
                        onClick={() => void station.selectContact(bid(), c.contact_id)}
                      >
                        <span class="mui-avatar mui-avatar-sm">
                          {label().slice(0, 2).toUpperCase()}
                        </span>
                        <span class="mui-peer-pill-body">
                          <span class="mui-peer-pill-name">{label()}</span>
                          <span class="mono mui-peer-pill-fp">
                            #{c.contact_id} · {c.pubkey_fp.slice(0, 8)}
                          </span>
                        </span>
                        <Show when={unread() > 0}>
                          <span class="unread-badge">{unread()}</span>
                        </Show>
                      </button>
                    );
                  }}
                </For>
              </Show>
            </div>
          </aside>

          {/* Active Conversation Pane */}
          <div class="chat-pane">
            <div class="chat-header">
              <Show
                when={contact()}
                fallback={
                  <div class="chat-peer-info">
                    <div class="chat-peer-name">
                      <span>{status()?.label || station.activeBoardId()}</span>
                      <span class={["pill", status()?.rf_enabled ? "pill-mint" : "pill-amber"]}>
                        {status()?.rf_enabled ? "RF ON" : "EMCON"}
                      </span>
                    </div>
                    <div class="chat-peer-sub">Select or pair a contact to begin</div>
                  </div>
                }
              >
                {(peer) => (
                  <div class="chat-peer-info">
                    <div class="chat-peer-name">
                      <span>{peer().alias || `Peer #${peer().contact_id}`}</span>
                      <span class={["pill", status()?.rf_enabled ? "pill-mint" : "pill-amber"]}>
                        {status()?.rf_enabled ? "RF ON" : "EMCON"}
                      </span>
                      <Show when={!dioOk()}>
                        <span class="pill pill-crimson">DIO0 fault</span>
                      </Show>
                      <Show when={peer().blocked}>
                        <span class="pill pill-crimson">Blocked</span>
                      </Show>
                    </div>
                    <div class="chat-peer-sub mono">
                      <span>fp:{peer().pubkey_fp}</span>
                      <span>ns:{peer().ns} nr:{peer().nr}</span>
                      <span>
                        +{status()?.tx_power_dbm ?? 2} dBm {status()?.rf_mode === "fhss" ? "FHSS" : "Fixed"}{" "}
                        {status()?.preset || "fast"}
                      </span>
                    </div>
                  </div>
                )}
              </Show>

              <div class="chat-header-actions">
                <Show when={contact()}>
                  <button
                    type="button"
                    class="btn btn-sm"
                    onClick={() => {
                      const bid = station.activeBoardId();
                      const cid = station.activeContactId();
                      if (bid && cid !== null) {
                        void station.clearTranscript(bid, cid);
                      }
                    }}
                  >
                    <IconTrash size={14} />
                    <span class="hide-sm">Clear</span>
                  </button>
                </Show>
                <button
                  type="button"
                  class="btn btn-sm"
                  onClick={() => void lockActive()}
                >
                  <IconLock size={14} />
                  <span class="hide-sm">Lock</span>
                </button>
              </div>
            </div>

            {/* Transcript */}
            <div class="chat-transcript" ref={(el) => (transcriptRef = el)}>
              <Show
                when={contact()}
                fallback={
                  <div class="chat-empty">
                    <div style={{ "font-weight": "600", "font-size": "15px" }}>
                      Ready to pair a peer
                    </div>
                    <div class="card-subtitle">
                      Exchange an <span class="mono">AEGIS1:</span> offer or pair two connected USB
                      boards and verify the spoken 6-word SAS.
                    </div>
                    <button
                      type="button"
                      class="btn btn-mint"
                      onClick={() => station.setPairingOpen(true)}
                    >
                      <IconPair size={15} />
                      <span>Pair Contact</span>
                    </button>
                  </div>
                }
              >
                <Show
                  when={station.activeMessages().length > 0}
                  fallback={
                    <div class="chat-empty">
                      <div style={{ "font-weight": "600", "font-size": "15px" }}>
                        Encrypted LoRa room with {contact()?.alias || `Peer #${contact()?.contact_id}`}
                      </div>
                      <div class="card-subtitle">
                        ChaCha20-Poly1305 Double Ratchet on 248-byte constant frames. Messages exist
                        in daemon RAM only and vanish when the board locks.
                      </div>
                    </div>
                  }
                >
                  <For each={station.activeMessages()}>
                    {(msg) => (
                      <div class={["msg-row", msg.direction]}>
                        <div
                          class={[
                            "msg-bubble",
                            msg.direction === "out" ? bubbleToneClass(msg.status) : "",
                          ]}
                        >
                          {msg.text}
                        </div>
                        <div class="msg-meta mono">
                          <span>{formatTime(msg.ts_ms)}</span>
                          <Show when={msg.n !== undefined}>
                            <span>n:{msg.n}</span>
                          </Show>
                          <Show when={msg.direction === "out"}>
                            <span
                              class={[
                                "mui-msg-status",
                                msg.status.toLowerCase() === "delivered" ||
                                msg.status.toLowerCase() === "acknowledged"
                                  ? "txt-mint"
                                  : msg.status.toLowerCase() === "failed"
                                    ? "txt-crimson"
                                    : "txt-amber",
                              ]}
                            >
                              <Show
                                when={
                                  msg.status.toLowerCase() === "delivered" ||
                                  msg.status.toLowerCase() === "acknowledged"
                                }
                              >
                                <IconCheck size={11} />
                              </Show>
                              <span>{statusLabel(msg.status)}</span>
                            </span>
                          </Show>
                        </div>
                      </div>
                    )}
                  </For>
                </Show>
              </Show>
            </div>

            {/* Composer */}
            <Show when={contact()}>
              {(peer) => (
                <div class="chat-composer">
                  <Show when={peer().blocked}>
                    <div class="danger-box">
                      This contact is blocked. Unblock it in Nodes before transmitting.
                    </div>
                  </Show>
                  <Show when={!status()?.rf_enabled}>
                    <div class="warning-box">
                      <div class="row-between">
                        <span>EMCON active — RF is disabled on this board.</span>
                        <button
                          type="button"
                          class="btn btn-xs btn-mint"
                          disabled={enablingRf()}
                          onClick={() => void quickEnableRf()}
                        >
                          <IconRadio size={12} />
                          <span>{enablingRf() ? "Enabling..." : "Enable RF"}</span>
                        </button>
                      </div>
                    </div>
                  </Show>
                  <div class="composer-row">
                    <textarea
                      class="composer-input"
                      rows={1}
                      placeholder={
                        peer().blocked
                          ? "Contact is blocked"
                          : "Send encrypted LoRa message (Enter to send, Shift+Enter for newline)"
                      }
                      disabled={peer().blocked || sending()}
                      value={draft()}
                      onInput={(e) => setDraft(e.currentTarget.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && !e.shiftKey) {
                          e.preventDefault();
                          void handleSend();
                        }
                      }}
                    />
                    <button
                      type="button"
                      class="btn btn-mint"
                      disabled={peer().blocked || sending() || !draft().trim()}
                      onClick={() => void handleSend()}
                    >
                      <IconSend size={15} />
                      <span>{sending() ? "Sending..." : "Send"}</span>
                    </button>
                  </div>
                  <div class="composer-hint">
                    <span>Max payload ~180 bytes per LoRa frame</span>
                    <span class="mono">{new TextEncoder().encode(draft()).length} / 180 B</span>
                  </div>
                </div>
              )}
            </Show>
          </div>
        </div>
      </Show>
    </Show>
  );
}
