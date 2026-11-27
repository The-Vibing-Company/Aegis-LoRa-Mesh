import { createContext, createEffect, createMemo, createSignal, createStore, onSettled, useContext } from "solid-js";
import {
  ApiError,
  api,
  clearToken,
  connectSseStream,
  extractTokenFromHash,
  getToken,
  setToken,
  setUnauthorizedHandler,
} from "./api.ts";
import type {
  BoardMeta,
  BoardStatus,
  BootselDevice,
  Contact,
  FirmwareImage,
  FlashProgressStep,
  HealthResponse,
  MessageDirection,
  MessageRecord,
  PortError,
  SseConnectionState,
  SseEvent,
  ThemeMode,
  ToastItem,
  UpdateCheckResponse,
  UpdateProgressStep,
  UpdateStatusInfo,
} from "./types.ts";

export function normalizeMessageStatus(raw: unknown, direction: MessageDirection): string {
  const s = typeof raw === "string" ? raw.trim().toLowerCase() : "";
  if (s === "acknowledged") return "delivered";
  if (s === "unconfirmed") return "unconfirmed";
  if (s) return s;
  return direction === "in" ? "received" : "delivered";
}

export function normalizeMessageDirection(raw: unknown): MessageDirection {
  const s = typeof raw === "string" ? raw.trim().toLowerCase() : "";
  if (s === "tx" || s === "out") return "out";
  if (s === "rx" || s === "in") return "in";
  return "sys";
}

export function normalizeMessage(raw: Record<string, unknown>, fallbackId: string): MessageRecord {
  const direction = normalizeMessageDirection(raw.direction);
  return {
    msg_id: String(raw.msg_id ?? fallbackId),
    direction,
    contact_id: Number(raw.contact_id ?? 0),
    text: String(raw.text ?? ""),
    status: normalizeMessageStatus(raw.status, direction),
    n: typeof raw.n === "number" ? raw.n : undefined,
    epoch: typeof raw.epoch === "number" ? raw.epoch : undefined,
    ts_ms: typeof raw.ts_ms === "number" ? raw.ts_ms : Date.now(),
  };
}

export function msgKey(boardId: string, contactId: number): string {
  return `${boardId}:${contactId}`;
}

export function isBoardUnlocked(st?: BoardStatus): boolean {
  if (!st) return false;
  if (typeof st.locked === "boolean") return !st.locked;
  return Boolean(st.unlocked);
}

export function isDio0Ok(st?: BoardStatus): boolean {
  if (!st) return false;
  return Boolean(st.radio_dio0_ok ?? st.dio0_ok);
}

export type ActiveView = "home" | "chat" | "nodes" | "radio" | "flash";

function loadInitialTheme(): ThemeMode {
  try {
    const saved = window.localStorage.getItem("aegis_ui_theme");
    if (saved === "dark" || saved === "light") return saved;
  } catch {
    // Ignore storage restrictions
  }
  return "dark";
}

interface StoreData {
  boards: BoardMeta[];
  portErrors: PortError[];
  statuses: Record<string, BoardStatus>;
  contacts: Record<string, Contact[]>;
  messages: Record<string, MessageRecord[]>;
  unread: Record<string, number>;
  selectedContact: Record<string, number | null>;
  images: FirmwareImage[];
  bootselDevices: BootselDevice[];
  flashSteps: FlashProgressStep[];
  updateSteps: UpdateProgressStep[];
  toasts: ToastItem[];
}

