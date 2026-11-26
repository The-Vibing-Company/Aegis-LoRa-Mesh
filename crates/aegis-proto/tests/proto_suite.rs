use aegis_crypto::csprng::EntropyPool;
use aegis_proto::{
    fhss::{
        can_tx_in_slot, channel_for_slot, ms_until_next_slot, slot_for_unix_ms,
        FHSS_BASE_FREQ_HZ, FHSS_CHANNEL_STEP_HZ, FHSS_NUM_CHANNELS, FHSS_SLOT_MS,
    },
    frame::{
        build_cover_chaff_frame, crc16_ccitt_false, decrement_hop_and_recompute_crc, open_body,
        open_header, seal_frame, validate_outer_frame, MessageBody, FRAME_LEN, MAX_TEXT_LEN,
        OFF_CRC16, OFF_HOP_BUDGET,
    },
    relay::{RelayEngine, RelayObservation, RELAY_CACHE_TTL_MS},
    ProtoError,
};
use heapless::Vec;

fn seeded_rng(seed_byte: u8) -> EntropyPool {
    let mut pool = EntropyPool::new_unseeded();
    let mut seed = [0u8; 32];
    for (i, b) in seed.iter_mut().enumerate() {
        *b = seed_byte.wrapping_add((i as u8).wrapping_mul(31)).wrapping_add(3);
    }
    pool.reseed(&seed).unwrap();
    pool
}

#[test]
fn crc16_standard_vector_and_constant_248_byte_frames() {
    assert_eq!(crc16_ccitt_false(b"123456789"), 0x29B1);

    let mut rng = seeded_rng(0x55);
    let hk = [0x11u8; 32];
    let mk = [0x22u8; 32];
    let dh_pub = [0x33u8; 32];
    let tag = [1, 2, 3, 4, 5, 6, 7, 8];
    let dedup = [9, 10, 11, 12];

    let mut short_txt = Vec::<u8, MAX_TEXT_LEN>::new();
    short_txt.extend_from_slice(b"A").unwrap();
    let f_short = seal_frame(
        tag,
        dedup,
        1,
        &hk,
        &mk,
        dh_pub,
        0,
        7,
        490_000,
        &MessageBody::TextData(short_txt),
        &mut rng,
    )
    .unwrap();

    let mut max_txt = Vec::<u8, MAX_TEXT_LEN>::new();
    max_txt.extend_from_slice(&[b'Z'; MAX_TEXT_LEN]).unwrap();
    let f_max = seal_frame(
        tag,
        dedup,
        2,
        &hk,
        &mk,
        dh_pub,
        0,
        8,
        490_000,
        &MessageBody::TextData(max_txt),
        &mut rng,
    )
    .unwrap();

    let f_ack = seal_frame(
        tag,
        dedup,
        1,
        &hk,
        &mk,
        dh_pub,
        0,
        9,
        490_000,
        &MessageBody::AuthAck {
            acked_tag: [0xAA; 8],
            acked_dedup: [0xBB; 4],
            acked_n: 42,
        },
        &mut rng,
    )
    .unwrap();

    let f_chaff = build_cover_chaff_frame(&mut rng).unwrap();

    assert_eq!(f_short.len(), FRAME_LEN);
    assert_eq!(f_max.len(), FRAME_LEN);
    assert_eq!(f_ack.len(), FRAME_LEN);
    assert_eq!(f_chaff.len(), FRAME_LEN);
    assert_eq!(f_chaff[OFF_HOP_BUDGET], 0);
    assert!(validate_outer_frame(&f_chaff).is_ok());

    // Decrypt ACK and verify round-trip.
    let validated = validate_outer_frame(&f_ack).unwrap();
    let (hdr, htag) = open_header(validated, &hk, 9).unwrap();
    assert_eq!(hdr.epoch, 490_000);
    let body = open_body(validated, &mk, 9, &htag).unwrap();
    assert_eq!(
        body,
        MessageBody::AuthAck {
            acked_tag: [0xAA; 8],
            acked_dedup: [0xBB; 4],
            acked_n: 42
        }
    );
}

