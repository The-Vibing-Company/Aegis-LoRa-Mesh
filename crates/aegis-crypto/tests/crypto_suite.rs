use aegis_crypto::{
    csprng::EntropyPool,
    kdf::{derive_duress_verifier, derive_vault_kek},
    pairing::{InitiatorPairing, PairingConfirm, PairingOffer, PairingResponse, ResponderPairing},
    ratchet::RatchetState,
    CryptoError,
};
use ed25519_dalek::SigningKey;
use rand_core::RngCore;

fn seeded_rng(seed_byte: u8) -> EntropyPool {
    let mut pool = EntropyPool::new_unseeded();
    let mut seed = [0u8; 32];
    for (i, b) in seed.iter_mut().enumerate() {
        *b = seed_byte.wrapping_add((i as u8).wrapping_mul(17)).wrapping_add(1);
    }
    pool.reseed(&seed).unwrap();
    pool
}

fn make_signing_key(rng: &mut EntropyPool) -> SigningKey {
    let mut sk = [0u8; 32];
    rng.fill_bytes(&mut sk);
    SigningKey::from_bytes(&sk)
}

#[test]
fn hybrid_pq_pairing_ceremony_and_tamper_rejection() {
    let mut rng_a = seeded_rng(0x11);
    let mut rng_b = seeded_rng(0x22);
    let sk_a = make_signing_key(&mut rng_a);
    let sk_b = make_signing_key(&mut rng_b);

    let (mut init_a, offer_a) = InitiatorPairing::start(&sk_a, &mut rng_a).unwrap();
    let offer_str = offer_a.to_aegis_string().unwrap();
    let offer_parsed = PairingOffer::from_aegis_string(&offer_str).unwrap();
    assert_eq!(offer_a, offer_parsed);

    let (mut resp_b, resp_b_msg, confirm_b, sas_b, fp_b) =
        ResponderPairing::respond(&sk_b, &offer_parsed, &mut rng_b).unwrap();
    let resp_str = resp_b_msg.to_aegis_string().unwrap();
    let resp_parsed = PairingResponse::from_aegis_string(&resp_str).unwrap();

    // Tampered signature must fail.
    let mut bad_resp = resp_parsed.clone();
    bad_resp.sig[0] ^= 0x01;
    assert_eq!(
        init_a.process_response(&bad_resp).err(),
        Some(CryptoError::InvalidSignature)
    );

    // Valid response produces identical 6-word SAS & transcript fingerprint.
    let (confirm_a, sas_a, fp_a) = init_a.process_response(&resp_parsed).unwrap();
    assert_eq!(sas_a, sas_b);
    assert_eq!(fp_a, fp_b);

    // Tampered confirmation MAC must fail.
    let confirm_b_str = confirm_b.to_aegis_string().unwrap();
    let mut bad_confirm_b = PairingConfirm::from_aegis_string(&confirm_b_str).unwrap();
    bad_confirm_b.mac[5] ^= 0x80;
    assert_eq!(
        init_a.finish(&bad_confirm_b).err(),
        Some(CryptoError::InvalidMac)
    );

    // Self-confirmation (wrong role) must fail.
    assert_eq!(
        init_a.finish(&confirm_a).err(),
        Some(CryptoError::InvalidMac)
    );

    // Valid bilateral confirmation activates matching hybrid PQ roots.
    let confirm_b_ok = PairingConfirm::from_aegis_string(&confirm_b_str).unwrap();
    let out_a = init_a.finish(&confirm_b_ok).unwrap();
    let confirm_a_str = confirm_a.to_aegis_string().unwrap();
    let confirm_a_ok = PairingConfirm::from_aegis_string(&confirm_a_str).unwrap();
    let out_b = resp_b.finish(&confirm_a_ok).unwrap();

    assert_eq!(out_a.root_key_0, out_b.root_key_0);
    assert_eq!(out_a.hk_send, out_b.hk_recv);
    assert_eq!(out_a.hk_recv, out_b.hk_send);
}

