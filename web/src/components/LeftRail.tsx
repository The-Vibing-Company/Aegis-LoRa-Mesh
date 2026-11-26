import { For, Show, createSignal } from "solid-js";
import { api } from "../api.ts";
import { isBoardUnlocked, isDio0Ok, msgKey, useStation } from "../store.ts";
import type { Contact } from "../types.ts";

export function LeftRail() {
  const station = useStation();
  const [editingCid, setEditingCid] = createSignal<number | null>(null);
  const [aliasDraft, setAliasDraft] = createSignal("");
  const [confirmDeleteCid, setConfirmDeleteCid] = createSignal<number | null>(null);
  const [busyCid, setBusyCid] = createSignal<number | null>(null);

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

  const boardUnlocked = () => isBoardUnlocked(station.activeStatus());

  return (
    <aside class={["left-rail", { "mobile-open": station.mobileRailOpen() }]}>
      {/* Boards section */}
      <section class="rail-section">
        <div class="rail-header">
          <h2 class="rail-title">Boards</h2>
          <div class="rail-actions">
            <button
              type="button"
              class="btn btn-xs"
              disabled={station.busyRescan()}
              onClick={() => void station.rescanBoards()}
            >
              {station.busyRescan() ? "Scanning..." : "Rescan"}
            </button>
            <button
              type="button"
              class="btn btn-xs"
              onClick={() => {
                void station.refreshFlashStatus();
                station.setFlashOpen(true);
              }}
            >
              Flash Pico
            </button>
          </div>
        </div>

        <Show when={station.data.bootselDevices.length > 0}>
          <div class="bootsel-banner">
            <div>
              <strong>{station.data.bootselDevices.length} RP2350 BOOTSEL</strong>
              <div style={{ "font-size": "11px", color: "var(--muted)" }}>
                Ready to flash UF2
              </div>
            </div>
            <button
              type="button"
              class="btn btn-xs btn-amber"
              onClick={() => station.setFlashOpen(true)}
            >
              Flash now
            </button>
          </div>
        </Show>

        <Show when={station.data.portErrors.length > 0}>
          <div class="warning-box" style={{ "margin-bottom": "8px" }}>
            <For each={station.data.portErrors}>
              {(item) => <div style={{ "font-size": "11px" }}>{item.error}</div>}
            </For>
          </div>
        </Show>

        <div class="rail-scroll" style={{ "max-height": "240px" }}>
          <Show
            when={station.data.boards.length > 0}
            fallback={
              <div style={{ "font-size": "12px", color: "var(--muted)", padding: "6px 2px" }}>
                No boards attached. Plug in a Pico 2 W and click Rescan.
              </div>
            }
          >
            <For each={station.data.boards}>
              {(b) => {
                const st = () => station.data.statuses[b.board_id];
                const unlocked = () => isBoardUnlocked(st());
                const dioOk = () => isDio0Ok(st());
                const isSelected = () => station.activeBoardId() === b.board_id;
                const portShort = () => b.port.split("/").pop() || b.board_id;

                return (
                  <button
                    type="button"
                    class={["board-card", { active: isSelected() }]}
                    onClick={() => void station.selectBoard(b.board_id)}
                  >
                    <div class="board-card-top">
                      <span class="board-name">
                        {st()?.label || b.label || b.board_id}
                      </span>
                      <span class="board-port mono">{portShort()}</span>
                    </div>
                    <div class="indicator-row">
                      <span class={["pill", unlocked() ? "pill-pine" : "pill-crimson"]}>
                        <span
                          class={["led", unlocked() ? "led-pine" : "led-crimson"]}
                          aria-hidden="true"
                        />
                        {unlocked() ? "Unlocked" : st()?.provisioned === false ? "New" : "Locked"}
                      </span>

                      <Show when={st()}>
                        <span class={["pill", st()?.rf_enabled ? "pill-cobalt" : ""]}>
                          {st()?.rf_enabled ? "RF ON" : "RF OFF"}
                        </span>

                        <span
                          class={[
                            "pill",
                            st()?.rf_mode === "fhss" ? "pill-amber" : "",
                          ]}
                        >
                          {st()?.rf_mode === "fhss" ? "FHSS" : "Fixed"}
                        </span>

                        <span
                          class={["pill", dioOk() ? "pill-pine" : "pill-crimson"]}
                          title={dioOk() ? "SX1276 DIO0 interrupt verified" : "DIO0 check failed"}
                        >
                          {dioOk() ? "DIO0" : "NO DIO0"}
                        </span>
                      </Show>
                    </div>
                  </button>
                );
              }}
            </For>
          </Show>
        </div>
      </section>

      {/* Contacts section */}
      <section class="rail-section rail-section-contacts">
        <div class="rail-header">
          <h2 class="rail-title">Contacts</h2>
          <Show when={boardUnlocked()}>
            <button
              type="button"
              class="btn btn-xs btn-primary"
              onClick={() => station.setPairingOpen(true)}
            >
              + Pair contact
            </button>
          </Show>
        </div>

        <div class="rail-scroll" style={{ flex: "1" }}>
          <Show
            when={station.activeBoard()}
            fallback={
              <div style={{ "font-size": "12px", color: "var(--muted)", padding: "6px 2px" }}>
                Select a board to view paired contacts.
              </div>
            }
          >
            <Show
              when={boardUnlocked()}
              fallback={
                <div style={{ "font-size": "12px", color: "var(--muted)", padding: "6px 2px" }}>
                  Unlock the selected board to inspect contacts and conversations.
                </div>
              }
            >
              <Show
                when={station.activeContacts().length > 0}
                fallback={
                  <div class="well-box" style={{ "font-size": "12px", color: "var(--muted)" }}>
                    No contacts paired yet. Click <strong>+ Pair contact</strong> to start an
                    in-person ML-KEM + X25519 exchange.
                  </div>
                }
              >
                <For each={station.activeContacts()}>
                  {(c) => {
                    const bid = () => station.activeBoardId()!;
                    const unreadCount = () =>
                      station.data.unread[msgKey(bid(), c.contact_id)] ?? 0;
                    const isSelected = () => station.activeContactId() === c.contact_id;

                    return (
                      <div
                        class={[
                          "contact-item",
                          { active: isSelected(), blocked: c.blocked },
                        ]}
                      >
                        <button
                          type="button"
                          class="contact-select-row"
                          onClick={() => void station.selectContact(bid(), c.contact_id)}
                        >
                          <span class="contact-name">
                            {c.alias || `Peer #${c.contact_id}`}
                          </span>
                          <div class="row-gap">
                            <Show when={c.blocked}>
                              <span class="pill pill-crimson">Blocked</span>
                            </Show>
                            <Show when={unreadCount() > 0}>
                              <span class="unread-badge">{unreadCount()}</span>
                            </Show>
                          </div>
                        </button>

                        <div class="contact-meta mono">
                          <span>#{c.contact_id} {c.pubkey_fp.slice(0, 12)}</span>
                          <span>ns:{c.ns} nr:{c.nr}</span>
                        </div>

                        <Show
                          when={editingCid() === c.contact_id}
                          fallback={
                            <div class="contact-toolbar">
                              <button
                                type="button"
                                class="btn btn-xs"
                                onClick={() => startRename(c)}
                              >
                                Rename
                              </button>
                              <button
                                type="button"
                                class="btn btn-xs"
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
                                    class="btn btn-xs btn-danger"
                                    onClick={() => setConfirmDeleteCid(c.contact_id)}
                                  >
                                    Delete
                                  </button>
                                }
                              >
                                <button
                                  type="button"
                                  class="btn btn-xs btn-danger"
                                  disabled={busyCid() === c.contact_id}
                                  onClick={() => void deleteContact(c.contact_id)}
                                >
                                  Confirm delete
                                </button>
                                <button
                                  type="button"
                                  class="btn btn-xs"
                                  onClick={() => setConfirmDeleteCid(null)}
                                >
                                  Cancel
                                </button>
                              </Show>
                            </div>
                          }
                        >
                          <form
                            class="row-gap"
                            onSubmit={(e) => {
                              e.preventDefault();
                              void commitRename(c.contact_id);
                            }}
                          >
                            <input
                              type="text"
                              class="input input-sm"
                              style={{ flex: "1" }}
                              placeholder="Contact alias"
                              value={aliasDraft()}
                              onInput={(e) => setAliasDraft(e.currentTarget.value)}
                            />
                            <button
                              type="submit"
                              class="btn btn-xs btn-primary"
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
                    );
                  }}
                </For>
              </Show>
            </Show>
          </Show>
        </div>
      </section>
    </aside>
  );
}
