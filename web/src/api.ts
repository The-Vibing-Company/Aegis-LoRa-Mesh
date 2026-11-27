import type {
  BoardMeta,
  BoardStatus,
  BoardsResponse,
  Contact,
  FlashResult,
  FlashStatusResponse,
  HealthResponse,
  MessageRecord,
  PairConfirmResult,
  PairImportResponseResult,
  PairLocalResponse,
  PairOfferResult,
  PairRespondResult,
  PortError,
  SseConnectionState,
  SseEvent,
  TimeSyncAllResponse,
  UpdateApplyResponse,
  UpdateCheckResponse,
  UpdateStatusInfo,
} from "./types.ts";

export class ApiError extends Error {
  status: number;
  code: string;
  detail: string;

  constructor(status: number, code: string, detail: string) {
    super(detail || code);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.detail = detail;
  }
}

// Token lives strictly in RAM — never persisted to localStorage or sessionStorage.
let ramToken = "";
let unauthorizedHandler: (() => void) | null = null;

export function setUnauthorizedHandler(fn: (() => void) | null): void {
  unauthorizedHandler = fn;
}

export function getToken(): string {
  return ramToken;
}

export function setToken(token: string): void {
  ramToken = token.trim();
}

export function clearToken(): void {
  ramToken = "";
}

/**
 * Extract `#token=...` from the URL hash into RAM and immediately scrub the
 * browser location bar so the secret does not remain in history or bookmarks.
 */
export function extractTokenFromHash(): string {
  if (typeof window === "undefined") return "";
  const hash = window.location.hash;
  if (!hash || hash.length < 2) return ramToken;

  const raw = hash.startsWith("#") ? hash.slice(1) : hash;
  const params = new URLSearchParams(raw);
  const direct = params.get("token");
  let found = direct ? direct.trim() : "";

  if (!found && raw.startsWith("token=")) {
    found = decodeURIComponent(raw.slice("token=".length)).trim();
  }

  if (found) {
    ramToken = found;
    const cleanUrl = window.location.pathname + window.location.search;
    window.history.replaceState(null, "", cleanUrl);
  }
  return ramToken;
}

interface ApiEnvelope<T> {
  ok: boolean;
  error?: string;
  detail?: string;
  result?: T;
}

async function request<T>(
  method: "GET" | "POST" | "PATCH" | "DELETE",
  path: string,
  body?: unknown,
  options?: { auth?: boolean; timeoutMs?: number }
): Promise<T> {
  const needsAuth = options?.auth ?? true;
  const headers: Record<string, string> = {};
  if (needsAuth && ramToken) {
    headers["Authorization"] = `Bearer ${ramToken}`;
  }
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
  }

  const controller = new AbortController();
  const timer = window.setTimeout(
    () => controller.abort(),
    options?.timeoutMs ?? 20_000
  );

  try {
    const res = await fetch(path, {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
      cache: "no-store",
      signal: controller.signal,
    });

    const text = await res.text();
    let parsed: Record<string, unknown> = {};
    if (text) {
      try {
        parsed = JSON.parse(text) as Record<string, unknown>;
      } catch {
        parsed = { ok: false, error: "INVALID_JSON", detail: text.slice(0, 200) };
      }
    }

    if (res.status === 401) {
      if (needsAuth) {
        unauthorizedHandler?.();
      }
      throw new ApiError(
        401,
        String(parsed.error ?? "UNAUTHORIZED"),
        String(parsed.detail ?? "API token rejected or missing")
      );
    }

    if (!res.ok || parsed.ok === false) {
      throw new ApiError(
        res.status,
        String(parsed.error ?? `HTTP_${res.status}`),
        String(parsed.detail ?? parsed.error ?? res.statusText)
      );
    }

    return parsed as unknown as T;
  } catch (err) {
    if (err instanceof ApiError) throw err;
    if (err instanceof DOMException && err.name === "AbortError") {
      throw new ApiError(504, "TIMEOUT", "Request timed out waiting for daemon");
    }
    throw new ApiError(
      0,
      "NETWORK_ERROR",
      err instanceof Error ? err.message : "Failed to reach local daemon"
    );
  } finally {
    window.clearTimeout(timer);
  }
}

