use ed25519_dalek::{Signature, Signer, SigningKey, VerifyingKey};
use heapless::{String, Vec};
use ml_kem::{
    kem::{Decapsulate, DecapsulationKey, Encapsulate, EncapsulationKey},
    Ciphertext, EncodedSizeUser, KemCore, MlKem768, MlKem768Params,
};
use sha2::{Digest, Sha256};
use x25519_dalek::{PublicKey as X25519PublicKey, StaticSecret as X25519Secret};
use zeroize::{Zeroize, ZeroizeOnDrop};

use crate::{
    csprng::EntropyPool,
    kdf::{ct_eq, hkdf_sha256, hmac_sha256_chunks},
    CryptoError,
};

pub const PAIRING_VERSION: u8 = 2;
pub const RECORD_OFFER: u8 = 0x01;
pub const RECORD_RESPONSE: u8 = 0x02;
pub const RECORD_CONFIRM: u8 = 0x03;

pub const MLKEM_EK_LEN: usize = 1184;
pub const MLKEM_CT_LEN: usize = 1088;
pub const OFFER_LEN: usize = 2 + 32 + 32 + MLKEM_EK_LEN + 32; // 1282
pub const RESPONSE_CORE_LEN: usize = 2 + 32 + 32 + MLKEM_CT_LEN + 32; // 1186
pub const RESPONSE_LEN: usize = RESPONSE_CORE_LEN + 64; // 1250
pub const CONFIRM_LEN: usize = 2 + 32 + 1 + 32; // 67

pub const AEGIS_PREFIX: &str = "AEGIS1:";
/// Max unpadded base64url length for 1282-byte Offer = ceil(1282 * 4 / 3) = 1710 + 7 prefix = 1717
pub const MAX_AEGIS_TEXT_LEN: usize = 1792;

/// 256-word unambiguous phonetic wordlist for 6-word spoken SAS verification (48 bits).
const SAS_WORDS: [&str; 256] = [
    "acorn", "adobe", "agate", "alder", "amber", "anchor", "anise", "anvil",
    "apron", "arbor", "arrow", "aspen", "atlas", "audio", "augur", "azure",
    "bacon", "badge", "balsa", "bamboo", "banjo", "barge", "basil", "basin",
    "beacon", "beech", "berry", "bevel", "birch", "bison", "blade", "blaze",
    "bloom", "bluff", "board", "boulder", "brace", "braid", "brass", "breeze",
    "brick", "briar", "brine", "brook", "brush", "bugle", "cabin", "cable",
    "cairn", "camel", "canal", "canoe", "canyon", "caper", "cargo", "carve",
    "cedar", "chalk", "champ", "chart", "chase", "chest", "chime", "chord",
    "cider", "cinder", "citron", "civic", "clamp", "clasp", "clear", "cliff",
    "cloak", "clock", "cloud", "clover", "coach", "coast", "cobra", "cobalt",
    "comet", "coral", "cornet", "cough", "covey", "craft", "crane", "crate",
    "creek", "crest", "crisp", "crown", "crypt", "cubic", "curry", "curve",
    "cycle", "cypress", "dagger", "daisy", "dance", "datum", "dawn", "delta",
    "depot", "derby", "desert", "dial", "diode", "disco", "diver", "dock",
    "dolphin", "domain", "donor", "draft", "drake", "drift", "drill", "drone",
    "druid", "dune", "duvet", "eagle", "earth", "easel", "ebony", "echo",
    "eddy", "elder", "ember", "emerald", "enamel", "epoch", "equal", "equip",
    "ermine", "etch", "event", "ever", "exile", "fable", "facet", "falcon",
    "farad", "feast", "fern", "ferry", "fiber", "field", "finch", "fjord",
    "flame", "flank", "flare", "flask", "flint", "float", "flock", "flora",
    "flute", "focus", "forge", "fort", "fossil", "foster", "fountain", "frame",
    "frost", "fudge", "fuel", "funnel", "fusion", "gable", "gale", "galley",
    "gamma", "garden", "garnet", "gauge", "gavel", "gazebo", "gecko", "geyser",
    "giant", "ginger", "glade", "glass", "gleam", "glide", "globe", "gloom",
    "glove", "gnome", "gold", "gorge", "grain", "grand", "granite", "grape",
    "graph", "gravel", "green", "grid", "grit", "grove", "guard", "guide",
    "guild", "gully", "gusto", "habit", "halo", "harbor", "harp", "haven",
    "hawk", "hazel", "hearth", "heath", "helix", "helm", "heron", "hickory",
    "hill", "hinge", "hobby", "hollow", "holly", "honey", "horizon", "horn",
    "hound", "hover", "humble", "humor", "huron", "husky", "hydra", "hyena",
    "iceberg", "icicle", "ideal", "igloo", "image", "impala", "index", "indigo",
    "infix", "ingot", "inlet", "inner", "input", "iron", "island", "ivory",
];

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PairingOffer {
    pub ed25519_pub: [u8; 32],
    pub x25519_pub: [u8; 32],
    pub mlkem_ek: [u8; MLKEM_EK_LEN],
    pub nonce: [u8; 32],
}

