use aegis_crypto::{
    csprng::EntropyPool,
    pairing::{InitiatorPairing, ResponderPairing},
    ratchet::RatchetState,
    SigningKey,
};
use aegis_vault::{
    vault::{
        BufferedVaultStorage, ContactRecord, UnlockOutcome, VaultManager, VaultStatus,
        VaultStorage, KEY_CORE, MAX_RECORD_BYTES,
    },
    VaultError,
};

fn seeded_rng(seed_byte: u8) -> EntropyPool {
    let mut pool = EntropyPool::new_unseeded();
    let mut seed = [0u8; 32];
    for (i, b) in seed.iter_mut().enumerate() {
        *b = seed_byte.wrapping_add((i as u8).wrapping_mul(19)).wrapping_add(7);
    }
    pool.reseed(&seed).unwrap();
    pool
}

fn make_paired_ratchet(rng_a: &mut EntropyPool, rng_b: &mut EntropyPool) -> RatchetState {
    let mut sk_a = [0u8; 32];
    let mut sk_b = [0u8; 32];
    rng_a.fill_bytes_checked(&mut sk_a).unwrap();
    rng_b.fill_bytes_checked(&mut sk_b).unwrap();
    let signing_a = SigningKey::from_bytes(&sk_a);
    let signing_b = SigningKey::from_bytes(&sk_b);

    let (mut init, offer) = InitiatorPairing::start(&signing_a, rng_a).unwrap();
    let (_resp, resp_msg, confirm_b, _, _) =
        ResponderPairing::respond(&signing_b, &offer, rng_b).unwrap();
    let (_confirm_a, _, _) = init.process_response(&resp_msg).unwrap();
    let out_a = init.finish(&confirm_b).unwrap();
    RatchetState::from_pairing(&out_a).unwrap()
}

#[test]
fn vault_provision_unlock_lock_and_contact_persistence() {
    let mut rng = seeded_rng(0x10);
    let mut rng_b = seeded_rng(0x20);
    let mut storage = BufferedVaultStorage::new();
    let uid = [1, 2, 3, 4, 5, 6, 7, 8];

    let mut mgr = VaultManager::load_from_storage(uid, &mut storage);
    assert_eq!(mgr.status(), VaultStatus::Unprovisioned);

    mgr.provision("NodeA", b"246810", Some(b"911911"), true, &mut storage, &mut rng)
        .unwrap();
    assert_eq!(mgr.status(), VaultStatus::Unlocked);
    assert!(storage.has_pending());
    let _ = storage.take_pending();

    // Add a paired contact and save encrypted slot.
    let ratchet = make_paired_ratchet(&mut rng, &mut rng_b);
    mgr.unlocked_mut().unwrap().contacts[0] = Some(ContactRecord {
        contact_id: 1,
        peer_ed25519_pub: [0xAB; 32],
        blocked: false,
        ratchet,
    });
    mgr.save_contact(0, &mut storage, &mut rng).unwrap();

    // Verify ciphertext in storage does not contain plaintext label "NodeA".
    let mut raw_core = [0u8; MAX_RECORD_BYTES];
    let core_len = storage.load_key(KEY_CORE, &mut raw_core).unwrap().unwrap();
    assert!(!raw_core[..core_len].windows(5).any(|w| w == b"NodeA"));

    // Lock clears RAM state; cold reload starts Locked.
    mgr.lock();
    assert_eq!(mgr.status(), VaultStatus::Locked);

    let mut mgr2 = VaultManager::load_from_storage(uid, &mut storage);
    assert_eq!(mgr2.status(), VaultStatus::Locked);
    assert_eq!(
        mgr2.unlock(b"246810", &mut storage, &mut rng).unwrap(),
        UnlockOutcome::Unlocked { contacts_count: 1 }
    );
    assert_eq!(mgr2.unlocked().unwrap().core.label.as_str(), "NodeA");
}

#[test]
fn brute_force_wrong_pin_auto_wipes_at_threshold() {
    let mut rng = seeded_rng(0x30);
    let mut storage = BufferedVaultStorage::new();
    let uid = [7; 8];
    let mut mgr = VaultManager::load_from_storage(uid, &mut storage);
    mgr.provision("NodeB", b"135790", None, false, &mut storage, &mut rng)
        .unwrap();
    mgr.lock();

    for attempt in 1..=4 {
        assert_eq!(
            mgr.unlock(b"000000", &mut storage, &mut rng),
            Err(VaultError::UnlockFailed)
        );
        assert_eq!(mgr.meta().unwrap().failed_unlock_count, attempt);
    }

    // 5th wrong PIN wipes everything.
    assert_eq!(
        mgr.unlock(b"000000", &mut storage, &mut rng),
        Err(VaultError::VaultWiped)
    );
    assert_eq!(mgr.status(), VaultStatus::Unprovisioned);
    assert!(storage.load_key(KEY_CORE, &mut [0u8; MAX_RECORD_BYTES]).unwrap().is_none());
}

#[test]
fn silent_duress_pin_wipes_real_vault_and_returns_empty_decoy() {
    let mut rng = seeded_rng(0x40);
    let mut rng_b = seeded_rng(0x50);
    let mut storage = BufferedVaultStorage::new();
    let uid = [9; 8];

    let mut mgr = VaultManager::load_from_storage(uid, &mut storage);
    mgr.provision("RealA", b"112233", Some(b"998877"), true, &mut storage, &mut rng)
        .unwrap();
    let ratchet = make_paired_ratchet(&mut rng, &mut rng_b);
    mgr.unlocked_mut().unwrap().contacts[0] = Some(ContactRecord {
        contact_id: 1,
        peer_ed25519_pub: [0xCD; 32],
        blocked: false,
        ratchet,
    });
    mgr.save_contact(0, &mut storage, &mut rng).unwrap();
    mgr.lock();

    // Entering duress PIN succeeds cleanly with 0 contacts and erases real vault!
    let res = mgr.unlock(b"998877", &mut storage, &mut rng).unwrap();
    assert_eq!(res, UnlockOutcome::Unlocked { contacts_count: 0 });
    assert_eq!(mgr.unlocked().unwrap().core.label.as_str(), "NODE");
    mgr.lock();

    // Real PIN now fails against the wiped decoy vault.
    assert_eq!(
        mgr.unlock(b"112233", &mut storage, &mut rng),
        Err(VaultError::UnlockFailed)
    );
}
