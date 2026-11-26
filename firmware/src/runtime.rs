use core::fmt::Write;
use aegis_crypto::csprng::EntropyPool;
use aegis_node::{
    engine::{LockReason, NodeEngine, NodeEvent, RfMode, TxOutcome},
    NodeError,
};
use aegis_proto::frame::ModemPreset;
use aegis_vault::vault::VaultStatus;
use embassy_futures::select::{select3, Either3};
use embassy_rp::{peripherals::TRNG, trng::Trng};
use embassy_time::{Duration, Instant, Timer};
use heapless::String;
use serde::Deserialize;

use crate::{
    board::{BOARD_NAME, FW_VERSION, IMAGE_NAME},
    radio::{RadioCommand, RadioEvent, RADIO_CMD_CH, RADIO_EVT_CH},
    storage::FlashVaultStore,
    usb::{MAX_USB_REPLY_LEN, USB_IN_CH, USB_OUT_CH},
};

#[derive(Deserialize)]
struct UsbRequest<'a> {
    id: u64,
    op: Option<&'a str>,
    cmd: Option<&'a str>,
    label: Option<&'a str>,
    pin: Option<&'a str>,
    duress_pin: Option<&'a str>,
    relay_while_locked: Option<bool>,
    unix_seconds: Option<u64>,
    unix_ms: Option<u64>,
    enabled: Option<bool>,
    armed: Option<bool>,
    tx_power_dbm: Option<i8>,
    preset: Option<&'a str>,
    modulation: Option<&'a str>,
    rf_mode: Option<&'a str>,
    cover_traffic: Option<bool>,
    cover_mean_secs: Option<u16>,
    key_hex: Option<&'a str>,
    contact_id: Option<u8>,
    peer: Option<&'a str>,
    text: Option<&'a str>,
    record: Option<&'a str>,
    offer: Option<&'a str>,
    replace: Option<bool>,
}

pub enum RebootAction {
    Normal,
    Bootsel,
}

pub struct RuntimeState {
    pub engine: NodeEngine,
    pub rng: EntropyPool,
    pub radio_version: u8,
    pub radio_dio0_ok: bool,
    pub radio_stage: &'static str,
    pub pending_send_req_id: [Option<u64>; 16],
    pub pending_reboot: Option<RebootAction>,
}