function unwrap<T>(resp: ApiEnvelope<T> | T): T {
  if (
    resp &&
    typeof resp === "object" &&
    "result" in resp &&
    (resp as ApiEnvelope<T>).result !== undefined
  ) {
    return (resp as ApiEnvelope<T>).result as T;
  }
  return resp as T;
}

export const api = {
  health(): Promise<HealthResponse> {
    return request<HealthResponse>("GET", "/v1/health", undefined, { auth: false });
  },

  async listBoards(): Promise<BoardsResponse> {
    const res = await request<{
      ok: boolean;
      boards?: BoardMeta[];
      port_errors?: PortError[];
    }>("GET", "/v1/boards");
    return {
      boards: res.boards ?? [],
      port_errors: res.port_errors ?? [],
    };
  },

  async rescanBoards(): Promise<BoardsResponse> {
    const res = await request<{
      ok: boolean;
      boards?: BoardMeta[];
      port_errors?: PortError[];
    }>("POST", "/v1/boards/rescan", {});
    return {
      boards: res.boards ?? [],
      port_errors: res.port_errors ?? [],
    };
  },

  timeSyncAll(unixMs?: number): Promise<TimeSyncAllResponse> {
    return request<TimeSyncAllResponse>(
      "POST",
      "/v1/time-sync-all",
      unixMs !== undefined ? { unix_ms: unixMs } : { unix_ms: Date.now() }
    );
  },

  flashStatus(): Promise<FlashStatusResponse> {
    return request<FlashStatusResponse>("GET", "/v1/flash/status");
  },

  flash(payload: {
    image?: "radio" | "bench" | string;
    devices?: string[];
    upgrade_boards?: string[];
    dry_run?: boolean;
  }): Promise<FlashResult> {
    return request<FlashResult>("POST", "/v1/flash", payload, { timeoutMs: 120_000 });
  },

  pairLocal(payload: {
    board_a: string;
    board_b: string;
    alias_a?: string;
    alias_b?: string;
    replace?: boolean;
  }): Promise<PairLocalResponse> {
    return request<PairLocalResponse>("POST", "/v1/pair/local", payload);
  },

  async boardStatus(boardId: string): Promise<BoardStatus> {
    const res = await request<ApiEnvelope<BoardStatus>>(
      "GET",
      `/v1/boards/${encodeURIComponent(boardId)}/status`
    );
    return unwrap(res);
  },

  async provision(
    boardId: string,
    payload: {
      label: string;
      pin: string;
      duress_pin?: string;
      relay_while_locked: boolean;
    }
  ): Promise<Record<string, unknown>> {
    const body: Record<string, unknown> = {
      label: payload.label,
      pin: payload.pin,
      relay_while_locked: payload.relay_while_locked,
    };
    if (payload.duress_pin) {
      body.duress_pin = payload.duress_pin;
    }
    const res = await request<ApiEnvelope<Record<string, unknown>>>(
      "POST",
      `/v1/boards/${encodeURIComponent(boardId)}/provision`,
      body,
      { timeoutMs: 30_000 }
    );
    return unwrap(res);
  },

  async unlock(boardId: string, pin: string): Promise<Record<string, unknown>> {
    const res = await request<ApiEnvelope<Record<string, unknown>>>(
      "POST",
      `/v1/boards/${encodeURIComponent(boardId)}/unlock`,
      { pin },
      { timeoutMs: 30_000 }
    );
    return unwrap(res);
  },

  async lock(boardId: string): Promise<Record<string, unknown>> {
    const res = await request<ApiEnvelope<Record<string, unknown>>>(
      "POST",
      `/v1/boards/${encodeURIComponent(boardId)}/lock`,
      {}
    );
    return unwrap(res);
  },

  async panicWipe(boardId: string): Promise<Record<string, unknown>> {
    const res = await request<ApiEnvelope<Record<string, unknown>>>(
      "POST",
      `/v1/boards/${encodeURIComponent(boardId)}/panic-wipe`,
      { confirm: true }
    );
    return unwrap(res);
  },

  async timeSync(boardId: string, unixMs?: number): Promise<Record<string, unknown>> {
    const res = await request<ApiEnvelope<Record<string, unknown>>>(
      "POST",
      `/v1/boards/${encodeURIComponent(boardId)}/time-sync`,
      { unix_ms: unixMs ?? Date.now() }
    );
    return unwrap(res);
  },

  async rfConfig(
    boardId: string,
    payload: {
      tx_power_dbm?: number;
      confirm_power?: boolean;
      rf_mode?: string;
      preset?: string;
      cover_traffic?: boolean;
      cover_mean_secs?: number;
      relay_while_locked?: boolean;
    }
  ): Promise<Record<string, unknown>> {
    const res = await request<ApiEnvelope<Record<string, unknown>>>(
      "POST",
      `/v1/boards/${encodeURIComponent(boardId)}/rf/config`,
      payload
    );
    return unwrap(res);
  },

  async rfEnable(boardId: string, enabled: boolean): Promise<Record<string, unknown>> {
    const res = await request<ApiEnvelope<Record<string, unknown>>>(
      "POST",
      `/v1/boards/${encodeURIComponent(boardId)}/rf/enable`,
      { enabled }
    );
    return unwrap(res);
  },

  async meshKey(
    boardId: string,
    payload: { generate: true } | { key_hex: string }
  ): Promise<{ has_mesh_rf_key?: boolean; key_hex?: string }> {
    const res = await request<
      ApiEnvelope<{ has_mesh_rf_key?: boolean; key_hex?: string }>
    >("POST", `/v1/boards/${encodeURIComponent(boardId)}/mesh-key`, payload);
    return unwrap(res);
  },

  async contacts(boardId: string): Promise<Contact[]> {
    const res = await request<ApiEnvelope<{ contacts: Contact[] }>>(
      "GET",
      `/v1/boards/${encodeURIComponent(boardId)}/contacts`
    );
    const inner = unwrap(res);
    return inner.contacts ?? [];
  },

  async renameContact(
    boardId: string,
    contactId: number,
    alias: string
  ): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>(
      "PATCH",
      `/v1/boards/${encodeURIComponent(boardId)}/contacts/${contactId}/alias`,
      { alias }
    );
  },

  async blockContact(boardId: string, contactId: number): Promise<void> {
    await request(
      "POST",
      `/v1/boards/${encodeURIComponent(boardId)}/contacts/${contactId}/block`,
      {}
    );
  },

  async unblockContact(boardId: string, contactId: number): Promise<void> {
    await request(
      "POST",
      `/v1/boards/${encodeURIComponent(boardId)}/contacts/${contactId}/unblock`,
      {}
    );
  },

  async deleteContact(boardId: string, contactId: number): Promise<void> {
    await request(
      "DELETE",
      `/v1/boards/${encodeURIComponent(boardId)}/contacts/${contactId}`
    );
  },

  async pairOffer(boardId: string): Promise<PairOfferResult> {
    const res = await request<ApiEnvelope<PairOfferResult>>(
      "POST",
      `/v1/boards/${encodeURIComponent(boardId)}/pair/offer`,
      {}
    );
    return unwrap(res);
  },

  async pairRespond(boardId: string, record: string): Promise<PairRespondResult> {
    const res = await request<ApiEnvelope<PairRespondResult>>(
      "POST",
      `/v1/boards/${encodeURIComponent(boardId)}/pair/respond`,
      { record }
    );
    return unwrap(res);
  },

  async pairImportResponse(
    boardId: string,
    record: string
  ): Promise<PairImportResponseResult> {
    const res = await request<ApiEnvelope<PairImportResponseResult>>(
      "POST",
      `/v1/boards/${encodeURIComponent(boardId)}/pair/import-response`,
      { record }
    );
    return unwrap(res);
  },

  async pairConfirm(
    boardId: string,
    record: string,
    replace = false
  ): Promise<PairConfirmResult> {
    const res = await request<ApiEnvelope<PairConfirmResult>>(
      "POST",
      `/v1/boards/${encodeURIComponent(boardId)}/pair/confirm`,
      { record, replace }
    );
    return unwrap(res);
  },

  async pairAbort(boardId: string): Promise<void> {
    await request("POST", `/v1/boards/${encodeURIComponent(boardId)}/pair/abort`, {});
  },

  async messages(boardId: string, contactId?: number): Promise<MessageRecord[]> {
    const q = contactId !== undefined ? `?contact_id=${contactId}` : "";
    const res = await request<{ ok: boolean; messages: MessageRecord[] }>(
      "GET",
      `/v1/boards/${encodeURIComponent(boardId)}/messages${q}`
    );
    return res.messages ?? [];
  },

  async clearMessages(boardId: string, contactId?: number): Promise<void> {
    const q = contactId !== undefined ? `?contact_id=${contactId}` : "";
    await request(
      "DELETE",
      `/v1/boards/${encodeURIComponent(boardId)}/messages${q}`
    );
  },

  async sendMessage(
    boardId: string,
    contactId: number,
    text: string,
    timeoutS = 40
  ): Promise<{ status?: string }> {
    const res = await request<ApiEnvelope<{ status?: string }>>(
      "POST",
      `/v1/boards/${encodeURIComponent(boardId)}/send`,
      { contact_id: contactId, text, timeout_s: timeoutS },
      { timeoutMs: (timeoutS + 10) * 1000 }
    );
    return unwrap(res);
  },

  async renameBoard(
    boardId: string,
    name: string
  ): Promise<{ board_id: string; label: string; firmware_label: string }> {
    const res = await request<
      ApiEnvelope<{ board_id: string; label: string; firmware_label: string }>
    >("PATCH", `/v1/boards/${encodeURIComponent(boardId)}/name`, { name });
    return unwrap(res);
  },

  updateStatus(): Promise<UpdateStatusInfo> {
    return request<UpdateStatusInfo>("GET", "/v1/update/status");
  },

  checkUpdate(repo?: string): Promise<UpdateCheckResponse> {
    const q = repo ? `?repo=${encodeURIComponent(repo)}` : "";
    return request<UpdateCheckResponse>("GET", `/v1/update/check${q}`, undefined, {
      timeoutMs: 25_000,
    });
  },

  applyUpdate(payload?: {
    repo?: string;
    force?: boolean;
    restart?: boolean;
  }): Promise<UpdateApplyResponse> {
    return request<UpdateApplyResponse>(
      "POST",
      "/v1/update/apply",
      payload ?? {},
      { timeoutMs: 95_000 }
    );
  },

  async bootsel(boardId: string): Promise<void> {
    await request("POST", `/v1/boards/${encodeURIComponent(boardId)}/bootsel`, {});
  },

  async reboot(boardId: string): Promise<void> {
    await request("POST", `/v1/boards/${encodeURIComponent(boardId)}/reboot`, {});
  },
};

