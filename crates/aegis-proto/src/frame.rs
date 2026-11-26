use aegis_crypto::csprng::EntropyPool;
use chacha20poly1305::{
    aead::{AeadInPlace, KeyInit},
    ChaCha20Poly1305, Nonce, Tag,
};
use heapless::Vec;
use zeroize::{Zeroize, ZeroizeOnDrop};

use crate::ProtoError;

pub const FRAME_LEN: usize = 248;
pub const PROTO_VER: u8 = 0x02;
pub const MAX_HOPS: u8 = 2;

pub const ENC_HDR_PLAIN_LEN: usize = 44;
pub const TAG_LEN: usize = 16;
pub const ENC_HDR_LEN: usize = ENC_HDR_PLAIN_LEN + TAG_LEN; // 60

pub const ENC_BODY_PLAIN_LEN: usize = 156;
pub const ENC_BODY_LEN: usize = ENC_BODY_PLAIN_LEN + TAG_LEN; // 172

pub const MAX_TEXT_LEN: usize = 154;

pub const MSG_TYPE_TEXT_DATA: u8 = 0x01;
pub const MSG_TYPE_AUTH_ACK: u8 = 0x02;
pub const MSG_TYPE_RATCHET_SYNC: u8 = 0x03;
pub const MSG_TYPE_COVER_CHAFF: u8 = 0x04;

/// Offsets inside the constant 248-byte wire frame.
pub const OFF_ROUTING_TAG: usize = 0;
pub const OFF_DEDUP_ID: usize = 8;
pub const OFF_HOP_BUDGET: usize = 12;
pub const OFF_PROTO_VER: usize = 13;
pub const OFF_ENC_HDR: usize = 14;
pub const OFF_ENC_BODY: usize = 74;
pub const OFF_CRC16: usize = 246;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ModemPreset {
    Fast,
    Balanced,
    Long,
}