#[embassy_executor::task]
pub async fn runtime_task(
    state: &'static mut RuntimeState,
    mut flash: FlashVaultStore<'static>,
    mut trng: Trng<'static, TRNG>,
) {
    let mut last_freq_hz = state.engine.current_freq_hz(now_ms());
    let mut last_rf_enabled = state.engine.status(now_ms()).rf_enabled;

    if last_rf_enabled {
        let st = state.engine.status(now_ms());
        let _ = RADIO_CMD_CH
            .send(RadioCommand::SetConfig {
                enabled: true,
                freq_hz: last_freq_hz,
                preset: st.preset,
            })
            .await;
    }

    loop {
        if state.rng.needs_reseed() {
            let mut seed = [0u8; 32];
            trng.fill_bytes(&mut seed).await;
            let _ = state.rng.reseed(&seed);
        }

        match select3(
            USB_IN_CH.receive(),
            RADIO_EVT_CH.receive(),
            Timer::after(Duration::from_millis(50)),
        )
        .await
        {
            Either3::First(line) => {
                let t = now_ms();
                handle_usb_line(state, &line, t);
            }
            Either3::Second(evt) => {
                let t = now_ms();
                match evt {
                    RadioEvent::Probe {
                        version,
                        available,
                        dio0_ok,
                        stage,
                    } => {
                        state.radio_version = version;
                        state.radio_dio0_ok = dio0_ok;
                        state.radio_stage = stage;
                        let _ = available;
                    }
                    RadioEvent::Frame(frame) => {
                        state.engine.on_rf_frame(&frame, &mut state.rng, t);
                    }
                    RadioEvent::TxDone {
                        ok,
                        contact_id,
                        channel_busy,
                    } => {
                        state.engine.notify_tx_outcome(ok, contact_id, channel_busy);
                    }
                }
            }
            Either3::Third(()) => {}
        }

        let t = now_ms();
        state.engine.tick(&mut state.rng, t);

        // 1. Flush all encrypted flash mutations BEFORE transmitting frames or emitting UI events.
        while let Some(op) = state.engine.pop_pending_flash_op() {
            let _ = flash.apply_op(op, &state.engine.storage).await;
        }

        // 2. Push RF config changes if FHSS slot or RF enable changed.
        let st = state.engine.status(t);
        let cur_freq = state.engine.current_freq_hz(t);
        if st.rf_enabled != last_rf_enabled || (st.rf_enabled && cur_freq != last_freq_hz) {
            last_rf_enabled = st.rf_enabled;
            last_freq_hz = cur_freq;
            let _ = RADIO_CMD_CH.try_send(RadioCommand::SetConfig {
                enabled: st.rf_enabled,
                freq_hz: cur_freq,
                preset: st.preset,
            });
        }

        // 3. Dispatch outbound frames to radio task.
        while let Some(pkt) = state.engine.pop_tx_packet() {
            let _ = RADIO_CMD_CH.try_send(RadioCommand::Transmit(pkt));
        }

        // 4. Emit asynchronous USB events and resolve pending send requests.
        while let Some(ev) = state.engine.pop_event() {
            emit_node_event(state, ev);
        }

        // 5. Execute deferred reboot/BOOTSEL after flushing flash & letting USB CDC drain reply.
        if let Some(action) = state.pending_reboot.take() {
            Timer::after(Duration::from_millis(150)).await;
            match action {
                RebootAction::Bootsel => {
                    embassy_rp::rom_data::reset_to_usb_boot(0, 0);
                }
                RebootAction::Normal => {
                    cortex_m::peripheral::SCB::sys_reset();
                }
            }
        }
    }
}

fn now_ms() -> u64 {
    Instant::now().as_millis()
}