impl PairingOffer {
    pub fn to_bytes(&self) -> [u8; OFFER_LEN] {
        let mut out = [0u8; OFFER_LEN];
        out[0] = RECORD_OFFER;
        out[1] = PAIRING_VERSION;
        out[2..34].copy_from_slice(&self.ed25519_pub);
        out[34..66].copy_from_slice(&self.x25519_pub);
        out[66..66 + MLKEM_EK_LEN].copy_from_slice(&self.mlkem_ek);
        out[66 + MLKEM_EK_LEN..].copy_from_slice(&self.nonce);
        out
    }

    pub fn from_bytes(raw: &[u8]) -> Result<Self, CryptoError> {
        if raw.len() != OFFER_LEN {
            return Err(CryptoError::InvalidFormat);
        }
        if raw[0] != RECORD_OFFER {
            return Err(CryptoError::InvalidFormat);
        }
        if raw[1] != PAIRING_VERSION {
            return Err(CryptoError::InvalidVersion);
        }
        let mut ed25519_pub = [0u8; 32];
        let mut x25519_pub = [0u8; 32];
        let mut mlkem_ek = [0u8; MLKEM_EK_LEN];
        let mut nonce = [0u8; 32];
        ed25519_pub.copy_from_slice(&raw[2..34]);
        x25519_pub.copy_from_slice(&raw[34..66]);
        mlkem_ek.copy_from_slice(&raw[66..66 + MLKEM_EK_LEN]);
        nonce.copy_from_slice(&raw[66 + MLKEM_EK_LEN..]);
        VerifyingKey::from_bytes(&ed25519_pub).map_err(|_| CryptoError::InvalidKey)?;
        Ok(Self {
            ed25519_pub,
            x25519_pub,
            mlkem_ek,
            nonce,
        })
    }

    pub fn to_aegis_string(&self) -> Result<String<MAX_AEGIS_TEXT_LEN>, CryptoError> {
        encode_aegis1(&self.to_bytes())
    }