impl ModemPreset {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Fast => "fast",
            Self::Balanced => "balanced",
            Self::Long => "long",
        }
    }

    pub fn from_u8(v: u8) -> Option<Self> {
        match v {
            0 => Some(Self::Fast),
            1 => Some(Self::Balanced),
            2 => Some(Self::Long),
            _ => None,
        }
    }

    pub fn to_u8(self) -> u8 {
        match self {
            Self::Fast => 0,
            Self::Balanced => 1,
            Self::Long => 2,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DecryptedHeader {
    pub dh_pub: [u8; 32],
    pub pn: u32,
    pub n: u32,
    pub epoch: u32,
}

#[derive(Clone, Debug, PartialEq, Eq, Zeroize, ZeroizeOnDrop)]
pub enum MessageBody {
    TextData(#[zeroize(skip)] Vec<u8, MAX_TEXT_LEN>),
    AuthAck {
        acked_tag: [u8; 8],
        acked_dedup: [u8; 4],
        acked_n: u32,
    },
    RatchetSync,
    CoverChaff,
}

/// Computes CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF, no reflection, xorout 0).
/// `"123456789"` produces `0x29B1`.
pub fn crc16_ccitt_false(data: &[u8]) -> u16 {
    let mut crc: u16 = 0xFFFF;
    for &b in data {
        crc ^= (b as u16) << 8;
        for _ in 0..8 {
            if (crc & 0x8000) != 0 {
                crc = (crc << 1) ^ 0x1021;
            } else {
                crc <<= 1;
            }
        }
    }
    crc
}

/// Validates outer structural invariants (exact 248 B length, version 0x02, hop_budget <= 2, CRC-16).
pub fn validate_outer_frame(raw: &[u8]) -> Result<&[u8; FRAME_LEN], ProtoError> {
    if raw.len() != FRAME_LEN {
        return Err(ProtoError::InvalidLength);
    }
    let frame: &[u8; FRAME_LEN] = raw.try_into().map_err(|_| ProtoError::InvalidLength)?;
    if frame[OFF_PROTO_VER] != PROTO_VER {
        return Err(ProtoError::InvalidVersion);
    }
    if frame[OFF_HOP_BUDGET] > MAX_HOPS {
        return Err(ProtoError::InvalidHops);
    }
    let expected_crc = crc16_ccitt_false(&frame[..OFF_CRC16]);
    let actual_crc = u16::from_be_bytes([frame[OFF_CRC16], frame[OFF_CRC16 + 1]]);
    if expected_crc != actual_crc {
        return Err(ProtoError::InvalidCrc);
    }
    Ok(frame)
}

/// Decrements `hop_budget` by 1 and recomputes the outer CRC-16 without touching ciphertext.
pub fn decrement_hop_and_recompute_crc(frame: &mut [u8; FRAME_LEN]) -> Result<(), ProtoError> {
    if frame[OFF_HOP_BUDGET] == 0 {
        return Err(ProtoError::InvalidHops);
    }
    frame[OFF_HOP_BUDGET] -= 1;
    let crc = crc16_ccitt_false(&frame[..OFF_CRC16]);
    frame[OFF_CRC16..].copy_from_slice(&crc.to_be_bytes());
    Ok(())
}

/// Seals a header + body into a uniform, constant-length 248-byte AEAD wire frame.
#[allow(clippy::too_many_arguments)]
pub fn seal_frame(
    routing_tag: [u8; 8],
    dedup_id: [u8; 4],
    hop_budget: u8,
    header_key: &[u8; 32],
    message_key: &[u8; 32],
    dh_pub: [u8; 32],
    pn: u32,
    n: u32,
    epoch: u32,
    body: &MessageBody,
    rng: &mut EntropyPool,
) -> Result<[u8; FRAME_LEN], ProtoError> {
    if hop_budget > MAX_HOPS {
        return Err(ProtoError::InvalidHops);
    }
    let mut frame = [0u8; FRAME_LEN];
    frame[OFF_ROUTING_TAG..OFF_DEDUP_ID].copy_from_slice(&routing_tag);
    frame[OFF_DEDUP_ID..OFF_HOP_BUDGET].copy_from_slice(&dedup_id);
    frame[OFF_HOP_BUDGET] = hop_budget;
    frame[OFF_PROTO_VER] = PROTO_VER;

    // 1. Seal 44-byte header -> 60 bytes at OFF_ENC_HDR.
    let mut hdr_plain = [0u8; ENC_HDR_PLAIN_LEN];
    hdr_plain[0..32].copy_from_slice(&dh_pub);
    hdr_plain[32..36].copy_from_slice(&pn.to_be_bytes());
    hdr_plain[36..40].copy_from_slice(&n.to_be_bytes());
    hdr_plain[40..44].copy_from_slice(&epoch.to_be_bytes());

    let hdr_nonce_bytes = make_nonce(b"HDR\0", n);
    let mut hdr_aad = [0u8; 13];
    hdr_aad[0] = PROTO_VER;
    hdr_aad[1..9].copy_from_slice(&routing_tag);
    hdr_aad[9..13].copy_from_slice(&dedup_id);

    let hdr_cipher = ChaCha20Poly1305::new(header_key.into());
    let hdr_tag = hdr_cipher
        .encrypt_in_place_detached(Nonce::from_slice(&hdr_nonce_bytes), &hdr_aad, &mut hdr_plain)
        .map_err(|_| ProtoError::AeadFailed)?;
    frame[OFF_ENC_HDR..OFF_ENC_HDR + ENC_HDR_PLAIN_LEN].copy_from_slice(&hdr_plain);
    frame[OFF_ENC_HDR + ENC_HDR_PLAIN_LEN..OFF_ENC_BODY].copy_from_slice(hdr_tag.as_slice());
    hdr_plain.zeroize();

    // 2. Seal 156-byte padded body -> 172 bytes at OFF_ENC_BODY.
    let mut body_plain = [0u8; ENC_BODY_PLAIN_LEN];
    rng.fill_bytes_checked(&mut body_plain)?;
    match body {
        MessageBody::TextData(text) => {
            if text.is_empty() || text.len() > MAX_TEXT_LEN {
                body_plain.zeroize();
                return Err(ProtoError::TextTooLong);
            }
            body_plain[0] = MSG_TYPE_TEXT_DATA;
            body_plain[1] = text.len() as u8;
            body_plain[2..2 + text.len()].copy_from_slice(text);
        }
        MessageBody::AuthAck {
            acked_tag,
            acked_dedup,
            acked_n,
        } => {
            body_plain[0] = MSG_TYPE_AUTH_ACK;
            body_plain[1] = 16;
            body_plain[2..10].copy_from_slice(acked_tag);
            body_plain[10..14].copy_from_slice(acked_dedup);
            body_plain[14..18].copy_from_slice(&acked_n.to_be_bytes());
        }
        MessageBody::RatchetSync => {
            body_plain[0] = MSG_TYPE_RATCHET_SYNC;
            body_plain[1] = 0;
        }
        MessageBody::CoverChaff => {
            body_plain[0] = MSG_TYPE_COVER_CHAFF;
            body_plain[1] = 0;
        }
    }

    let body_nonce_bytes = make_nonce(b"MSG\0", n);
    let mut body_aad = [0u8; 13 + TAG_LEN];
    body_aad[..13].copy_from_slice(&hdr_aad);
    body_aad[13..].copy_from_slice(hdr_tag.as_slice());

    let body_cipher = ChaCha20Poly1305::new(message_key.into());
    let body_tag = body_cipher
        .encrypt_in_place_detached(
            Nonce::from_slice(&body_nonce_bytes),
            &body_aad,
            &mut body_plain,
        )
        .map_err(|_| ProtoError::AeadFailed)?;
    frame[OFF_ENC_BODY..OFF_ENC_BODY + ENC_BODY_PLAIN_LEN].copy_from_slice(&body_plain);
    frame[OFF_ENC_BODY + ENC_BODY_PLAIN_LEN..OFF_CRC16].copy_from_slice(body_tag.as_slice());
    body_plain.zeroize();

    // 3. Outer CRC-16 over 0..246.
    let crc = crc16_ccitt_false(&frame[..OFF_CRC16]);
    frame[OFF_CRC16..].copy_from_slice(&crc.to_be_bytes());
    Ok(frame)
}

/// Decrypts ONLY the 60-byte encrypted header first, returning `(DecryptedHeader, header_tag)`.
pub fn open_header(
    frame: &[u8; FRAME_LEN],
    header_key: &[u8; 32],
    expected_n: u32,
) -> Result<(DecryptedHeader, [u8; TAG_LEN]), ProtoError> {
    let mut hdr_buf = [0u8; ENC_HDR_PLAIN_LEN];
    hdr_buf.copy_from_slice(&frame[OFF_ENC_HDR..OFF_ENC_HDR + ENC_HDR_PLAIN_LEN]);
    let mut hdr_tag = [0u8; TAG_LEN];
    hdr_tag.copy_from_slice(&frame[OFF_ENC_HDR + ENC_HDR_PLAIN_LEN..OFF_ENC_BODY]);

    let hdr_nonce = make_nonce(b"HDR\0", expected_n);
    let mut hdr_aad = [0u8; 13];
    hdr_aad[0] = frame[OFF_PROTO_VER];
    hdr_aad[1..9].copy_from_slice(&frame[OFF_ROUTING_TAG..OFF_DEDUP_ID]);
    hdr_aad[9..13].copy_from_slice(&frame[OFF_DEDUP_ID..OFF_HOP_BUDGET]);

    let cipher = ChaCha20Poly1305::new(header_key.into());
    cipher
        .decrypt_in_place_detached(
            Nonce::from_slice(&hdr_nonce),
            &hdr_aad,
            &mut hdr_buf,
            Tag::from_slice(&hdr_tag),
        )
        .map_err(|_| ProtoError::AeadFailed)?;

    let mut dh_pub = [0u8; 32];
    dh_pub.copy_from_slice(&hdr_buf[0..32]);
    let pn = u32::from_be_bytes(hdr_buf[32..36].try_into().unwrap());
    let n = u32::from_be_bytes(hdr_buf[36..40].try_into().unwrap());
    let epoch = u32::from_be_bytes(hdr_buf[40..44].try_into().unwrap());
    hdr_buf.zeroize();

    if n != expected_n {
        return Err(ProtoError::AeadFailed);
    }

    Ok((
        DecryptedHeader {
            dh_pub,
            pn,
            n,
            epoch,
        },
        hdr_tag,
    ))
}

/// Decrypts the 172-byte encrypted body using the derived one-time `message_key`.
pub fn open_body(
    frame: &[u8; FRAME_LEN],
    message_key: &[u8; 32],
    n: u32,
    hdr_tag: &[u8; TAG_LEN],
) -> Result<MessageBody, ProtoError> {
    let mut body_buf = [0u8; ENC_BODY_PLAIN_LEN];
    body_buf.copy_from_slice(&frame[OFF_ENC_BODY..OFF_ENC_BODY + ENC_BODY_PLAIN_LEN]);
    let body_tag = &frame[OFF_ENC_BODY + ENC_BODY_PLAIN_LEN..OFF_CRC16];

    let body_nonce = make_nonce(b"MSG\0", n);
    let mut body_aad = [0u8; 13 + TAG_LEN];
    body_aad[0] = frame[OFF_PROTO_VER];
    body_aad[1..9].copy_from_slice(&frame[OFF_ROUTING_TAG..OFF_DEDUP_ID]);
    body_aad[9..13].copy_from_slice(&frame[OFF_DEDUP_ID..OFF_HOP_BUDGET]);
    body_aad[13..].copy_from_slice(hdr_tag);

    let cipher = ChaCha20Poly1305::new(message_key.into());
    let dec = cipher.decrypt_in_place_detached(
        Nonce::from_slice(&body_nonce),
        &body_aad,
        &mut body_buf,
        Tag::from_slice(body_tag),
    );
    if dec.is_err() {
        body_buf.zeroize();
        return Err(ProtoError::AeadFailed);
    }

    let msg_type = body_buf[0];
    let len = body_buf[1] as usize;
    let res = match msg_type {
        MSG_TYPE_TEXT_DATA => {
            if len == 0 || len > MAX_TEXT_LEN {
                Err(ProtoError::InvalidBodyType)
            } else {
                let mut v = Vec::<u8, MAX_TEXT_LEN>::new();
                v.extend_from_slice(&body_buf[2..2 + len])
                    .map_err(|_| ProtoError::TextTooLong)?;
                Ok(MessageBody::TextData(v))
            }
        }
        MSG_TYPE_AUTH_ACK => {
            if len != 16 {
                Err(ProtoError::InvalidBodyType)
            } else {
                let mut acked_tag = [0u8; 8];
                let mut acked_dedup = [0u8; 4];
                acked_tag.copy_from_slice(&body_buf[2..10]);
                acked_dedup.copy_from_slice(&body_buf[10..14]);
                let acked_n = u32::from_be_bytes(body_buf[14..18].try_into().unwrap());
                Ok(MessageBody::AuthAck {
                    acked_tag,
                    acked_dedup,
                    acked_n,
                })
            }
        }
        MSG_TYPE_RATCHET_SYNC => Ok(MessageBody::RatchetSync),
        MSG_TYPE_COVER_CHAFF => Ok(MessageBody::CoverChaff),
        _ => Err(ProtoError::InvalidBodyType),
    };
    body_buf.zeroize();
    res
}

/// Builds a cryptographically indistinguishable 248-byte CSPRNG cover chaff frame (`hop_budget = 0`).
pub fn build_cover_chaff_frame(rng: &mut EntropyPool) -> Result<[u8; FRAME_LEN], ProtoError> {
    let mut frame = [0u8; FRAME_LEN];
    rng.fill_bytes_checked(&mut frame[..OFF_CRC16])?;
    frame[OFF_HOP_BUDGET] = 0;
    frame[OFF_PROTO_VER] = PROTO_VER;
    let crc = crc16_ccitt_false(&frame[..OFF_CRC16]);
    frame[OFF_CRC16..].copy_from_slice(&crc.to_be_bytes());
    Ok(frame)
}

fn make_nonce(domain: &[u8; 4], n: u32) -> [u8; 12] {
    let mut nonce = [0u8; 12];
    nonce[0..4].copy_from_slice(domain);
    nonce[4..12].copy_from_slice(&(n as u64).to_be_bytes());
    nonce
}