fn handle_usb_line(state: &mut RuntimeState, line: &str, t: u64) {
    let Ok((req, _)) = serde_json_core::from_str::<UsbRequest<'_>>(line) else {
        send_err(0, "BAD_REQUEST");
        return;
    };
    let Some(op_name) = req.op.or(req.cmd) else {
        send_err(req.id, "BAD_REQUEST");
        return;
    };

    let mut out = String::<MAX_USB_REPLY_LEN>::new();
    match op_name {
        "status" => {
            let st = state.engine.status(t);
            let unlocked = st.vault_status == VaultStatus::Unlocked;
            let provisioned = st.vault_status != VaultStatus::Unprovisioned;
            let wiped = st.vault_status == VaultStatus::WipedOrFaulted;
            let lbl = st.label.as_deref().unwrap_or("");
            let _ = write!(
                out,
                "{{\"id\":{},\"ok\":true,\"result\":{{\"board\":\"{}\",\"firmware_version\":\"{}\",\"image\":\"{}\",\"provisioned\":{},\"unlocked\":{},\"locked_out_wiped\":{},\"label\":\"{}\",\"radio_available\":{},\"radio_version\":{},\"radio_dio0_ok\":{},\"radio_stage\":\"{}\",\"rf_enabled\":{},\"armed_next_boot\":{},\"relay_while_locked\":{},\"tx_power_dbm\":{},\"preset\":\"{}\",\"rf_mode\":\"{}\",\"cover_traffic\":{},\"cover_mean_secs\":{},\"has_mesh_rf_key\":{},\"time_valid\":{},\"unix_seconds\":{},\"contacts_count\":{},\"counters\":{{\"tx_attempts\":{},\"tx_ok\":{},\"rx_ok\":{},\"rx_crc_bad\":{},\"auth_fail\":{},\"replay_drop\":{},\"forwards\":{},\"chaff_tx\":{}}}}}}}\n",
                req.id,
                BOARD_NAME,
                FW_VERSION,
                IMAGE_NAME,
                provisioned,
                unlocked,
                wiped,
                lbl,
                st.radio_available,
                state.radio_version,
                state.radio_dio0_ok,
                state.radio_stage,
                st.rf_enabled,
                st.armed_next_boot,
                st.relay_while_locked,
                st.tx_power_dbm,
                st.preset.as_str(),
                st.rf_mode.as_str(),
                st.cover_traffic,
                st.cover_mean_secs,
                st.has_mesh_rf_key,
                st.time_valid,
                st.unix_seconds,
                st.contacts_count,
                st.counters.tx_attempts,
                st.counters.tx_ok,
                st.counters.rx_ok,
                st.counters.rx_crc_bad,
                st.counters.auth_fail,
                st.counters.replay_drop,
                st.counters.forwards,
                st.counters.chaff_tx,
            );
            let _ = USB_OUT_CH.try_send(out);
        }
        "provision" => {
            let (Some(lbl), Some(pin)) = (req.label, req.pin) else {
                send_err(req.id, "BAD_REQUEST");
                return;
            };
            match state.engine.provision(
                lbl,
                pin.as_bytes(),
                req.duress_pin.map(|d| d.as_bytes()),
                req.relay_while_locked.unwrap_or(false),
                &mut state.rng,
                t,
            ) {
                Ok(()) => {
                    let _ = write!(out, "{{\"id\":{},\"ok\":true,\"result\":{{\"provisioned\":true,\"unlocked\":true}}}}\n", req.id);
                    let _ = USB_OUT_CH.try_send(out);
                }
                Err(e) => send_err(req.id, err_str(e)),
            }
        }
        "unlock" => {
            let Some(pin) = req.pin else {
                send_err(req.id, "BAD_REQUEST");
                return;
            };
            match state.engine.unlock(pin.as_bytes(), &mut state.rng, t) {
                Ok(aegis_vault::vault::UnlockOutcome::Unlocked { contacts_count }) => {
                    let _ = write!(out, "{{\"id\":{},\"ok\":true,\"result\":{{\"unlocked\":true,\"contacts_count\":{}}}}}\n", req.id, contacts_count);
                    let _ = USB_OUT_CH.try_send(out);
                }
                Err(e) => send_err(req.id, err_str(e)),
            }
        }
        "lock" => {
            state.engine.lock(LockReason::Manual);
            let _ = write!(out, "{{\"id\":{},\"ok\":true,\"result\":{{\"unlocked\":false}}}}\n", req.id);
            let _ = USB_OUT_CH.try_send(out);
        }
        "panic_wipe" => match state.engine.panic_wipe() {
            Ok(()) => {
                let _ = write!(out, "{{\"id\":{},\"ok\":true,\"result\":{{\"wiped\":true}}}}\n", req.id);
                let _ = USB_OUT_CH.try_send(out);
            }
            Err(e) => send_err(req.id, err_str(e)),
        },
        "time_set" | "time_sync" => {
            let unix_s = req.unix_seconds.or_else(|| req.unix_ms.map(|ms| ms / 1000));
            let Some(unix_s) = unix_s else {
                send_err(req.id, "BAD_REQUEST");
                return;
            };
            match state.engine.set_time(unix_s, t) {
                Ok(()) => {
                    let _ = write!(out, "{{\"id\":{},\"ok\":true,\"result\":{{\"time_valid\":true,\"unix_seconds\":{}}}}}\n", req.id, unix_s);
                    let _ = USB_OUT_CH.try_send(out);
                }
                Err(e) => send_err(req.id, err_str(e)),
            }
        }
        "rf_enable" => {
            let Some(en) = req.enabled else {
                send_err(req.id, "BAD_REQUEST");
                return;
            };
            match state.engine.rf_enable(en, t) {
                Ok(()) => {
                    let _ = write!(out, "{{\"id\":{},\"ok\":true,\"result\":{{\"rf_enabled\":{}}}}}\n", req.id, en);
                    let _ = USB_OUT_CH.try_send(out);
                }
                Err(e) => send_err(req.id, err_str(e)),
            }
        }
        "rf_arm_next_boot" => {
            let armed = req.armed.unwrap_or(true);
            match state.engine.rf_arm_next_boot(armed, t) {
                Ok(()) => {
                    let _ = write!(out, "{{\"id\":{},\"ok\":true,\"result\":{{\"armed_next_boot\":{}}}}}\n", req.id, armed);
                    let _ = USB_OUT_CH.try_send(out);
                }
                Err(e) => send_err(req.id, err_str(e)),
            }
        }
        "rf_config_set" => {
            let preset = match req.preset.or(req.modulation) {
                Some("fast") => Some(ModemPreset::Fast),
                Some("balanced") => Some(ModemPreset::Balanced),
                Some("long") => Some(ModemPreset::Long),
                Some(_) => {
                    send_err(req.id, "BAD_REQUEST");
                    return;
                }
                None => None,
            };
            let mode = match req.rf_mode {
                Some("fixed") => Some(RfMode::Fixed),
                Some("fhss") => Some(RfMode::Fhss),
                Some(_) => {
                    send_err(req.id, "BAD_REQUEST");
                    return;
                }
                None => None,
            };
            match state.engine.rf_config_set(
                req.tx_power_dbm,
                preset,
                mode,
                req.cover_traffic,
                req.cover_mean_secs,
                req.relay_while_locked,
                &mut state.rng,
                t,
            ) {
                Ok(()) => {
                    let st = state.engine.status(t);
                    let _ = write!(
                        out,
                        "{{\"id\":{},\"ok\":true,\"result\":{{\"tx_power_dbm\":{},\"preset\":\"{}\",\"rf_mode\":\"{}\",\"cover_traffic\":{},\"relay_while_locked\":{}}}}}\n",
                        req.id,
                        st.tx_power_dbm,
                        st.preset.as_str(),
                        st.rf_mode.as_str(),
                        st.cover_traffic,
                        st.relay_while_locked
                    );
                    let _ = USB_OUT_CH.try_send(out);
                }
                Err(e) => send_err(req.id, err_str(e)),
            }
        }
        "mesh_rf_key_set" => {
            let Some(khex) = req.key_hex else {
                send_err(req.id, "BAD_REQUEST");
                return;
            };
            let mut key = [0u8; 32];
            let mut generated = false;
            if khex == "generate" {
                if state.rng.fill_bytes_checked(&mut key).is_err() {
                    send_err(req.id, "RNG_FAULT");
                    return;
                }
                generated = true;
            } else if !parse_hex32(khex, &mut key) {
                send_err(req.id, "BAD_REQUEST");
                return;
            }
            match state.engine.mesh_rf_key_set(key, &mut state.rng, t) {
                Ok(()) => {
                    let _ = write!(out, "{{\"id\":{},\"ok\":true,\"result\":{{\"has_mesh_rf_key\":true", req.id);
                    if generated {
                        let _ = out.push_str(",\"key_hex\":\"");
                        for b in key {
                            let _ = write!(out, "{:02x}", b);
                        }
                        let _ = out.push('"');
                    }
                    let _ = out.push_str("}}\n");
                    let _ = USB_OUT_CH.try_send(out);
                }
                Err(e) => send_err(req.id, err_str(e)),
            }
        }
        "contacts" => match state.engine.contacts() {
            Ok(list) => {
                let _ = write!(out, "{{\"id\":{},\"ok\":true,\"result\":{{\"contacts\":[", req.id);
                for (i, c) in list.iter().enumerate() {
                    if i > 0 {
                        let _ = out.push(',');
                    }
                    let _ = write!(
                        out,
                        "{{\"contact_id\":{},\"pubkey_fp\":\"{}\",\"blocked\":{},\"ns\":{},\"nr\":{}}}",
                        c.contact_id, c.pubkey_fp, c.blocked, c.ns, c.nr
                    );
                }
                let _ = out.push_str("]}}\n");
                let _ = USB_OUT_CH.try_send(out);
            }
            Err(e) => send_err(req.id, err_str(e)),
        },
        "send" => {
            let cid_opt = req
                .contact_id
                .or_else(|| req.peer.and_then(|p| p.parse::<u8>().ok()));
            let (Some(cid), Some(txt)) = (cid_opt, req.text) else {
                send_err(req.id, "BAD_REQUEST");
                return;
            };
            match state.engine.send_text(cid, txt.as_bytes(), &mut state.rng, t) {
                Ok(()) => {
                    if cid >= 1 && cid <= 16 {
                        state.pending_send_req_id[(cid - 1) as usize] = Some(req.id);
                    }
                }
                Err(e) => send_err(req.id, err_str(e)),
            }
        }
        "block" | "unblock" => {
            let Some(cid) = req.contact_id else {
                send_err(req.id, "BAD_REQUEST");
                return;
            };
            let blk = op_name == "block";
            match state.engine.block_contact(cid, blk, &mut state.rng, t) {
                Ok(()) => {
                    let _ = write!(out, "{{\"id\":{},\"ok\":true,\"result\":{{\"contact_id\":{},\"blocked\":{}}}}}\n", req.id, cid, blk);
                    let _ = USB_OUT_CH.try_send(out);
                }
                Err(e) => send_err(req.id, err_str(e)),
            }
        }
        "contact_delete" => {
            let Some(cid) = req.contact_id else {
                send_err(req.id, "BAD_REQUEST");
                return;
            };
            match state.engine.delete_contact(cid, t) {
                Ok(()) => {
                    let _ = write!(out, "{{\"id\":{},\"ok\":true,\"result\":{{\"deleted\":{}}}}}\n", req.id, cid);
                    let _ = USB_OUT_CH.try_send(out);
                }
                Err(e) => send_err(req.id, err_str(e)),
            }
        }
        "pair_offer" => match state.engine.pair_offer(&mut state.rng, t) {
            Ok(rec) => {
                let _ = write!(out, "{{\"id\":{},\"ok\":true,\"result\":{{\"record\":\"{}\"}}}}\n", req.id, rec);
                let _ = USB_OUT_CH.try_send(out);
            }
            Err(e) => send_err(req.id, err_str(e)),
        },
        "pair_respond" => {
            let Some(rec) = req.record.or(req.offer) else {
                send_err(req.id, "BAD_REQUEST");
                return;
            };
            match state.engine.pair_respond(rec, &mut state.rng, t) {
                Ok((resp, conf, sas, fp)) => {
                    let _ = write!(
                        out,
                        "{{\"id\":{},\"ok\":true,\"result\":{{\"response\":\"{}\",\"confirm\":\"{}\",\"fingerprint\":\"{}\",\"sas_words\":[\"{}\",\"{}\",\"{}\",\"{}\",\"{}\",\"{}\"]}}}}\n",
                        req.id, resp, conf, fp, sas[0], sas[1], sas[2], sas[3], sas[4], sas[5]
                    );
                    let _ = USB_OUT_CH.try_send(out);
                }
                Err(e) => send_err(req.id, err_str(e)),
            }
        }
        "pair_import_response" => {
            let Some(rec) = req.record else {
                send_err(req.id, "BAD_REQUEST");
                return;
            };
            match state.engine.pair_import_response(rec, t) {
                Ok((conf, sas, fp)) => {
                    let _ = write!(
                        out,
                        "{{\"id\":{},\"ok\":true,\"result\":{{\"confirm\":\"{}\",\"fingerprint\":\"{}\",\"sas_words\":[\"{}\",\"{}\",\"{}\",\"{}\",\"{}\",\"{}\"]}}}}\n",
                        req.id, conf, fp, sas[0], sas[1], sas[2], sas[3], sas[4], sas[5]
                    );
                    let _ = USB_OUT_CH.try_send(out);
                }
                Err(e) => send_err(req.id, err_str(e)),
            }
        }
        "pair_confirm" => {
            let Some(rec) = req.record else {
                send_err(req.id, "BAD_REQUEST");
                return;
            };
            match state
                .engine
                .pair_confirm(rec, req.replace.unwrap_or(false), &mut state.rng, t)
            {
                Ok((cid, fp, sas)) => {
                    let _ = write!(
                        out,
                        "{{\"id\":{},\"ok\":true,\"result\":{{\"contact_id\":{},\"fingerprint\":\"{}\",\"sas_words\":[\"{}\",\"{}\",\"{}\",\"{}\",\"{}\",\"{}\"]}}}}\n",
                        req.id, cid, fp, sas[0], sas[1], sas[2], sas[3], sas[4], sas[5]
                    );
                    let _ = USB_OUT_CH.try_send(out);
                }
                Err(e) => send_err(req.id, err_str(e)),
            }
        }
        "pair_abort" => {
            state.engine.pair_abort();
            let _ = write!(out, "{{\"id\":{},\"ok\":true,\"result\":{{\"aborted\":true}}}}\n", req.id);
            let _ = USB_OUT_CH.try_send(out);
        }
        "reboot_bootsel" | "bootsel" => {
            state.engine.lock(LockReason::Manual);
            let _ = state.engine.rf_enable(false, t);
            let _ = write!(
                out,
                "{{\"id\":{},\"ok\":true,\"result\":{{\"rebooting\":\"bootsel\"}}}}\n",
                req.id
            );
            let _ = USB_OUT_CH.try_send(out);
            state.pending_reboot = Some(RebootAction::Bootsel);
        }
        "reboot" => {
            state.engine.lock(LockReason::Manual);
            let _ = state.engine.rf_enable(false, t);
            let _ = write!(
                out,
                "{{\"id\":{},\"ok\":true,\"result\":{{\"rebooting\":\"normal\"}}}}\n",
                req.id
            );
            let _ = USB_OUT_CH.try_send(out);
            state.pending_reboot = Some(RebootAction::Normal);
        }
        _ => send_err(req.id, "UNKNOWN_OP"),
    }
}