#[test]
fn immutable_bit_flip_fails_aead_while_hop_decrement_succeeds() {
    let mut rng = seeded_rng(0x77);
    let hk = [0x44u8; 32];
    let mk = [0x55u8; 32];
    let dh_pub = [0x66u8; 32];
    let tag = [7; 8];
    let dedup = [8; 4];

    let mut text = Vec::<u8, MAX_TEXT_LEN>::new();
    text.extend_from_slice(b"immutable check").unwrap();
    let mut frame = seal_frame(
        tag,
        dedup,
        1,
        &hk,
        &mk,
        dh_pub,
        1,
        3,
        1234,
        &MessageBody::TextData(text.clone()),
        &mut rng,
    )
    .unwrap();

    // Valid hop decrement by blind relay preserves decryptability.
    decrement_hop_and_recompute_crc(&mut frame).unwrap();
    assert_eq!(frame[OFF_HOP_BUDGET], 0);
    let (hdr, htag) = open_header(&frame, &hk, 3).unwrap();
    assert_eq!(hdr.pn, 1);
    let body = open_body(&frame, &mk, 3, &htag).unwrap();
    assert_eq!(body, MessageBody::TextData(text));

    // Flipping any immutable byte and recomputing CRC must fail AEAD.
    for idx in 0..OFF_CRC16 {
        if idx == OFF_HOP_BUDGET || idx == 13 {
            continue;
        }
        let mut tampered = frame;
        tampered[idx] ^= 0x01;
        let crc = crc16_ccitt_false(&tampered[..OFF_CRC16]);
        tampered[OFF_CRC16..].copy_from_slice(&crc.to_be_bytes());
        let ok = open_header(&tampered, &hk, 3).and_then(|(_, ht)| open_body(&tampered, &mk, 3, &ht));
        assert!(ok.is_err(), "tampering byte {idx} was not rejected");
    }

    // Wrong length or bad CRC rejected structurally.
    assert_eq!(validate_outer_frame(&frame[..200]), Err(ProtoError::InvalidLength));
    let mut bad_crc = frame;
    bad_crc[OFF_CRC16] ^= 0xFF;
    assert_eq!(validate_outer_frame(&bad_crc), Err(ProtoError::InvalidCrc));
}

#[test]
fn relay_dedup_cache_ttl_lower_hop_cancel_and_chaff_drop() {
    let mut rng = seeded_rng(0x88);
    let mut relay = RelayEngine::new();

    let chaff = build_cover_chaff_frame(&mut rng).unwrap();
    // Chaff has hop_budget = 0 -> never forwarded.
    assert_eq!(
        relay.observe_for_relay(&chaff, 1000, &mut rng),
        RelayObservation::NoHopsRemaining
    );

    // Distinct real frame with hop_budget = 1 -> scheduled between 1100..=1300 ms.
    let mut frame = build_cover_chaff_frame(&mut rng).unwrap();
    frame[OFF_HOP_BUDGET] = 1;
    let crc = crc16_ccitt_false(&frame[..OFF_CRC16]);
    frame[OFF_CRC16..].copy_from_slice(&crc.to_be_bytes());

    let obs = relay.observe_for_relay(&frame, 1000, &mut rng);
    match obs {
        RelayObservation::ScheduledForward { forward_at_ms } => {
            assert!((1100..=1300).contains(&forward_at_ms));
        }
        other => panic!("unexpected obs: {other:?}"),
    }

    // Duplicate at same hop does NOT cancel pending forward.
    assert_eq!(
        relay.observe_for_relay(&frame, 1050, &mut rng),
        RelayObservation::DuplicateSameOrHigherHop
    );
    assert!(relay.next_forward_deadline_ms().is_some());

    // Duplicate with LOWER hop proves another relay forwarded it -> cancels pending.
    let mut lower = frame;
    decrement_hop_and_recompute_crc(&mut lower).unwrap();
    assert_eq!(
        relay.observe_for_relay(&lower, 1080, &mut rng),
        RelayObservation::DuplicateLowerHopCanceledPending
    );
    assert!(relay.next_forward_deadline_ms().is_none());

    // Retry after 12 s (> 8 s TTL) is accepted again for forwarding!
    let obs_retry = relay.observe_for_relay(&frame, 1000 + RELAY_CACHE_TTL_MS + 4000, &mut rng);
    assert!(matches!(obs_retry, RelayObservation::ScheduledForward { .. }));
}

#[test]
fn fhss_50_channel_schedule_determinism_and_guard() {
    let key_a = [0xAAu8; 32];
    let key_b = [0xABu8; 32];
    for slot in 0..200u64 {
        let (ch, freq) = channel_for_slot(&key_a, slot);
        assert!(ch < FHSS_NUM_CHANNELS);
        assert_eq!(freq, FHSS_BASE_FREQ_HZ + (ch as u32) * FHSS_CHANNEL_STEP_HZ);
        assert!((902_500_000..=927_000_000).contains(&freq));
    }
    assert_eq!(channel_for_slot(&key_a, 42), channel_for_slot(&key_a, 42));
    assert_ne!(channel_for_slot(&key_a, 42), channel_for_slot(&key_b, 42));

    assert_eq!(slot_for_unix_ms(4_000), 2);
    assert!(can_tx_in_slot(4_000));
    assert!(can_tx_in_slot(5_850));
    assert!(!can_tx_in_slot(5_851));
    assert_eq!(ms_until_next_slot(5_850), FHSS_SLOT_MS - 1850);
}