const SSE_EVENT_NAMES = [
  "received",
  "tx_result",
  "vault_locked",
  "boards_changed",
  "board_renamed",
  "bootsel_changed",
  "flash_progress",
  "update_progress",
  "message_recorded",
  "alias_updated",
] as const;

export function connectSseStream(
  token: string,
  onEvent: (ev: SseEvent) => void,
  onStatus: (state: SseConnectionState) => void
): () => void {
  if (!token) {
    onStatus("auth_required");
    return () => {};
  }

  onStatus("reconnecting");
  const url = `/v1/stream?token=${encodeURIComponent(token)}`;
  const es = new EventSource(url);

  const handleRaw = (rawData: string, fallbackType?: string) => {
    if (!rawData) return;
    try {
      const parsed = JSON.parse(rawData) as Partial<SseEvent>;
      const ev: SseEvent = {
        seq: typeof parsed.seq === "number" ? parsed.seq : 0,
        type: parsed.type || fallbackType || "message",
        board_id: parsed.board_id ?? "",
        ts_ms: typeof parsed.ts_ms === "number" ? parsed.ts_ms : Date.now(),
        data: (parsed.data as Record<string, unknown>) ?? {},
      };
      onEvent(ev);
    } catch {
      // Ignore malformed keepalive or non-JSON SSE frames
    }
  };

  es.onopen = () => {
    onStatus("live");
  };

  es.onerror = () => {
    if (es.readyState === EventSource.CLOSED) {
      onStatus("disconnected");
    } else {
      onStatus("reconnecting");
    }
  };

  es.onmessage = (e) => {
    handleRaw(e.data);
  };

  for (const name of SSE_EVENT_NAMES) {
    es.addEventListener(name, (e) => {
      const msg = e as MessageEvent<string>;
      handleRaw(msg.data, name);
    });
  }

  return () => {
    es.close();
    onStatus("disconnected");
  };
}