    pub fn from_aegis_string(s: &str) -> Result<Self, CryptoError> {
        let raw = decode_aegis1::<OFFER_LEN>(s)?;
        Self::from_bytes(&raw)
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PairingResponse {
    pub ed25519_pub: [u8; 32],
    pub x25519_pub: [u8; 32],
    pub mlkem_ct: [u8; MLKEM_CT_LEN],
    pub nonce: [u8; 32],
    pub sig: [u8; 64],
}

impl PairingResponse {
    pub fn core_bytes(&self) -> [u8; RESPONSE_CORE_LEN] {
        let mut out = [0u8; RESPONSE_CORE_LEN];
        out[0] = RECORD_RESPONSE;
        out[1] = PAIRING_VERSION;
        out[2..34].copy_from_slice(&self.ed25519_pub);
        out[34..66].copy_from_slice(&self.x25519_pub);
        out[66..66 + MLKEM_CT_LEN].copy_from_slice(&self.mlkem_ct);
        out[66 + MLKEM_CT_LEN..].copy_from_slice(&self.nonce);
        out
    }

    pub fn to_bytes(&self) -> [u8; RESPONSE_LEN] {
        let mut out = [0u8; RESPONSE_LEN];
        out[..RESPONSE_CORE_LEN].copy_from_slice(&self.core_bytes());
        out[RESPONSE_CORE_LEN..].copy_from_slice(&self.sig);
        out
    }

    pub fn from_bytes(raw: &[u8]) -> Result<Self, CryptoError> {
        if raw.len() != RESPONSE_LEN {
            return Err(CryptoError::InvalidFormat);
        }
        if raw[0] != RECORD_RESPONSE {
            return Err(CryptoError::InvalidFormat);
        }
        if raw[1] != PAIRING_VERSION {
            return Err(CryptoError::InvalidVersion);
        }
        let mut ed25519_pub = [0u8; 32];
        let mut x25519_pub = [0u8; 32];
        let mut mlkem_ct = [0u8; MLKEM_CT_LEN];
        let mut nonce = [0u8; 32];
        let mut sig = [0u8; 64];
        ed25519_pub.copy_from_slice(&raw[2..34]);
        x25519_pub.copy_from_slice(&raw[34..66]);
        mlkem_ct.copy_from_slice(&raw[66..66 + MLKEM_CT_LEN]);
        nonce.copy_from_slice(&raw[66 + MLKEM_CT_LEN..RESPONSE_CORE_LEN]);
        sig.copy_from_slice(&raw[RESPONSE_CORE_LEN..]);
        VerifyingKey::from_bytes(&ed25519_pub).map_err(|_| CryptoError::InvalidKey)?;
        Ok(Self {
            ed25519_pub,
            x25519_pub,
            mlkem_ct,
            nonce,
            sig,
        })
    }

    pub fn to_aegis_string(&self) -> Result<String<MAX_AEGIS_TEXT_LEN>, CryptoError> {
        encode_aegis1(&self.to_bytes())
    }

    pub fn from_aegis_string(s: &str) -> Result<Self, CryptoError> {
        let raw = decode_aegis1::<RESPONSE_LEN>(s)?;
        Self::from_bytes(&raw)
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PairingConfirm {
    pub transcript: [u8; 32],
    pub role: u8,
    pub mac: [u8; 32],
}

impl PairingConfirm {
    pub fn to_bytes(&self) -> [u8; CONFIRM_LEN] {
        let mut out = [0u8; CONFIRM_LEN];
        out[0] = RECORD_CONFIRM;
        out[1] = PAIRING_VERSION;
        out[2..34].copy_from_slice(&self.transcript);
        out[34] = self.role;
        out[35..67].copy_from_slice(&self.mac);
        out
    }

    pub fn from_bytes(raw: &[u8]) -> Result<Self, CryptoError> {
        if raw.len() != CONFIRM_LEN {
            return Err(CryptoError::InvalidFormat);
        }
        if raw[0] != RECORD_CONFIRM {
            return Err(CryptoError::InvalidFormat);
        }
        if raw[1] != PAIRING_VERSION {
            return Err(CryptoError::InvalidVersion);
        }
        if raw[34] > 1 {
            return Err(CryptoError::InvalidFormat);
        }
        let mut transcript = [0u8; 32];
        let mut mac = [0u8; 32];
        transcript.copy_from_slice(&raw[2..34]);
        mac.copy_from_slice(&raw[35..67]);
        Ok(Self {
            transcript,
            role: raw[34],
            mac,
        })
    }

    pub fn to_aegis_string(&self) -> Result<String<MAX_AEGIS_TEXT_LEN>, CryptoError> {
        encode_aegis1(&self.to_bytes())
    }

    pub fn from_aegis_string(s: &str) -> Result<Self, CryptoError> {
        let raw = decode_aegis1::<CONFIRM_LEN>(s)?;
        Self::from_bytes(&raw)
    }
}

/// Outputs of a verified hybrid ML-KEM-768 + X25519 + Ed25519 pairing ceremony.
#[derive(Clone, Zeroize, ZeroizeOnDrop)]
pub struct PairingOutcome {
    pub peer_ed25519_pub: [u8; 32],
    pub transcript: [u8; 32],
    pub root_key_0: [u8; 32],
    pub hk_send: [u8; 32],
    pub hk_recv: [u8; 32],
    pub nhk_send: [u8; 32],
    pub nhk_recv: [u8; 32],
    pub initial_dh_priv: [u8; 32],
    pub initial_dh_remote: [u8; 32],
    pub is_initiator: bool,
    #[zeroize(skip)]
    pub sas_words: [&'static str; 6],
}

impl PairingOutcome {
    /// Returns the first 16 hex characters of the transcript hash.
    pub fn fingerprint_hex(&self) -> String<16> {
        bytes_to_hex16(&self.transcript)
    }
}

/// Initiator state (generates Offer, awaits Response + Confirm).
#[derive(ZeroizeOnDrop)]
pub struct InitiatorPairing {
    offer: PairingOfferBytes,
    x25519_priv: [u8; 32],
    mlkem_dk: DecapsulationKey<MlKem768Params>,
    confirm_key: [u8; 32],
    local_confirm: Option<ConfirmBytes>,
    pending_outcome: Option<PairingOutcome>,
}

#[derive(Zeroize, ZeroizeOnDrop)]
struct PairingOfferBytes([u8; OFFER_LEN]);

#[derive(Zeroize, ZeroizeOnDrop)]
struct ConfirmBytes([u8; CONFIRM_LEN]);

impl InitiatorPairing {
    pub fn start(
        signing_key: &SigningKey,
        rng: &mut EntropyPool,
    ) -> Result<(Self, PairingOffer), CryptoError> {
        if !rng.is_ready() {
            return Err(CryptoError::RngNotSeeded);
        }
        let mut x_priv = [0u8; 32];
        let mut nonce = [0u8; 32];
        rng.fill_bytes_checked(&mut x_priv)?;
        rng.fill_bytes_checked(&mut nonce)?;

        let x_secret = X25519Secret::from(x_priv);
        let x_pub = X25519PublicKey::from(&x_secret);

        let (mlkem_dk, mlkem_ek) = MlKem768::generate(rng);
        let ek_encoded = mlkem_ek.as_bytes();
        let mut ek_bytes = [0u8; MLKEM_EK_LEN];
        ek_bytes.copy_from_slice(ek_encoded.as_slice());

        let offer = PairingOffer {
            ed25519_pub: signing_key.verifying_key().to_bytes(),
            x25519_pub: x_pub.to_bytes(),
            mlkem_ek: ek_bytes,
            nonce,
        };
        let offer_raw = offer.to_bytes();

        Ok((
            Self {
                offer: PairingOfferBytes(offer_raw),
                x25519_priv: x_priv,
                mlkem_dk,
                confirm_key: [0u8; 32],
                local_confirm: None,
                pending_outcome: None,
            },
            offer,
        ))
    }

    pub fn offer(&self) -> Result<PairingOffer, CryptoError> {
        PairingOffer::from_bytes(&self.offer.0)
    }

    /// Processes the responder's Response, computes hybrid IKM, SAS words, and Confirmation record.
    pub fn process_response(
        &mut self,
        resp: &PairingResponse,
    ) -> Result<(PairingConfirm, [&'static str; 6], String<16>), CryptoError> {
        let offer = PairingOffer::from_bytes(&self.offer.0)?;
        if ct_eq(&resp.ed25519_pub, &offer.ed25519_pub) {
            return Err(CryptoError::InvalidKey);
        }

        let transcript = compute_transcript(&self.offer.0, &resp.core_bytes());
        verify_response_sig(&resp.ed25519_pub, &transcript, &resp.sig)?;

        let x_secret = X25519Secret::from(self.x25519_priv);
        let x_peer = X25519PublicKey::from(resp.x25519_pub);
        let x_ss = x_secret.diffie_hellman(&x_peer);
        if x_ss.as_bytes().iter().all(|&b| b == 0) {
            return Err(CryptoError::NonContributorySharedSecret);
        }

        let ct = Ciphertext::<MlKem768>::try_from(resp.mlkem_ct.as_slice())
            .map_err(|_| CryptoError::InvalidFormat)?;
        let pq_ss = self
            .mlkem_dk
            .decapsulate(&ct)
            .map_err(|_| CryptoError::InvalidFormat)?;

        let mut ikm = [0u8; 64];
        ikm[..32].copy_from_slice(x_ss.as_bytes());
        ikm[32..].copy_from_slice(pq_ss.as_slice());

        let (outcome, confirm_key) = derive_pairing_outcome(
            true,
            resp.ed25519_pub,
            transcript,
            &ikm,
            self.x25519_priv,
            resp.x25519_pub,
        )?;
        ikm.zeroize();

        let mac = hmac_sha256_chunks(&confirm_key, &[b"AEGIS-CONFIRM-v2", &transcript, &[0u8]])?;
        let confirm = PairingConfirm {
            transcript,
            role: 0,
            mac,
        };
        let sas = outcome.sas_words;
        let fp = outcome.fingerprint_hex();

        self.confirm_key = confirm_key;
        self.local_confirm = Some(ConfirmBytes(confirm.to_bytes()));
        self.pending_outcome = Some(outcome);
        Ok((confirm, sas, fp))
    }

    /// Verifies the peer's Confirm record and activates the PairingOutcome.
    pub fn finish(&mut self, peer_confirm: &PairingConfirm) -> Result<PairingOutcome, CryptoError> {
        let outcome = self
            .pending_outcome
            .as_ref()
            .ok_or(CryptoError::InvalidFormat)?;
        if peer_confirm.role != 1 || !ct_eq(&peer_confirm.transcript, &outcome.transcript) {
            return Err(CryptoError::InvalidMac);
        }
        let expected_mac = hmac_sha256_chunks(
            &self.confirm_key,
            &[b"AEGIS-CONFIRM-v2", &outcome.transcript, &[1u8]],
        )?;
        if !ct_eq(&peer_confirm.mac, &expected_mac) {
            return Err(CryptoError::InvalidMac);
        }
        Ok(self.pending_outcome.take().unwrap())
    }
}

/// Responder state (processes Offer, exports Response + Confirm, awaits Initiator Confirm).
#[derive(Zeroize, ZeroizeOnDrop)]
pub struct ResponderPairing {
    confirm_key: [u8; 32],
    local_confirm: ConfirmBytes,
    pending_outcome: Option<PairingOutcome>,
}

impl ResponderPairing {
    pub fn respond(
        signing_key: &SigningKey,
        offer: &PairingOffer,
        rng: &mut EntropyPool,
    ) -> Result<(Self, PairingResponse, PairingConfirm, [&'static str; 6], String<16>), CryptoError>
    {
        if !rng.is_ready() {
            return Err(CryptoError::RngNotSeeded);
        }
        let local_pub = signing_key.verifying_key().to_bytes();
        if ct_eq(&local_pub, &offer.ed25519_pub) {
            return Err(CryptoError::InvalidKey);
        }

        let mut x_priv = [0u8; 32];
        let mut nonce = [0u8; 32];
        rng.fill_bytes_checked(&mut x_priv)?;
        rng.fill_bytes_checked(&mut nonce)?;

        let x_secret = X25519Secret::from(x_priv);
        let x_pub = X25519PublicKey::from(&x_secret);
        let x_peer = X25519PublicKey::from(offer.x25519_pub);
        let x_ss = x_secret.diffie_hellman(&x_peer);
        if x_ss.as_bytes().iter().all(|&b| b == 0) {
            x_priv.zeroize();
            return Err(CryptoError::NonContributorySharedSecret);
        }

        let ek_encoded = ml_kem::Encoded::<EncapsulationKey<MlKem768Params>>::try_from(
            offer.mlkem_ek.as_slice(),
        )
        .map_err(|_| CryptoError::InvalidKey)?;
        let ek = EncapsulationKey::<MlKem768Params>::from_bytes(&ek_encoded);
        let (ct, pq_ss) = ek
            .encapsulate(rng)
            .map_err(|_| CryptoError::InvalidKey)?;
        let mut ct_bytes = [0u8; MLKEM_CT_LEN];
        ct_bytes.copy_from_slice(ct.as_slice());

        let mut resp = PairingResponse {
            ed25519_pub: local_pub,
            x25519_pub: x_pub.to_bytes(),
            mlkem_ct: ct_bytes,
            nonce,
            sig: [0u8; 64],
        };
        let offer_bytes = offer.to_bytes();
        let transcript = compute_transcript(&offer_bytes, &resp.core_bytes());
        resp.sig = sign_response_sig(signing_key, &transcript);

        let mut ikm = [0u8; 64];
        ikm[..32].copy_from_slice(x_ss.as_bytes());
        ikm[32..].copy_from_slice(pq_ss.as_slice());

        let (outcome, confirm_key) = derive_pairing_outcome(
            false,
            offer.ed25519_pub,
            transcript,
            &ikm,
            x_priv,
            offer.x25519_pub,
        )?;
        ikm.zeroize();
        x_priv.zeroize();

        let mac = hmac_sha256_chunks(&confirm_key, &[b"AEGIS-CONFIRM-v2", &transcript, &[1u8]])?;
        let confirm = PairingConfirm {
            transcript,
            role: 1,
            mac,
        };
        let sas = outcome.sas_words;
        let fp = outcome.fingerprint_hex();

        Ok((
            Self {
                confirm_key,
                local_confirm: ConfirmBytes(confirm.to_bytes()),
                pending_outcome: Some(outcome),
            },
            resp,
            confirm,
            sas,
            fp,
        ))
    }

    pub fn local_confirm(&self) -> Result<PairingConfirm, CryptoError> {
        PairingConfirm::from_bytes(&self.local_confirm.0)
    }

    pub fn finish(&mut self, peer_confirm: &PairingConfirm) -> Result<PairingOutcome, CryptoError> {
        let outcome = self
            .pending_outcome
            .as_ref()
            .ok_or(CryptoError::InvalidFormat)?;
        if peer_confirm.role != 0 || !ct_eq(&peer_confirm.transcript, &outcome.transcript) {
            return Err(CryptoError::InvalidMac);
        }
        let expected_mac = hmac_sha256_chunks(
            &self.confirm_key,
            &[b"AEGIS-CONFIRM-v2", &outcome.transcript, &[0u8]],
        )?;
        if !ct_eq(&peer_confirm.mac, &expected_mac) {
            return Err(CryptoError::InvalidMac);
        }
        Ok(self.pending_outcome.take().unwrap())
    }
}

fn compute_transcript(offer_bytes: &[u8; OFFER_LEN], resp_core: &[u8; RESPONSE_CORE_LEN]) -> [u8; 32] {
    let mut h = Sha256::new();
    h.update(b"AEGIS-PAIR-v2");
    h.update(offer_bytes);
    h.update(resp_core);
    h.finalize().into()
}

fn sign_response_sig(sk: &SigningKey, transcript: &[u8; 32]) -> [u8; 64] {
    let mut msg = [0u8; 13 + 32];
    msg[..13].copy_from_slice(b"AEGIS-RESP-v2");
    msg[13..].copy_from_slice(transcript);
    sk.sign(&msg).to_bytes()
}

fn verify_response_sig(pub_bytes: &[u8; 32], transcript: &[u8; 32], sig_bytes: &[u8; 64]) -> Result<(), CryptoError> {
    let vk = VerifyingKey::from_bytes(pub_bytes).map_err(|_| CryptoError::InvalidKey)?;
    let sig = Signature::from_bytes(sig_bytes);
    let mut msg = [0u8; 13 + 32];
    msg[..13].copy_from_slice(b"AEGIS-RESP-v2");
    msg[13..].copy_from_slice(transcript);
    vk.verify_strict(&msg, &sig)
        .map_err(|_| CryptoError::InvalidSignature)
}

fn derive_pairing_outcome(
    is_initiator: bool,
    peer_ed25519_pub: [u8; 32],
    transcript: [u8; 32],
    ikm: &[u8; 64],
    initial_dh_priv: [u8; 32],
    initial_dh_remote: [u8; 32],
) -> Result<(PairingOutcome, [u8; 32]), CryptoError> {
    let root_key_0 = hkdf_sha256::<32>(Some(&transcript), ikm, b"AEGIS-DR-ROOT-v2")?;
    let confirm_key = hkdf_sha256::<32>(Some(&transcript), ikm, b"AEGIS-PAIR-CONFIRM-KEY-v2")?;
    let hk_ir = hkdf_sha256::<32>(Some(&transcript), &root_key_0, b"AEGIS-HK-IR-v2")?;
    let hk_ri = hkdf_sha256::<32>(Some(&transcript), &root_key_0, b"AEGIS-HK-RI-v2")?;
    let nhk_ir = hkdf_sha256::<32>(Some(&transcript), &root_key_0, b"AEGIS-NHK-IR-v2")?;
    let nhk_ri = hkdf_sha256::<32>(Some(&transcript), &root_key_0, b"AEGIS-NHK-RI-v2")?;

    let mut sas_hash = Sha256::new();
    sas_hash.update(b"AEGIS-SAS-v2");
    sas_hash.update(transcript);
    sas_hash.update(ikm);
    let sas_digest: [u8; 32] = sas_hash.finalize().into();
    let sas_words = [
        SAS_WORDS[sas_digest[0] as usize],
        SAS_WORDS[sas_digest[1] as usize],
        SAS_WORDS[sas_digest[2] as usize],
        SAS_WORDS[sas_digest[3] as usize],
        SAS_WORDS[sas_digest[4] as usize],
        SAS_WORDS[sas_digest[5] as usize],
    ];

    let (hk_send, hk_recv, nhk_send, nhk_recv) = if is_initiator {
        (hk_ir, hk_ri, nhk_ir, nhk_ri)
    } else {
        (hk_ri, hk_ir, nhk_ri, nhk_ir)
    };

    Ok((
        PairingOutcome {
            peer_ed25519_pub,
            transcript,
            root_key_0,
            hk_send,
            hk_recv,
            nhk_send,
            nhk_recv,
            initial_dh_priv,
            initial_dh_remote,
            is_initiator,
            sas_words,
        },
        confirm_key,
    ))
}

/// Computes the 16-hex-char fingerprint of any Ed25519 public key.
pub fn pubkey_fingerprint_hex(ed25519_pub: &[u8; 32]) -> String<16> {
    let mut h = Sha256::new();
    h.update(b"AEGIS-ID-FP-v2");
    h.update(ed25519_pub);
    let digest: [u8; 32] = h.finalize().into();
    bytes_to_hex16(&digest)
}

fn bytes_to_hex16(bytes: &[u8; 32]) -> String<16> {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::<16>::new();
    for &b in &bytes[..8] {
        let _ = out.push(HEX[(b >> 4) as usize] as char);
        let _ = out.push(HEX[(b & 0x0f) as usize] as char);
    }
    out
}

const B64URL: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";

pub fn encode_aegis1(data: &[u8]) -> Result<String<MAX_AEGIS_TEXT_LEN>, CryptoError> {
    let mut out = String::<MAX_AEGIS_TEXT_LEN>::new();
    out.push_str(AEGIS_PREFIX)
        .map_err(|_| CryptoError::BufferTooSmall)?;
    let mut i = 0;
    while i < data.len() {
        let b0 = data[i];
        let b1 = if i + 1 < data.len() { data[i + 1] } else { 0 };
        let b2 = if i + 2 < data.len() { data[i + 2] } else { 0 };
        let triple = ((b0 as u32) << 16) | ((b1 as u32) << 8) | (b2 as u32);
        out.push(B64URL[((triple >> 18) & 0x3f) as usize] as char)
            .map_err(|_| CryptoError::BufferTooSmall)?;
        out.push(B64URL[((triple >> 12) & 0x3f) as usize] as char)
            .map_err(|_| CryptoError::BufferTooSmall)?;
        if i + 1 < data.len() {
            out.push(B64URL[((triple >> 6) & 0x3f) as usize] as char)
                .map_err(|_| CryptoError::BufferTooSmall)?;
        }
        if i + 2 < data.len() {
            out.push(B64URL[(triple & 0x3f) as usize] as char)
                .map_err(|_| CryptoError::BufferTooSmall)?;
        }
        i += 3;
    }
    Ok(out)
}

fn b64url_val(c: u8) -> Result<u8, CryptoError> {
    match c {
        b'A'..=b'Z' => Ok(c - b'A'),
        b'a'..=b'z' => Ok(c - b'a' + 26),
        b'0'..=b'9' => Ok(c - b'0' + 52),
        b'-' => Ok(62),
        b'_' => Ok(63),
        _ => Err(CryptoError::InvalidFormat),
    }
}

pub fn decode_aegis1<const N: usize>(s: &str) -> Result<[u8; N], CryptoError> {
    let trimmed = s.trim();
    let rest = trimmed
        .strip_prefix(AEGIS_PREFIX)
        .ok_or(CryptoError::InvalidFormat)?;
    let bytes = rest.as_bytes();
    if bytes.is_empty() || bytes.len() % 4 == 1 {
        return Err(CryptoError::InvalidFormat);
    }
    let mut out = Vec::<u8, N>::new();
    let mut i = 0;
    while i < bytes.len() {
        let rem = bytes.len() - i;
        if rem >= 4 {
            let v0 = b64url_val(bytes[i])? as u32;
            let v1 = b64url_val(bytes[i + 1])? as u32;
            let v2 = b64url_val(bytes[i + 2])? as u32;
            let v3 = b64url_val(bytes[i + 3])? as u32;
            let triple = (v0 << 18) | (v1 << 12) | (v2 << 6) | v3;
            out.push(((triple >> 16) & 0xff) as u8)
                .map_err(|_| CryptoError::InvalidFormat)?;
            out.push(((triple >> 8) & 0xff) as u8)
                .map_err(|_| CryptoError::InvalidFormat)?;
            out.push((triple & 0xff) as u8)
                .map_err(|_| CryptoError::InvalidFormat)?;
            i += 4;
        } else if rem == 3 {
            let v0 = b64url_val(bytes[i])? as u32;
            let v1 = b64url_val(bytes[i + 1])? as u32;
            let v2 = b64url_val(bytes[i + 2])? as u32;
            if (v2 & 0x03) != 0 {
                return Err(CryptoError::InvalidFormat);
            }
            let triple = (v0 << 18) | (v1 << 12) | (v2 << 6);
            out.push(((triple >> 16) & 0xff) as u8)
                .map_err(|_| CryptoError::InvalidFormat)?;
            out.push(((triple >> 8) & 0xff) as u8)
                .map_err(|_| CryptoError::InvalidFormat)?;
            i += 3;
        } else if rem == 2 {
            let v0 = b64url_val(bytes[i])? as u32;
            let v1 = b64url_val(bytes[i + 1])? as u32;
            if (v1 & 0x0f) != 0 {
                return Err(CryptoError::InvalidFormat);
            }
            let triple = (v0 << 18) | (v1 << 12);
            out.push(((triple >> 16) & 0xff) as u8)
                .map_err(|_| CryptoError::InvalidFormat)?;
            i += 2;
        }
    }
    if out.len() != N {
        return Err(CryptoError::InvalidFormat);
    }
    let mut arr = [0u8; N];
    arr.copy_from_slice(&out);
    Ok(arr)
}