#[test]
fn double_ratchet_100_turns_out_of_order_and_forward_secrecy() {
    let mut rng_a = seeded_rng(0x33);
    let mut rng_b = seeded_rng(0x44);
    let sk_a = make_signing_key(&mut rng_a);
    let sk_b = make_signing_key(&mut rng_b);

    let (mut init_a, offer_a) = InitiatorPairing::start(&sk_a, &mut rng_a).unwrap();
    let (mut resp_b, resp_msg, confirm_b, _, _) =
        ResponderPairing::respond(&sk_b, &offer_a, &mut rng_b).unwrap();
    let (confirm_a, _, _) = init_a.process_response(&resp_msg).unwrap();
    let out_a = init_a.finish(&confirm_b).unwrap();
    let out_b = resp_b.finish(&confirm_a).unwrap();

    let mut alice = RatchetState::from_pairing(&out_a).unwrap();
    let mut bob = RatchetState::from_pairing(&out_b).unwrap();

    // 1. Out-of-order delivery across 5 messages from Alice to Bob (deliver #4 first, then #0..#3).
    let mut plans = Vec::new();
    for _ in 0..5 {
        plans.push(alice.ratchet_encrypt_step(&mut rng_a).unwrap());
    }
    let p4 = &plans[4];
    let dec4 = bob.match_routing_tag(&p4.routing_tag).unwrap().unwrap();
    let mk4 = bob
        .derive_incoming_mk(&dec4, &p4.dh_pub, p4.pn, p4.n)
        .unwrap();
    assert_eq!(mk4.0, p4.mk.0);
    bob.commit_incoming(&dec4, &p4.dh_pub, p4.pn, p4.n).unwrap();

    // Now deliver skipped #0..#3 out of order.
    for idx in [2usize, 0, 3, 1] {
        let p = &plans[idx];
        let dec = bob.match_routing_tag(&p.routing_tag).unwrap().unwrap();
        let mk = bob.derive_incoming_mk(&dec, &p.dh_pub, p.pn, p.n).unwrap();
        assert_eq!(mk.0, p.mk.0);
        bob.commit_incoming(&dec, &p.dh_pub, p.pn, p.n).unwrap();
        // Replaying the same routing tag must now fail (forward secrecy: key destroyed!).
        assert!(bob.match_routing_tag(&p.routing_tag).unwrap().is_none());
    }

    // 2. 100-message alternating DH ratchet ping-pong.
    for turn in 0..100 {
        if turn % 2 == 0 {
            let p = alice.ratchet_encrypt_step(&mut rng_a).unwrap();
            let dec = bob.match_routing_tag(&p.routing_tag).unwrap().unwrap();
            let mk = bob.derive_incoming_mk(&dec, &p.dh_pub, p.pn, p.n).unwrap();
            assert_eq!(mk.0, p.mk.0);
            bob.commit_incoming(&dec, &p.dh_pub, p.pn, p.n).unwrap();
        } else {
            let p = bob.ratchet_encrypt_step(&mut rng_b).unwrap();
            let dec = alice.match_routing_tag(&p.routing_tag).unwrap().unwrap();
            let mk = alice
                .derive_incoming_mk(&dec, &p.dh_pub, p.pn, p.n)
                .unwrap();
            assert_eq!(mk.0, p.mk.0);
            alice.commit_incoming(&dec, &p.dh_pub, p.pn, p.n).unwrap();
        }
    }

    // 3. Round-trip serialization preserves exact state.
    let ser = alice.to_bytes();
    let mut alice_restored = RatchetState::from_bytes(&ser).unwrap();
    let p_after = alice_restored.ratchet_encrypt_step(&mut rng_a).unwrap();
    let dec_after = bob.match_routing_tag(&p_after.routing_tag).unwrap().unwrap();
    let mk_after = bob
        .derive_incoming_mk(&dec_after, &p_after.dh_pub, p_after.pn, p_after.n)
        .unwrap();
    assert_eq!(mk_after.0, p_after.mk.0);
}

#[test]
fn argon2id_vault_kek_and_duress_separation() {
    let salt = [0x5Au8; 32];
    let uid_a = [1, 2, 3, 4, 5, 6, 7, 8];
    let uid_b = [9, 2, 3, 4, 5, 6, 7, 8];

    let kek1 = derive_vault_kek(b"123456", &salt, &uid_a).unwrap();
    let kek2 = derive_vault_kek(b"123456", &salt, &uid_a).unwrap();
    let kek_other_chip = derive_vault_kek(b"123456", &salt, &uid_b).unwrap();
    let duress = derive_duress_verifier(b"999999", &salt, &uid_a).unwrap();

    assert_eq!(kek1, kek2);
    assert_ne!(kek1, kek_other_chip);
    assert_ne!(kek1, duress);
}