fn emit_node_event(state: &mut RuntimeState, ev: NodeEvent) {
    let mut out = String::<MAX_USB_REPLY_LEN>::new();
    match ev {
        NodeEvent::Received {
            contact_id,
            n,
            epoch,
            text,
        } => {
            let txt = core::str::from_utf8(&text).unwrap_or("");
            let _ = write!(
                out,
                "{{\"event\":\"received\",\"contact_id\":{},\"n\":{},\"epoch\":{},\"text\":\"",
                contact_id, n, epoch
            );
            push_json_escaped(&mut out, txt);
            let _ = out.push_str("\"}\n");
            let _ = USB_OUT_CH.try_send(out);
        }
        NodeEvent::TxResult { contact_id, status } => {
            let st_str = match status {
                TxOutcome::Acknowledged => "ACKNOWLEDGED",
                TxOutcome::Unconfirmed => "UNCONFIRMED",
                TxOutcome::ContactBlocked => "CONTACT_BLOCKED",
                TxOutcome::ChannelBusy => "CHANNEL_BUSY",
            };
            if contact_id >= 1 && contact_id <= 16 {
                if let Some(req_id) = state.pending_send_req_id[(contact_id - 1) as usize].take() {
                    if status == TxOutcome::ContactBlocked || status == TxOutcome::ChannelBusy {
                        send_err(req_id, st_str);
                        return;
                    }
                    let mut rep = String::<MAX_USB_REPLY_LEN>::new();
                    let _ = write!(
                        rep,
                        "{{\"id\":{},\"ok\":true,\"result\":{{\"status\":\"{}\"}}}}\n",
                        req_id, st_str
                    );
                    let _ = USB_OUT_CH.try_send(rep);
                    return;
                }
            }
            let _ = write!(
                out,
                "{{\"event\":\"tx_result\",\"contact_id\":{},\"status\":\"{}\"}}\n",
                contact_id, st_str
            );
            let _ = USB_OUT_CH.try_send(out);
        }
        NodeEvent::VaultLocked { reason } => {
            let r = match reason {
                LockReason::Manual => "manual",
                LockReason::Idle => "idle",
                LockReason::Panic => "panic",
            };
            let _ = write!(out, "{{\"event\":\"vault_locked\",\"reason\":\"{}\"}}\n", r);
            let _ = USB_OUT_CH.try_send(out);
        }
    }
}