export function createStationStore() {
  const initialToken = extractTokenFromHash();
  const [theme, setThemeSignal] = createSignal<ThemeMode>(loadInitialTheme());
  const [hasToken, setHasToken] = createSignal<boolean>(Boolean(initialToken));
  const [authReason, setAuthReason] = createSignal<string>("");
  const [sseState, setSseState] = createSignal<SseConnectionState>(
    initialToken ? "reconnecting" : "auth_required"
  );
  const [health, setHealth] = createSignal<HealthResponse | null>(null);
  const [selectedBoardId, setSelectedBoardId] = createSignal<string | null>(null);
  const [activeView, setActiveView] = createSignal<ActiveView>("home");
  const [drawerOpen, setDrawerOpen] = createSignal<boolean>(true);
  const [pairingOpen, setPairingOpen] = createSignal<boolean>(false);
  const [flashOpen, setFlashOpen] = createSignal<boolean>(false);
  const [busyRescan, setBusyRescan] = createSignal<boolean>(false);
  const [busySyncAll, setBusySyncAll] = createSignal<boolean>(false);
  const [flashing, setFlashing] = createSignal<boolean>(false);
  const [mobileRailOpen, setMobileRailOpen] = createSignal<boolean>(false);
  const [updateStatus, setUpdateStatus] = createSignal<UpdateStatusInfo | null>(null);
  const [updateCheck, setUpdateCheck] = createSignal<UpdateCheckResponse | null>(null);
  const [updateBusy, setUpdateBusy] = createSignal<boolean>(false);
  const [updateError, setUpdateError] = createSignal<string>("");

  const [data, setData] = createStore<StoreData>({
    boards: [],
    portErrors: [],
    statuses: {},
    contacts: {},
    messages: {},
    unread: {},
    selectedContact: {},
    images: [],
    bootselDevices: [],
    flashSteps: [],
    updateSteps: [],
    toasts: [],
  });

  let nextToastId = 1;
  const seenSseKeys = new Set<string>();

  const pushToast = (
    tone: ToastItem["tone"],
    title: string,
    detail?: string
  ) => {
    const id = nextToastId++;
    setData((s) => {
      s.toasts.push({ id, tone, title, detail });
      if (s.toasts.length > 5) {
        s.toasts.shift();
      }
    });
    window.setTimeout(() => {
      setData((s) => {
        const idx = s.toasts.findIndex((t) => t.id === id);
        if (idx >= 0) s.toasts.splice(idx, 1);
      });
    }, 5200);
  };

  const dismissToast = (id: number) => {
    setData((s) => {
      const idx = s.toasts.findIndex((t) => t.id === id);
      if (idx >= 0) s.toasts.splice(idx, 1);
    });
  };

  const toggleTheme = () => {
    const next: ThemeMode = theme() === "light" ? "dark" : "light";
    setThemeSignal(next);
    try {
      window.localStorage.setItem("aegis_ui_theme", next);
    } catch {
      // Ignore
    }
  };

  // Sync theme attribute on <html>
  createEffect(
    () => theme(),
    (mode) => {
      document.documentElement.dataset.theme = mode;
    }
  );

  const activeBoard = createMemo<BoardMeta | null>(() => {
    const id = selectedBoardId();
    if (!id) return data.boards[0] ?? null;
    return data.boards.find((b) => b.board_id === id) ?? data.boards[0] ?? null;
  });

  const activeBoardId = createMemo<string | null>(
    () => activeBoard()?.board_id ?? null
  );

  const activeStatus = createMemo<BoardStatus | undefined>(() => {
    const id = activeBoardId();
    return id ? data.statuses[id] : undefined;
  });

  const activeContacts = createMemo<Contact[]>(() => {
    const id = activeBoardId();
    return id ? data.contacts[id] ?? [] : [];
  });

  const activeContactId = createMemo<number | null>(() => {
    const id = activeBoardId();
    if (!id) return null;
    const picked = data.selectedContact[id];
    const list = data.contacts[id] ?? [];
    if (picked !== undefined && picked !== null && list.some((c) => c.contact_id === picked)) {
      return picked;
    }
    return list[0]?.contact_id ?? null;
  });

  const activeContact = createMemo<Contact | null>(() => {
    const cid = activeContactId();
    if (cid === null) return null;
    return activeContacts().find((c) => c.contact_id === cid) ?? null;
  });

  const activeMessages = createMemo<MessageRecord[]>(() => {
    const bid = activeBoardId();
    const cid = activeContactId();
    if (!bid || cid === null) return [];
    return data.messages[msgKey(bid, cid)] ?? [];
  });

  const unlockedBoards = createMemo<BoardMeta[]>(() =>
    data.boards.filter((b) => isBoardUnlocked(data.statuses[b.board_id]))
  );

  const totalUnread = createMemo<number>(() =>
    Object.values(data.unread).reduce((sum, count) => sum + (count || 0), 0)
  );

  const loadBoardDetails = async (boardId: string, loadHistory = true) => {
    try {
      const st = await api.boardStatus(boardId);
      setData((s) => {
        s.statuses[boardId] = st;
        const meta = s.boards.find((b) => b.board_id === boardId);
        if (meta && st.label) meta.label = st.label;
      });
      if (isBoardUnlocked(st)) {
        const contacts = await api.contacts(boardId);
        setData((s) => {
          s.contacts[boardId] = contacts;
          if (
            s.selectedContact[boardId] === undefined ||
            (s.selectedContact[boardId] !== null &&
              !contacts.some((c) => c.contact_id === s.selectedContact[boardId]))
          ) {
            s.selectedContact[boardId] = contacts[0]?.contact_id ?? null;
          }
        });
        if (loadHistory) {
          const cid = data.selectedContact[boardId] ?? contacts[0]?.contact_id ?? null;
          if (cid !== null) {
            await loadMessages(boardId, cid);
          }
        }
      } else {
        setData((s) => {
          s.contacts[boardId] = [];
        });
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) return;
      // Ignore transient errors during board hot-unplug
    }
  };

  const loadMessages = async (boardId: string, contactId: number) => {
    try {
      const rawMsgs = await api.messages(boardId, contactId);
      const normalized = rawMsgs.map((m, idx) =>
        normalizeMessage(m as unknown as Record<string, unknown>, `hist-${idx}-${Date.now()}`)
      );
      setData((s) => {
        s.messages[msgKey(boardId, contactId)] = normalized;
        s.unread[msgKey(boardId, contactId)] = 0;
      });
    } catch {
      // /messages might return empty or fail if board locked
    }
  };

  const refreshFlashStatus = async () => {
    try {
      const fs = await api.flashStatus();
      setData((s) => {
        s.images = fs.images ?? [];
        s.bootselDevices = fs.bootsel_devices ?? [];
      });
    } catch {
      // Ignore if unauthenticated
    }
  };

  const refreshUpdateStatus = async () => {
    try {
      const info = await api.updateStatus();
      setUpdateStatus(info);
    } catch {
      // Ignore if unauthenticated or unsupported
    }
  };

  const refreshAll = async () => {
    try {
      const h = await api.health();
      setHealth(h);
    } catch {
      // Ignore
    }
    if (!getToken()) return;
    try {
      const { boards, port_errors } = await api.listBoards();
      setData((s) => {
        s.boards = boards;
        s.portErrors = port_errors;
      });
      const current = selectedBoardId();
      if (!current || !boards.some((b) => b.board_id === current)) {
        setSelectedBoardId(boards[0]?.board_id ?? null);
      }
      await Promise.all([
        ...boards.map((b) => loadBoardDetails(b.board_id)),
        refreshFlashStatus(),
        refreshUpdateStatus(),
      ]);
    } catch (err) {
      if (err instanceof ApiError && err.status !== 401) {
        pushToast("error", "Failed to load boards", err.detail);
      }
    }
  };

  const selectBoard = async (boardId: string) => {
    setSelectedBoardId(boardId);
    setMobileRailOpen(false);
    await loadBoardDetails(boardId);
  };

  const selectContact = async (boardId: string, contactId: number, openChat = false) => {
    setData((s) => {
      s.selectedContact[boardId] = contactId;
      s.unread[msgKey(boardId, contactId)] = 0;
    });
    setMobileRailOpen(false);
    if (openChat) {
      setActiveView("chat");
    }
    await loadMessages(boardId, contactId);
  };

  const rescanBoards = async () => {
    setBusyRescan(true);
    try {
      const { boards, port_errors } = await api.rescanBoards();
      setData((s) => {
        s.boards = boards;
        s.portErrors = port_errors;
      });
      const current = selectedBoardId();
      if (!current || !boards.some((b) => b.board_id === current)) {
        setSelectedBoardId(boards[0]?.board_id ?? null);
      }
      await Promise.all([
        ...boards.map((b) => loadBoardDetails(b.board_id)),
        refreshFlashStatus(),
      ]);
      if (port_errors.length > 0 && boards.length === 0) {
        pushToast("warn", "USB port warning", port_errors[0].error);
      } else {
        pushToast(
          "info",
          boards.length === 0
            ? "No radio boards attached"
            : `Detected ${boards.length} board${boards.length === 1 ? "" : "s"}`
        );
      }
    } catch (err) {
      pushToast("error", "Board rescan failed", err instanceof Error ? err.message : String(err));
    } finally {
      setBusyRescan(false);
    }
  };

  const syncAllClocks = async () => {
    setBusySyncAll(true);
    try {
      const res = await api.timeSyncAll(Date.now());
      const okCount = res.synced?.length ?? 0;
      const errCount = Array.isArray(res.errors)
        ? res.errors.length
        : res.errors && typeof res.errors === "object"
          ? Object.keys(res.errors).length
          : 0;
      const errDetail =
        errCount > 0
          ? Array.isArray(res.errors)
            ? res.errors
                .map((e) => (typeof e === "string" ? e : `${e.board_id}: ${e.error}`))
                .join("; ")
            : Object.entries(res.errors)
                .map(([bid, msg]) => `${bid}: ${msg}`)
                .join("; ")
          : undefined;
      if (errCount > 0) {
        pushToast(
          "warn",
          `Synced ${okCount} clock${okCount === 1 ? "" : "s"}, ${errCount} skipped`,
          errDetail
        );
      } else {
        pushToast("success", `Synced ${okCount} board clock${okCount === 1 ? "" : "s"} to UTC`);
      }
      await Promise.all(data.boards.map((b) => loadBoardDetails(b.board_id, false)));
    } catch (err) {
      pushToast("error", "Clock sync failed", err instanceof Error ? err.message : String(err));
    } finally {
      setBusySyncAll(false);
    }
  };

  const sendMessage = async (boardId: string, contactId: number, text: string) => {
    const trimmed = text.trim();
    if (!trimmed) return;
    const key = msgKey(boardId, contactId);
    const tempId = `local-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`;
    const optimistic: MessageRecord = {
      msg_id: tempId,
      direction: "out",
      contact_id: contactId,
      text: trimmed,
      status: "sending",
      ts_ms: Date.now(),
    };
    setData((s) => {
      if (!s.messages[key]) s.messages[key] = [];
      s.messages[key].push(optimistic);
    });

    try {
      const res = await api.sendMessage(boardId, contactId, trimmed, 40);
      const finalStatus =
        res.status === "ACKNOWLEDGED"
          ? "delivered"
          : res.status === "UNCONFIRMED"
            ? "unconfirmed"
            : (res.status?.toLowerCase() ?? "delivered");
      setData((s) => {
        const list = s.messages[key];
        const target = list?.find((m) => m.msg_id === tempId);
        if (target) target.status = finalStatus;
      });
      await Promise.all([
        loadBoardDetails(boardId, false),
        loadMessages(boardId, contactId),
      ]);
    } catch (err) {
      setData((s) => {
        const list = s.messages[key];
        const target = list?.find((m) => m.msg_id === tempId);
        if (target) target.status = "failed";
      });
      const detail = err instanceof ApiError ? err.detail : String(err);
      pushToast("error", "Message not sent", detail);
      throw err;
    }
  };

  const clearTranscript = async (boardId: string, contactId?: number) => {
    try {
      await api.clearMessages(boardId, contactId);
      setData((s) => {
        if (contactId !== undefined) {
          s.messages[msgKey(boardId, contactId)] = [];
        } else {
          for (const k of Object.keys(s.messages)) {
            if (k.startsWith(`${boardId}:`)) {
              delete s.messages[k];
            }
          }
        }
      });
      pushToast("info", "Transcript cleared");
    } catch (err) {
      pushToast("error", "Could not clear transcript", err instanceof Error ? err.message : String(err));
    }
  };

  const renameBoard = async (boardId: string, name: string) => {
    const res = await api.renameBoard(boardId, name);
    setData((s) => {
      const b = s.boards.find((item) => item.board_id === boardId);
      if (b) {
        b.label = res.label;
        b.firmware_label = res.firmware_label;
      }
      if (s.statuses[boardId]) {
        s.statuses[boardId].label = res.label;
        s.statuses[boardId].firmware_label = res.firmware_label;
      }
    });
    pushToast("success", "Board renamed", res.label || boardId);
    return res;
  };

  const checkForUpdates = async (repo?: string) => {
    setUpdateBusy(true);
    setUpdateError("");
    try {
      const res = await api.checkUpdate(repo);
      setUpdateCheck(res);
      pushToast(
        res.update_available ? "info" : "success",
        res.update_available
          ? `Update available: ${res.tag}`
          : `AEGIS-LoRa v${res.current_version} is up to date`
      );
      return res;
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setUpdateError(msg);
      pushToast("error", "Update check failed", msg);
      throw err;
    } finally {
      setUpdateBusy(false);
    }
  };

  const applyOtaUpdate = async (opts?: { repo?: string; force?: boolean; restart?: boolean }) => {
    setUpdateBusy(true);
    setUpdateError("");
    setData((s) => {
      s.updateSteps = [];
    });
    try {
      const res = await api.applyUpdate({
        repo: opts?.repo,
        force: opts?.force,
        restart: opts?.restart ?? true,
      });
      if (res.updated) {
        pushToast(
          "success",
          `Installed ${res.tag}`,
          res.restarting ? "Restarting local AEGIS daemon..." : "Restart AEGIS-LoRa to finish."
        );
        if (res.restarting) {
          const tok = getToken();
          const deadline = Date.now() + 15_000;
          window.setTimeout(() => {
            const pollRestart = async () => {
              while (Date.now() < deadline) {
                try {
                  const h = await api.health();
                  if (h.ok) {
                    if (tok) {
                      window.location.hash = `token=${encodeURIComponent(tok)}`;
                    }
                    window.location.reload();
                    return;
                  }
                } catch {
                  // Wait for re-exec
                }
                await new Promise((r) => window.setTimeout(r, 450));
              }
              setUpdateBusy(false);
            };
            void pollRestart();
          }, 900);
          return res;
        }
      } else {
        pushToast("info", "Already up to date", `Version v${res.old_version}`);
      }
      await refreshUpdateStatus();
      return res;
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setUpdateError(msg);
      pushToast("error", "OTA update failed", msg);
      throw err;
    } finally {
      setUpdateBusy(false);
    }
  };

  const submitToken = async (token: string) => {
    const clean = token.trim();
    if (!clean) return;
    setToken(clean);
    setAuthReason("");
    setHasToken(true);
    await refreshAll();
  };

  const logoutToken = () => {
    clearToken();
    setHasToken(false);
    setSseState("auth_required");
    setData((s) => {
      s.boards = [];
      s.statuses = {};
      s.contacts = {};
      s.messages = {};
      s.unread = {};
    });
  };

  const handleSseEvent = (ev: SseEvent) => {
    const dedupKey = `${ev.seq}:${ev.type}:${ev.board_id}`;
    if (ev.seq > 0) {
      if (seenSseKeys.has(dedupKey)) return;
      seenSseKeys.add(dedupKey);
      if (seenSseKeys.size > 512) {
        const first = seenSseKeys.values().next().value;
        if (first) seenSseKeys.delete(first);
      }
    }

    const d = ev.data ?? {};
    switch (ev.type) {
      case "received": {
        const rec = normalizeMessage(
          {
            msg_id: d.msg_id ?? `rx-${ev.seq || Date.now()}-${d.contact_id ?? 0}`,
            direction: "in",
            contact_id: d.contact_id ?? 0,
            text: d.text ?? "",
            status: "received",
            n: d.n,
            epoch: d.epoch,
            ts_ms: ev.ts_ms || Date.now(),
          },
          `rx-${ev.seq || Date.now()}`
        );
        if (!ev.board_id || !rec.contact_id) break;
        const key = msgKey(ev.board_id, rec.contact_id);
        const isCurrentView =
          activeView() === "chat" &&
          activeBoardId() === ev.board_id &&
          activeContactId() === rec.contact_id;

        setData((s) => {
          if (!s.messages[key]) s.messages[key] = [];
          const dup = s.messages[key].some(
            (m) =>
              m.msg_id === rec.msg_id ||
              (m.direction === "in" &&
                ((rec.n !== undefined && m.n === rec.n && m.epoch === rec.epoch && m.text === rec.text) ||
                  (m.text === rec.text && Math.abs(m.ts_ms - rec.ts_ms) <= 5000)))
          );
          if (!dup) {
            s.messages[key].push(rec);
            if (!isCurrentView) {
              s.unread[key] = (s.unread[key] ?? 0) + 1;
            }
          }
        });
        void loadBoardDetails(ev.board_id, false);
        break;
      }

      case "message_recorded": {
        const raw = (d.message ?? d) as Record<string, unknown>;
        if (!ev.board_id || !raw.contact_id || typeof raw.text !== "string") break;
        const rec = normalizeMessage(
          { ...raw, ts_ms: raw.ts_ms ?? ev.ts_ms ?? Date.now() },
          `rec-${ev.seq || Date.now()}`
        );
        const key = msgKey(ev.board_id, rec.contact_id);
        const isCurrentView =
          activeView() === "chat" &&
          activeBoardId() === ev.board_id &&
          activeContactId() === rec.contact_id;

        setData((s) => {
          if (!s.messages[key]) s.messages[key] = [];
          const idx = s.messages[key].findIndex((m) => m.msg_id === rec.msg_id);
          if (idx >= 0) {
            s.messages[key][idx] = rec;
          } else {
            const localIdx = s.messages[key].findIndex(
              (m) =>
                (rec.direction === "out" &&
                  m.msg_id.startsWith("local-") &&
                  m.direction === "out" &&
                  m.text === rec.text) ||
                (rec.direction === "in" &&
                  m.direction === "in" &&
                  ((rec.n !== undefined && m.n === rec.n && m.epoch === rec.epoch && m.text === rec.text) ||
                    (m.text === rec.text && Math.abs(m.ts_ms - rec.ts_ms) <= 5000)))
            );
            if (localIdx >= 0) {
              s.messages[key][localIdx] = rec;
            } else {
              s.messages[key].push(rec);
              if (rec.direction === "in" && !isCurrentView) {
                s.unread[key] = (s.unread[key] ?? 0) + 1;
              }
            }
          }
        });
        break;
      }

      case "tx_result": {
        const cid = Number(d.contact_id ?? 0);
        const rawStatus = String(d.status ?? "").toUpperCase();
        if (!ev.board_id || !cid) break;
        const key = msgKey(ev.board_id, cid);
        const mapped =
          rawStatus === "ACKNOWLEDGED"
            ? "delivered"
            : rawStatus === "UNCONFIRMED"
              ? "unconfirmed"
              : rawStatus.toLowerCase();
        setData((s) => {
          const list = s.messages[key];
          if (!list) return;
          for (let i = list.length - 1; i >= 0; i--) {
            if (list[i].direction === "out" && list[i].status === "sending") {
              list[i].status = mapped;
              break;
            }
          }
        });
        void loadBoardDetails(ev.board_id, false);
        break;
      }

      case "vault_locked": {
        if (!ev.board_id) break;
        const reason = String(d.reason ?? "manual");
        setData((s) => {
          if (s.statuses[ev.board_id]) {
            s.statuses[ev.board_id].unlocked = false;
            s.statuses[ev.board_id].locked = true;
          }
          s.contacts[ev.board_id] = [];
          for (const k of Object.keys(s.messages)) {
            if (k.startsWith(`${ev.board_id}:`)) {
              delete s.messages[k];
            }
          }
          for (const k of Object.keys(s.unread)) {
            if (k.startsWith(`${ev.board_id}:`)) {
              delete s.unread[k];
            }
          }
        });
        pushToast(
          "warn",
          `Board ${ev.board_id} locked`,
          reason === "idle" ? "Idle timeout expired" : `Reason: ${reason}`
        );
        void loadBoardDetails(ev.board_id, false);
        break;
      }

      case "boards_changed": {
        void refreshAll();
        break;
      }

      case "board_renamed": {
        const newLbl = typeof d.label === "string" ? d.label : "";
        const fwLbl = typeof d.firmware_label === "string" ? d.firmware_label : undefined;
        if (!ev.board_id) break;
        setData((s) => {
          const meta = s.boards.find((b) => b.board_id === ev.board_id);
          if (meta) {
            meta.label = newLbl;
            if (fwLbl !== undefined) meta.firmware_label = fwLbl;
          }
          if (s.statuses[ev.board_id]) {
            s.statuses[ev.board_id].label = newLbl;
            if (fwLbl !== undefined) s.statuses[ev.board_id].firmware_label = fwLbl;
          }
        });
        break;
      }

      case "update_progress": {
        const stage = String(d.stage ?? "update");
        const detail = String(d.detail ?? "");
        setData((s) => {
          s.updateSteps.push({
            stage,
            detail,
            ts_ms: ev.ts_ms || Date.now(),
          });
          if (s.updateSteps.length > 20) s.updateSteps.shift();
        });
        break;
      }

      case "bootsel_changed": {
        void refreshFlashStatus();
        break;
      }

      case "flash_progress": {
        const stepName = String(d.step ?? d.stage ?? "progress");
        const stepMsg =
          typeof d.message === "string"
            ? d.message
            : typeof d.detail === "string"
              ? d.detail
              : undefined;
        const stepDev =
          typeof d.device === "string"
            ? d.device
            : typeof d.serial === "string"
              ? d.serial
              : undefined;
        const step: FlashProgressStep = {
          step: stepName,
          message: stepMsg,
          device: stepDev,
          board_id: ev.board_id || (typeof d.board_id === "string" ? d.board_id : undefined),
          image: typeof d.image === "string" ? d.image : undefined,
          progress: typeof d.progress === "number" ? d.progress : undefined,
          error: typeof d.error === "string" ? d.error : undefined,
          ts_ms: ev.ts_ms || Date.now(),
        };
        setData((s) => {
          s.flashSteps.push(step);
          if (s.flashSteps.length > 40) s.flashSteps.shift();
        });
        if (step.step === "done" || step.step === "error") {
          setFlashing(false);
          void refreshAll();
        }
        break;
      }

      case "alias_updated": {
        const cid = Number(d.contact_id ?? 0);
        const alias = typeof d.alias === "string" ? d.alias : "";
        if (!ev.board_id || !cid) break;
        setData((s) => {
          const list = s.contacts[ev.board_id];
          const item = list?.find((c) => c.contact_id === cid);
          if (item) item.alias = alias;
        });
        break;
      }
    }
  };

  onSettled(() => {
    setUnauthorizedHandler(() => {
      clearToken();
      setAuthReason("Token rejected or expired (HTTP 401). Enter the current local API token.");
      setHasToken(false);
      setSseState("auth_required");
    });

    void refreshAll();
    const healthTimer = window.setInterval(() => {
      void api.health().then((h) => setHealth(h)).catch(() => {});
    }, 15_000);

    return () => {
      setUnauthorizedHandler(null);
      window.clearInterval(healthTimer);
    };
  });

  // Clear active conversation unread badge when viewing Messages
  createEffect(
    () => [activeView(), activeBoardId(), activeContactId()] as const,
    ([view, bid, cid]) => {
      if (view === "chat" && bid && cid !== null) {
        const key = msgKey(bid, cid);
        if ((data.unread[key] ?? 0) > 0) {
          setData((s) => {
            s.unread[key] = 0;
          });
        }
      }
    }
  );

  // Connect / reconnect SSE whenever token availability changes
  createEffect(
    () => hasToken(),
    (tokenReady) => {
      if (!tokenReady) {
        setSseState("auth_required");
        return;
      }
      const token = getToken();
      const closeStream = connectSseStream(token, handleSseEvent, setSseState);
      return () => closeStream();
    }
  );

  return {
    theme,
    toggleTheme,
    hasToken,
    authReason,
    submitToken,
    logoutToken,
    sseState,
    health,
    data,
    setData,
    selectedBoardId,
    activeBoard,
    activeBoardId,
    activeStatus,
    activeContacts,
    activeContactId,
    activeContact,
    activeMessages,
    unlockedBoards,
    totalUnread,
    activeView,
    setActiveView,
    drawerOpen,
    setDrawerOpen,
    pairingOpen,
    setPairingOpen,
    flashOpen,
    setFlashOpen,
    mobileRailOpen,
    setMobileRailOpen,
    busyRescan,
    busySyncAll,
    flashing,
    setFlashing,
    pushToast,
    dismissToast,
    refreshAll,
    refreshFlashStatus,
    loadBoardDetails,
    loadMessages,
    selectBoard,
    selectContact,
    rescanBoards,
    syncAllClocks,
    sendMessage,
    clearTranscript,
    renameBoard,
    updateStatus,
    updateCheck,
    updateBusy,
    updateError,
    refreshUpdateStatus,
    checkForUpdates,
    applyOtaUpdate,
  };
}

export type StationStore = ReturnType<typeof createStationStore>;
export const StationContext = createContext<StationStore>();

export function useStation(): StationStore {
  return useContext(StationContext);
}
