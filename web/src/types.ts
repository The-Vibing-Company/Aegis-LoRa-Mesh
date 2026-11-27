export type ThemeMode = "light" | "dark";
export type RfMode = "fixed" | "fhss";
export type ModemPreset = "fast" | "balanced" | "long";
export type SseConnectionState = "live" | "reconnecting" | "disconnected" | "auth_required";

export interface HealthResponse {
  ok: boolean;
  version: string;
  app_version?: string;
  boards: number;
  bootsel_count?: number;
}

export interface BoardMeta {
  board_id: string;
  port: string;
  realpath: string;
  by_id?: string | null;
  label: string;
  firmware_label?: string;
  buffered_events: number;
  last_seq: number;
}

export interface PortError {
  port: string;
  error: string;
}

export interface BoardsResponse {
  boards: BoardMeta[];
  port_errors: PortError[];
}

export interface RadioCounters {
  tx_attempts?: number;
  tx_ok?: number;
  rx_ok?: number;
  rx_crc_bad?: number;
  auth_fail?: number;
  replay_drop?: number;
  forwards?: number;
  chaff_tx?: number;
}

export interface BoardStatus {
  board?: string;
  firmware_version?: string;
  image?: string;
  provisioned: boolean;
  unlocked: boolean;
  locked?: boolean;
  locked_out_wiped?: boolean;
  label: string;
  firmware_label?: string;
  radio_available?: boolean;
  radio_version?: number;
  radio_dio0_ok?: boolean;
  dio0_ok?: boolean;
  radio_stage?: string;
  rf_enabled: boolean;
  armed_next_boot?: boolean;
  relay_while_locked: boolean;
  tx_power_dbm: number;
  preset: ModemPreset | string;
  rf_mode: RfMode | string;
  cover_traffic: boolean;
  cover_mean_secs?: number;
  has_mesh_rf_key?: boolean;
  time_valid?: boolean;
  unix_seconds?: number;
  contacts_count?: number;
  counters?: RadioCounters;
}

export interface Contact {
  contact_id: number;
  pubkey_fp: string;
  alias?: string | null;
  blocked: boolean;
  ns: number;
  nr: number;
}

export type MessageDirection = "in" | "out" | "sys";
export type MessageDeliveryStatus =
  | "sending"
  | "acknowledged"
  | "delivered"
  | "unconfirmed"
  | "failed"
  | "received"
  | string;

export interface MessageRecord {
  msg_id: string;
  direction: MessageDirection;
  contact_id: number;
  text: string;
  status: MessageDeliveryStatus;
  n?: number;
  epoch?: number;
  ts_ms: number;
}

export interface FirmwareImage {
  name: "radio" | "bench" | string;
  filename: string;
  sha256: string;
  size_bytes: number;
}

export interface BootselDevice {
  serial: string;
  device_path: string;
  mountpoint: string;
  platform: string;
}

export interface FlashStatusResponse {
  ok: boolean;
  images: FirmwareImage[];
  bootsel_devices: BootselDevice[];
}

export interface FlashResult {
  ok?: boolean;
  image?: string;
  filename?: string;
  sha256?: string;
  flashed?: Array<Record<string, unknown>>;
  failed?: Array<{ serial?: string; device_path?: string; error?: string }>;
  upgraded?: unknown[];
  dry_run?: boolean;
  detail?: string;
}

export interface TimeSyncAllResponse {
  ok: boolean;
  unix_ms: number;
  synced: string[];
  errors: Record<string, string> | Array<{ board_id: string; error: string } | string>;
}

export interface PairOfferResult {
  record: string;
}

export interface PairRespondResult {
  response: string;
  confirm: string;
  fingerprint: string;
  sas_words: string[];
}

export interface PairImportResponseResult {
  confirm: string;
  fingerprint: string;
  sas_words: string[];
}

export interface PairConfirmResult {
  contact_id: number;
  fingerprint: string;
  sas_words: string[];
}

export interface PairLocalResponse {
  ok: boolean;
  board_a: string;
  board_b: string;
  contact_id_a: number;
  contact_id_b: number;
  fingerprint: string;
  sas_words: string[];
}

export type SseEventType =
  | "received"
  | "tx_result"
  | "vault_locked"
  | "boards_changed"
  | "board_renamed"
  | "bootsel_changed"
  | "flash_progress"
  | "update_progress"
  | "message_recorded"
  | "alias_updated";

export interface SseEvent<T = Record<string, unknown>> {
  seq: number;
  type: SseEventType | string;
  board_id: string;
  ts_ms: number;
  data: T;
}

export interface FlashProgressStep {
  step: string;
  message?: string;
  device?: string;
  board_id?: string;
  image?: string;
  progress?: number;
  error?: string;
  ts_ms: number;
}

export interface ToastItem {
  id: number;
  tone: "info" | "success" | "warn" | "error";
  title: string;
  detail?: string;
}

export interface UpdateStatusInfo {
  ok?: boolean;
  version: string;
  install_kind: "zipapp" | "binary" | "deb" | "source" | string;
  executable_path: string;
  can_self_update: boolean;
  update_hint: string;
  default_repo?: string;
}

export interface UpdateCheckResponse {
  ok: boolean;
  repo: string;
  current_version: string;
  latest_version: string;
  tag: string;
  update_available: boolean;
  release_url: string;
  release_notes?: string;
  published_at?: string;
  asset_name?: string | null;
  asset_url?: string | null;
  asset_size?: number | null;
  sha256sums_url?: string | null;
  deb_url?: string | null;
  deb_name?: string | null;
  install_kind: string;
  executable_path: string;
  can_self_update: boolean;
  update_hint: string;
}

export interface UpdateApplyResponse {
  ok: boolean;
  updated: boolean;
  already_up_to_date?: boolean;
  old_version: string;
  new_version: string;
  tag: string;
  asset_name?: string;
  sha256?: string;
  installed_path: string;
  install_kind: string;
  restart_required: boolean;
  restarting?: boolean;
  release_url?: string;
}

export interface UpdateProgressStep {
  stage: string;
  detail: string;
  ts_ms: number;
}
