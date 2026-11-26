use aegis_crypto::csprng::EntropyPool;
use aegis_node::{
    engine::{LockReason, NodeEngine, NodeEvent, RfMode, TxOutcome, ACK_TIMEOUT_MS},
    NodeError,
};
use aegis_proto::frame::{ModemPreset, FRAME_LEN, MAX_TEXT_LEN};
use aegis_vault::vault::{BufferedVaultStorage, VaultStatus};

fn seeded_rng(seed_byte: u8) -> EntropyPool {
    let mut pool = EntropyPool::new_unseeded();
    let mut seed = [0u8; 32];
    for (i, b) in seed.iter_mut().enumerate() {
        *b = seed_byte.wrapping_add((i as u8).wrapping_mul(29)).wrapping_add(5);
    }
    pool.reseed(&seed).unwrap();
    pool
}

fn pair_nodes(
    a: &mut NodeEngine,
    rng_a: &mut EntropyPool,
    b: &mut NodeEngine,
    rng_b: &mut EntropyPool,
    now_ms: u64,
) -> (u8, u8) {
    let offer = a.pair_offer(rng_a, now_ms).unwrap();
    let (resp, conf_b, sas_b, _fp_b) = b.pair_respond(&offer, rng_b, now_ms).unwrap();
    let (conf_a, sas_a, _fp_a) = a.pair_import_response(&resp, now_ms).unwrap();
    assert_eq!(sas_a, sas_b);
    let (cid_a, _, _) = a.pair_confirm(&conf_b, false, rng_a, now_ms).unwrap();
    let (cid_b, _, _) = b.pair_confirm(&conf_a, false, rng_b, now_ms).unwrap();
    (cid_a, cid_b)
}

