import { For, Show, createMemo, createSignal } from "solid-js";
import { api } from "../api.ts";
import { isBoardUnlocked, isDio0Ok, msgKey, useStation } from "../store.ts";
import type { Contact } from "../types.ts";
import {
  IconChat,
  IconEdit,
  IconFlash,
  IconLock,
  IconPair,
  IconRefresh,
  IconTrash,
  IconUnlock,
} from "./Icons.tsx";
import { LockGate } from "./LockGate.tsx";

export function NodesView() {
  const station = useStation();
  const [filter, setFilter] = createSignal("");
  const [editingCid, setEditingCid] = createSignal<number | null>(null);
  const [aliasDraft, setAliasDraft] = createSignal("");
  const [confirmDeleteCid, setConfirmDeleteCid] = createSignal<number | null>(null);
  const [busyCid, setBusyCid] = createSignal<number | null>(null);
  const [editingBid, setEditingBid] = createSignal<string | null>(null);
  const [boardNameDraft, setBoardNameDraft] = createSignal("");
  const [busyBid, setBusyBid] = createSignal<string | null>(null);

  const unlocked = () => isBoardUnlocked(station.activeStatus());

  const startBoardRename = (bid: string, currentName: string) => {
    setEditingBid(bid);
    setBoardNameDraft(currentName);
  };

  const commitBoardRename = async (bid: string, nextName?: string) => {
    setBusyBid(bid);
    try {
      const value = nextName !== undefined ? nextName : boardNameDraft().trim();
      await station.renameBoard(bid, value);
      setEditingBid(null);
    } catch (err) {
      station.pushToast("error", "Board rename failed", err instanceof Error ? err.message : String(err));
    } finally {
      setBusyBid(null);
    }
  };

  const filteredContacts = createMemo(() => {
    const q = filter().trim().toLowerCase();
    const list = station.activeContacts();
    if (!q) return list;
    return list.filter(
      (c) =>
        (c.alias || "").toLowerCase().includes(q) ||
        c.pubkey_fp.toLowerCase().includes(q) ||
        String(c.contact_id).includes(q)
    );
  });

  const startRename = (c: Contact) => {
    setEditingCid(c.contact_id);
    setAliasDraft(c.alias ?? "");
    setConfirmDeleteCid(null);
  };

  const commitRename = async (cid: number) => {
    const bid = station.activeBoardId();
    if (!bid) return;
    setBusyCid(cid);
    try {
      const clean = aliasDraft().trim();
      await api.renameContact(bid, cid, clean);
      station.setData((s) => {
        const list = s.contacts[bid];
        const target = list?.find((item) => item.contact_id === cid);
        if (target) target.alias = clean;
      });
      setEditingCid(null);
      station.pushToast("success", "Alias updated");
    } catch (err) {
      station.pushToast("error", "Rename failed", err instanceof Error ? err.message : String(err));
    } finally {
      setBusyCid(null);
    }
  };

  const toggleBlock = async (c: Contact) => {
    const bid = station.activeBoardId();
    if (!bid) return;
    setBusyCid(c.contact_id);
    try {
      if (c.blocked) {
        await api.unblockContact(bid, c.contact_id);
      } else {
        await api.blockContact(bid, c.contact_id);
      }
      await station.loadBoardDetails(bid, false);
      station.pushToast("info", c.blocked ? "Contact unblocked" : "Contact blocked");
    } catch (err) {
      station.pushToast("error", "Action failed", err instanceof Error ? err.message : String(err));
    } finally {
      setBusyCid(null);
    }
  };

  const deleteContact = async (cid: number) => {
    const bid = station.activeBoardId();
    if (!bid) return;
    setBusyCid(cid);
    try {
      await api.deleteContact(bid, cid);
      setConfirmDeleteCid(null);
      await station.loadBoardDetails(bid, false);
      station.pushToast("info", `Deleted contact #${cid}`);
    } catch (err) {
      station.pushToast("error", "Delete failed", err instanceof Error ? err.message : String(err));
    } finally {
      setBusyCid(null);
    }
  };

  return (
    <div class="mui-page">
      {/* Section 1: USB Attached Nodes */}
      <section class="mui-card">
        <div class="mui-card-head">
          <div>
            <h2 class="mui-section-title">Attached Pico 2 W Nodes ({station.data.boards.length})</h2>
            <p class="card-subtitle">
              Select the active USB node or flash new RP2350 firmware.
            </p>
          </div>
          <div class="row-gap">
            <button
              type="button"
              class="btn btn-sm"
              disabled={station.busyRescan()}
              onClick={() => void station.rescanBoards()}
            >
              <IconRefresh size={14} />
              <span>{station.busyRescan() ? "Scanning..." : "Rescan USB"}</span>
            </button>
            <button
              type="button"
              class="btn btn-sm btn-mint"
              onClick={() => {
                void station.refreshFlashStatus();
                station.setActiveView("flash");
              }}
            >
              <IconFlash size={14} />
              <span>Flash Pico</span>
            </button>
          </div>
        </div>

        <Show when={station.data.portErrors.length > 0}>
          <div class="warning-box">
            <For each={station.data.portErrors}>
              {(item) => <div class="mono" style={{ "font-size": "12px" }}>{item.error}</div>}
            </For>
          </div>
        </Show>

        <Show
          when={station.data.boards.length > 0}
          fallback={
            <div class="well-box" style={{ "font-size": "13px", color: "var(--muted)" }}>
              No AEGIS-LoRa boards attached over USB. Plug in a flashed Pico 2 W or switch to the Flash tab.
            </div>
          }
        >
          <div class="mui-node-cards">
            <For each={station.data.boards}>
              {(b) => {
                const st = () => station.data.statuses[b.board_id];
                const isSelected = () => station.activeBoardId() === b.board_id;
                const isOpen = () => isBoardUnlocked(st());
                const dioOk = () => isDio0Ok(st());
                const name = () => st()?.label || b.label || b.board_id;

                return (
                  <div
                    class={["mui-node-card", { active: isSelected() }]}
                    onClick={() => void station.selectBoard(b.board_id)}
                  >
                    <div class="mui-node-top">
                      <div class="mui-avatar">{name().slice(0, 2).toUpperCase()}</div>
                      <div style={{ "min-width": "0", flex: "1" }}>
                        <div class="mui-node-name">{name()}</div>
                        <div class="mono mui-node-sub">{b.port}</div>
                      </div>
                      <button
                        type="button"
                        class="btn btn-xs"
                        title="Rename board"
                        onClick={(e) => {
                          e.stopPropagation();
                          startBoardRename(b.board_id, name());
                        }}
                      >
                        <IconEdit size={12} />
                      </button>
                      <Show when={isSelected()}>
                        <span class="pill pill-mint">Active</span>
                      </Show>
                    </div>
                    <Show when={editingBid() === b.board_id}>
                      <form
                        class="row-gap"
                        style={{ "margin-top": "8px" }}
                        onClick={(e) => e.stopPropagation()}
                        onSubmit={(e) => {
                          e.preventDefault();
                          void commitBoardRename(b.board_id);
                        }}
                      >
                        <input
                          type="text"
                          class="input input-sm"
                          style={{ "max-width": "200px" }}
                          maxlength={32}
                          placeholder="Custom board name"
                          value={boardNameDraft()}
                          onInput={(e) => setBoardNameDraft(e.currentTarget.value)}
                        />
                        <button
                          type="submit"
                          class="btn btn-xs btn-mint"
                          disabled={busyBid() === b.board_id}
                        >
                          Save
                        </button>
                        <Show when={b.firmware_label && b.label !== b.firmware_label}>
                          <button
                            type="button"
                            class="btn btn-xs"
                            disabled={busyBid() === b.board_id}
                            onClick={() => void commitBoardRename(b.board_id, "")}
                          >
                            Reset
                          </button>
                        </Show>
                        <button
                          type="button"
                          class="btn btn-xs"
                          onClick={() => setEditingBid(null)}
                        >
                          Cancel
                        </button>
                      </form>
                    </Show>
                    <div class="indicator-row">
                      <span class={["pill", isOpen() ? "pill-mint" : "pill-amber"]}>
                        {isOpen() ? <IconUnlock size={11} /> : <IconLock size={11} />}
                        <span>{isOpen() ? "Unlocked" : st()?.provisioned === false ? "New" : "Locked"}</span>
                      </span>
                      <Show when={st()}>
                        <span class={["pill", st()?.rf_enabled ? "pill-mint" : ""]}>
                          {st()?.rf_enabled ? "RF ON" : "EMCON"}
                        </span>
                        <span class="pill">
                          {st()?.rf_mode === "fhss" ? "FHSS" : "Fixed"} +{st()?.tx_power_dbm ?? 2}dBm
                        </span>
                        <span class={["pill", dioOk() ? "pill-mint" : "pill-crimson"]}>
                          {dioOk() ? "DIO0" : "NO DIO0"}
                        </span>
                      </Show>
                    </div>
                  </div>
                );
              }}
            </For>
          </div>
        </Show>
      </section>

      {/* Section 2: Paired Contacts on Active Node */}
      <Show when={station.activeBoard()}>
        <Show when={unlocked()} fallback={<LockGate />}>
          <section class="mui-card">
            <div class="mui-card-head">
              <div>
                <h2 class="mui-section-title">
                  Paired Mesh Contacts ({station.activeContacts().length})
                </h2>
                <p class="card-subtitle">
                  Post-quantum ML-KEM-768 + Double Ratchet peers stored on{" "}
                  <span class="mono">{station.activeStatus()?.label || station.activeBoardId()}</span>.
                </p>
              </div>
              <div class="row-gap">
                <input
                  type="search"
                  class="input input-sm"
                  style={{ width: "180px" }}
                  placeholder="Filter peers..."
                  value={filter()}
                  onInput={(e) => setFilter(e.currentTarget.value)}
                />
                <button
                  type="button"
                  class="btn btn-sm btn-mint"
                  onClick={() => station.setPairingOpen(true)}
                >
                  <IconPair size={14} />
                  <span>Pair Contact</span>
                </button>
              </div>
            </div>

            <Show
              when={filteredContacts().length > 0}
              fallback={
                <div class="well-box" style={{ "font-size": "13px", color: "var(--muted)" }}>
                  {station.activeContacts().length === 0
                    ? "No paired contacts yet. Click Pair Contact to start an in-person 6-word SAS exchange."
                    : "No contacts match the current filter."}
                </div>
              }
            >
              <div class="mui-peer-list">
                <For each={filteredContacts()}>
                  {(c) => {
                    const bid = () => station.activeBoardId()!;
                    const display = () => c.alias || `Peer #${c.contact_id}`;
                    const unreadCount = () =>
                      station.data.unread[msgKey(bid(), c.contact_id)] ?? 0;

                    return (
                      <div class={["mui-peer-row", { blocked: c.blocked }]}>
                        <div class="mui-avatar mui-avatar-peer">
                          {display().slice(0, 2).toUpperCase()}
                        </div>

                        <div style={{ flex: "1", "min-width": "0" }}>
                          <div class="row-gap">
                            <strong style={{ "font-size": "14px" }}>{display()}</strong>
                            <span class="mono" style={{ "font-size": "12px", color: "var(--muted)" }}>
                              #{c.contact_id} · {c.pubkey_fp}
                            </span>
                            <Show when={c.blocked}>
                              <span class="pill pill-crimson">Blocked</span>
                            </Show>
                            <Show when={unreadCount() > 0}>
                              <span class="unread-badge">{unreadCount()}</span>
                            </Show>
                          </div>
                          <div class="mono" style={{ "font-size": "11px", color: "var(--muted)" }}>
                            Double Ratchet ns:{c.ns} nr:{c.nr}
                          </div>

                          <Show when={editingCid() === c.contact_id}>
                            <form
                              class="row-gap"
                              style={{ "margin-top": "8px" }}
                              onSubmit={(e) => {
                                e.preventDefault();
                                void commitRename(c.contact_id);
                              }}
                            >
                              <input
                                type="text"
                                class="input input-sm"
                                style={{ "max-width": "220px" }}
                                placeholder="Contact nickname"
                                value={aliasDraft()}
                                onInput={(e) => setAliasDraft(e.currentTarget.value)}
                              />
                              <button
                                type="submit"
                                class="btn btn-xs btn-mint"
                                disabled={busyCid() === c.contact_id}
                              >
                                Save
                              </button>
                              <button
                                type="button"
                                class="btn btn-xs"
                                onClick={() => setEditingCid(null)}
                              >
                                Cancel
                              </button>
                            </form>
                          </Show>
                        </div>

                        <div class="row-gap">
                          <button
                            type="button"
                            class="btn btn-sm btn-mint"
                            onClick={() => void station.selectContact(bid(), c.contact_id, true)}
                          >
                            <IconChat size={14} />
                            <span>Message</span>
                          </button>
                          <button
                            type="button"
                            class="btn btn-sm"
                            onClick={() => startRename(c)}
                          >
                            Rename
                          </button>
                          <button
                            type="button"
                            class="btn btn-sm"
                            disabled={busyCid() === c.contact_id}
                            onClick={() => void toggleBlock(c)}
                          >
                            {c.blocked ? "Unblock" : "Block"}
                          </button>
                          <Show
                            when={confirmDeleteCid() === c.contact_id}
                            fallback={
                              <button
                                type="button"
                                class="btn btn-sm btn-danger"
                                onClick={() => setConfirmDeleteCid(c.contact_id)}
                                title="Delete contact"
                              >
                                <IconTrash size={14} />
                              </button>
                            }
                          >
                            <button
                              type="button"
                              class="btn btn-sm btn-danger"
                              disabled={busyCid() === c.contact_id}
                              onClick={() => void deleteContact(c.contact_id)}
                            >
                              Confirm
                            </button>
                            <button
                              type="button"
                              class="btn btn-sm"
                              onClick={() => setConfirmDeleteCid(null)}
                            >
                              Cancel
                            </button>
                          </Show>
                        </div>
                      </div>
                    );
                  }}
                </For>
              </div>
            </Show>
          </section>
        </Show>
      </Show>
    </div>
  );
}
