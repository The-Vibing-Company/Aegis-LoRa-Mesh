use aegis_vault::vault::{
    BufferedVaultStorage, FlashOp, VaultMeta, KEY_CONTACT_BASE, KEY_CORE, KEY_META, MAX_CONTACTS,
    MAX_RECORD_BYTES, META_LEN,
};
use embassy_rp::{
    flash::{Async, Flash},
    peripherals::{DMA_CH2, FLASH},
};
use sequential_storage::{
    cache::{Cache, Uncached},
    map::{MapConfig, MapStorage},
};

use crate::board::Irqs;

pub const FLASH_TOTAL_BYTES: usize = 4 * 1024 * 1024;
pub const VAULT_FLASH_START: u32 = 0x003E_0000;
pub const VAULT_FLASH_END: u32 = 0x0040_0000;

pub struct FlashVaultStore<'d> {
    map: MapStorage<u8, Flash<'d, FLASH, Async, FLASH_TOTAL_BYTES>, Cache<Uncached, Uncached, Uncached, u8>>,
    work_buf: [u8; 4096],
}

impl<'d> FlashVaultStore<'d> {
    pub fn new(
        flash_periph: embassy_rp::Peri<'d, FLASH>,
        dma_ch2: embassy_rp::Peri<'d, DMA_CH2>,
    ) -> Self {
        let flash = Flash::<FLASH, Async, FLASH_TOTAL_BYTES>::new(flash_periph, dma_ch2, Irqs);
        let map = MapStorage::new(
            flash,
            const { MapConfig::new(VAULT_FLASH_START..VAULT_FLASH_END) },
            Cache::new_uncached(),
        );
        Self {
            map,
            work_buf: [0u8; 4096],
        }
    }

    /// Loads `VaultMeta`, `VaultCore`, and active encrypted contact slots into RAM cache.
    /// Returns `true` if one-shot `armed_next_boot` was safely cleared and persisted at boot.
    pub async fn load_into(&mut self, buffered: &mut BufferedVaultStorage) -> bool {
        let mut armed_boot = false;
        let loaded_meta = match self.map.fetch_item::<&[u8]>(&mut self.work_buf, &KEY_META).await {
            Ok(Some(meta_slice)) => VaultMeta::from_bytes(meta_slice).ok(),
            _ => None,
        };
        if let Some(mut meta) = loaded_meta {
            if meta.armed_next_boot {
                meta.armed_next_boot = false;
                let bytes = meta.to_bytes();
                if self
                    .map
                    .store_item(&mut self.work_buf, &KEY_META, &bytes.as_slice())
                    .await
                    .is_ok()
                {
                    armed_boot = true;
                    let _ = buffered.seed_from_flash(KEY_META, &bytes);
                } else {
                    meta.armed_next_boot = true;
                    let _ = buffered.seed_from_flash(KEY_META, &meta.to_bytes());
                }
            } else {
                let _ = buffered.seed_from_flash(KEY_META, &meta.to_bytes());
            }
        }

        if let Ok(Some(core_slice)) = self.map.fetch_item::<&[u8]>(&mut self.work_buf, &KEY_CORE).await {
            let _ = buffered.seed_from_flash(KEY_CORE, core_slice);
        }

        for slot in 0..MAX_CONTACTS {
            let k = KEY_CONTACT_BASE + slot as u8;
            if let Ok(Some(rec_slice)) = self.map.fetch_item::<&[u8]>(&mut self.work_buf, &k).await {
                let _ = buffered.seed_from_flash(k, rec_slice);
            }
        }
        armed_boot
    }

    /// Applies one pending `FlashOp` durably to QSPI flash.
    pub async fn apply_op(&mut self, op: FlashOp, buffered: &BufferedVaultStorage) -> Result<(), ()> {
        match op {
            FlashOp::Save(key) => {
                let Some(slice) = buffered.peek_key(key) else {
                    return Ok(());
                };
                if slice.len() > MAX_RECORD_BYTES && key != KEY_META {
                    return Err(());
                }
                let mut local = [0u8; MAX_RECORD_BYTES];
                let len = slice.len().min(MAX_RECORD_BYTES);
                local[..len].copy_from_slice(&slice[..len]);
                let arg: &[u8] = if key == KEY_META {
                    &local[..META_LEN.min(len)]
                } else {
                    &local[..len]
                };
                self.map
                    .store_item(&mut self.work_buf, &key, &arg)
                    .await
                    .map_err(|_| ())
            }
            FlashOp::Delete(key) => self
                .map
                .remove_item(&mut self.work_buf, &key)
                .await
                .map_err(|_| ()),
            FlashOp::WipeAll => self.map.erase_all().await.map_err(|_| ()),
        }
    }
}