#[test]
fn end_to_end_3node_blind_locked_relay_fhss_retry_and_blocking() {
    let mut rng_a = seeded_rng(0x11);
    let mut rng_b = seeded_rng(0x22);
    let mut rng_c = seeded_rng(0x33);

    let now_ms = 10_000u64;
    let unix_s = 1_795_000_000u64;

    let mut a = NodeEngine::new([1; 8], BufferedVaultStorage::new(), true, false, now_ms);
    let mut b = NodeEngine::new([2; 8], BufferedVaultStorage::new(), true, false, now_ms);
    let mut c = NodeEngine::new([3; 8], BufferedVaultStorage::new(), true, false, now_ms);

    a.provision("A", b"1111", None, false, &mut rng_a, now_ms).unwrap();
    b.provision("B", b"2222", None, true, &mut rng_b, now_ms).unwrap();
    c.provision("C", b"3333", None, false, &mut rng_c, now_ms).unwrap();

    // Pairing must fail if radio is ON.
    a.rf_enable(true, now_ms).unwrap();
    assert_eq!(a.pair_offer(&mut rng_a, now_ms), Err(NodeError::RadioMustBeOff));
    a.rf_enable(false, now_ms).unwrap();

    // Pair A <-> C in person with radios OFF (B has ZERO keys for A or C!).
    let (cid_ac, cid_ca) = pair_nodes(&mut a, &mut rng_a, &mut c, &mut rng_c, now_ms);

    // Load shared mesh_rf_key for 50-channel FHSS onto A, B, and C.
    let mesh_key = [0x9Au8; 32];
    a.mesh_rf_key_set(mesh_key, &mut rng_a, now_ms).unwrap();
    b.mesh_rf_key_set(mesh_key, &mut rng_b, now_ms).unwrap();
    c.mesh_rf_key_set(mesh_key, &mut rng_c, now_ms).unwrap();

    a.set_time(unix_s, now_ms).unwrap();
    b.set_time(unix_s, now_ms).unwrap();
    c.set_time(unix_s, now_ms).unwrap();

    a.rf_config_set(Some(5), Some(ModemPreset::Balanced), Some(RfMode::Fhss), None, None, None, &mut rng_a, now_ms).unwrap();
    b.rf_config_set(None, Some(ModemPreset::Balanced), Some(RfMode::Fhss), None, None, None, &mut rng_b, now_ms).unwrap();
    c.rf_config_set(None, Some(ModemPreset::Balanced), Some(RfMode::Fhss), None, None, None, &mut rng_c, now_ms).unwrap();

    a.rf_enable(true, now_ms).unwrap();
    b.rf_enable(true, now_ms).unwrap();
    c.rf_enable(true, now_ms).unwrap();

    // Lock B completely! B still relays blindly with zero unlocked secrets in RAM.
    b.lock(LockReason::Manual);
    assert_eq!(b.status(now_ms).vault_status, VaultStatus::Locked);

    // 1. A sends 154-byte max UTF-8 message to C; A and C are out of range, B relays.
    let msg_bytes = [b'X'; MAX_TEXT_LEN];
    a.send_text(cid_ac, &msg_bytes, &mut rng_a, now_ms).unwrap();
    let pkt = a.pop_tx_packet().unwrap();
    assert_eq!(pkt.frame.len(), FRAME_LEN);
    assert_eq!(pkt.tx_power_dbm, 5);
    assert_eq!(pkt.freq_hz, b.current_freq_hz(now_ms));

    // Only B hears A's packet.
    b.on_rf_frame(&pkt.frame, &mut rng_b, now_ms + 10);
    // Advance past max 300ms relay jitter.
    b.tick(&mut rng_b, now_ms + 350);
    let b_fwd = b.pop_tx_packet().unwrap();
    assert_eq!(b.counters.forwards, 1);

    // C receives B's forwarded packet and produces authenticated ACK.
    c.on_rf_frame(&b_fwd.frame, &mut rng_c, now_ms + 360);
    let mut delivered = false;
    while let Some(ev) = c.pop_event() {
        if let NodeEvent::Received { contact_id, text, .. } = ev {
            assert_eq!(contact_id, cid_ca);
            assert_eq!(text.as_slice(), &msg_bytes);
            delivered = true;
        }
    }
    assert!(delivered);

    // Simulate lost ACK on the way back! Wait 12 s for A to retry identical packet.
    let _lost_ack = c.pop_tx_packet().unwrap();
    let retry_t = now_ms + ACK_TIMEOUT_MS + 100;
    a.tick(&mut rng_a, retry_t);
    let retry_pkt = a.pop_tx_packet().unwrap();
    assert_eq!(retry_pkt.frame, pkt.frame);

    // B's 8 s cache expired by 12.1 s -> B relays the retry!
    b.on_rf_frame(&retry_pkt.frame, &mut rng_b, retry_t + 10);
    b.tick(&mut rng_b, retry_t + 350);
    let b_fwd2 = b.pop_tx_packet().unwrap();

    // C recognizes duplicate ciphertext digest without retaining MK: does NOT re-deliver text,
    // DOES emit fresh authenticated ACK!
    c.on_rf_frame(&b_fwd2.frame, &mut rng_c, retry_t + 360);
    assert!(c.pop_event().is_none(), "duplicate retry must not re-deliver UI text");
    let ack_pkt = c.pop_tx_packet().unwrap();

    // Relay ACK back through B -> A.
    b.on_rf_frame(&ack_pkt.frame, &mut rng_b, retry_t + 370);
    b.tick(&mut rng_b, retry_t + 700);
    let b_ack_fwd = b.pop_tx_packet().unwrap();
    a.on_rf_frame(&b_ack_fwd.frame, &mut rng_a, retry_t + 710);

    assert_eq!(
        a.pop_event(),
        Some(NodeEvent::TxResult {
            contact_id: cid_ac,
            status: TxOutcome::Acknowledged
        })
    );

    // 2. Local blocking cancels send / ignores incoming.
    c.block_contact(cid_ca, true, &mut rng_c, retry_t + 800).unwrap();
    a.send_text(cid_ac, b"blocked check", &mut rng_a, retry_t + 900).unwrap();
    let blocked_pkt = a.pop_tx_packet().unwrap();
    c.on_rf_frame(&blocked_pkt.frame, &mut rng_c, retry_t + 910);
    assert!(c.pop_event().is_none());
    assert!(c.pop_tx_packet().is_none());

    // 3. Idle auto-lock triggers after 900 s of inactivity.
    let idle_t = retry_t + 900_000 + 1_000;
    a.tick(&mut rng_a, idle_t);
    assert_eq!(a.status(idle_t).vault_status, VaultStatus::Locked);
}