fn push_json_escaped(out: &mut String<MAX_USB_REPLY_LEN>, s: &str) {
    for ch in s.chars() {
        match ch {
            '"' => {
                let _ = out.push_str("\\\"");
            }
            '\\' => {
                let _ = out.push_str("\\\\");
            }
            '\n' => {
                let _ = out.push_str("\\n");
            }
            '\r' => {
                let _ = out.push_str("\\r");
            }
            '\t' => {
                let _ = out.push_str("\\t");
            }
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => {
                let _ = out.push(c);
            }
        }
    }
}

fn send_err(id: u64, code: &str) {
    let mut out = String::<MAX_USB_REPLY_LEN>::new();
    let _ = write!(out, "{{\"id\":{},\"ok\":false,\"error\":\"{}\"}}\n", id, code);
    let _ = USB_OUT_CH.try_send(out);
}

fn parse_hex32(hex: &str, out: &mut [u8; 32]) -> bool {
    if hex.len() != 64 {
        return false;
    }
    let bytes = hex.as_bytes();
    for i in 0..32 {
        let Some(hi) = hex_val(bytes[2 * i]) else {
            return false;
        };
        let Some(lo) = hex_val(bytes[2 * i + 1]) else {
            return false;
        };
        out[i] = (hi << 4) | lo;
    }
    true
}

fn hex_val(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

fn err_str(e: NodeError) -> &'static str {
    match e {
        NodeError::NotProvisioned => "NOT_PROVISIONED",
        NodeError::AlreadyProvisioned => "ALREADY_PROVISIONED",
        NodeError::Locked => "LOCKED",
        NodeError::UnlockFailed => "UNLOCK_FAILED",
        NodeError::VaultWiped => "VAULT_WIPED",
        NodeError::StorageFault => "STORAGE_FAULT",
        NodeError::RadioMustBeOff => "RADIO_MUST_BE_OFF",
        NodeError::RadioUnavailable => "RADIO_UNAVAILABLE",
        NodeError::RadioOff => "RADIO_OFF",
        NodeError::TimeUnset => "TIME_UNSET",
        NodeError::TimeRollback => "TIME_ROLLBACK",
        NodeError::ContactBlocked => "CONTACT_BLOCKED",
        NodeError::ContactNotFound => "CONTACT_NOT_FOUND",
        NodeError::NoFreeContactSlot => "NO_FREE_CONTACT_SLOT",
        NodeError::DuplicateContact => "DUPLICATE_CONTACT",
        NodeError::Busy => "BUSY",
        NodeError::BadRequest => "BAD_REQUEST",
        NodeError::RngFault => "RNG_FAULT",
        NodeError::PairingExpired => "PAIRING_EXPIRED",
        NodeError::NoActivePairing => "NO_ACTIVE_PAIRING",
        NodeError::InvalidPairingRecord => "INVALID_PAIRING_RECORD",
        NodeError::MissingMeshRfKey => "MISSING_MESH_RF_KEY",
    }
}
