//! Candidate bounded scratch ownership for the native video blur path.
//! Opt-in D3D11 experiment; the default renderer keeps its single layout.
//! The budget reserves lazy grade texture payload, not physical VRAM.

pub const EXPERIMENTAL_MAX_LAYOUTS: usize = 2;
pub const EXPERIMENTAL_BUDGET_BYTES: u64 = 32 * 1024 * 1024;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct BlurLayout {
    size: (u32, u32),
    work: (u32, u32),
}

impl BlurLayout {
    pub fn new(size: (u32, u32), work: (u32, u32)) -> Result<Self, String> {
        if size.0 == 0 || size.1 == 0 || size.0 > 1920 || size.1 > 1080
            || work.0 == 0 || work.1 == 0 || work.0 > size.0.min(540)
            || work.1 > size.1.min(540)
        {
            return Err("Invalid video blur scratch extent".into());
        }
        Ok(Self { size, work })
    }

    /// Reserve horizontal RGBA32F, vertical BGRA8, optional reduced/restored
    /// BGRA8 and a full-sized grade texture, even before grade is allocated.
    pub fn reserved_bytes(self) -> u64 {
        let full = u64::from(self.size.0) * u64::from(self.size.1);
        let work = u64::from(self.work.0) * u64::from(self.work.1);
        work * 20 + if self.size != self.work { (work + full) * 4 } else { 0 }
            + full * 4
    }
}

struct Entry<T> {
    layout: BlurLayout,
    value: T,
}

/// Least recently used first, most recently used last. The cache owns its
/// values; evicted entries are dropped before allocating replacements.
/// The caller must not retain external texture references across requests.
pub struct BlurScratchCache<T> {
    entries: Vec<Entry<T>>,
    max_layouts: usize,
    budget: u64,
    reserved: u64,
}

impl<T> BlurScratchCache<T> {
    pub fn new(max_layouts: usize, budget: u64) -> Result<Self, String> {
        if max_layouts == 0 || max_layouts > EXPERIMENTAL_MAX_LAYOUTS
            || budget == 0 || budget > EXPERIMENTAL_BUDGET_BYTES {
            return Err("Invalid video blur scratch cache limits".into());
        }
        Ok(Self { entries: Vec::new(), max_layouts, budget, reserved: 0 })
    }

    pub fn len(&self) -> usize { self.entries.len() }
    pub fn is_empty(&self) -> bool { self.entries.is_empty() }
    pub fn reserved_bytes(&self) -> u64 { self.reserved }
    pub fn values(&self) -> impl Iterator<Item = &T> { self.entries.iter().map(|entry| &entry.value) }

    pub fn clear(&mut self) {
        self.entries.clear();
        self.reserved = 0;
    }

    /// Return (entry, cache hit, number evicted). An oversized request fails
    /// without evicting useful entries. A failed allocation may leave fewer
    /// entries but never leaves a phantom reservation or an unowned value.
    pub fn get_or_try_insert(
        &mut self, layout: BlurLayout, create: impl FnOnce() -> Result<T, String>,
    ) -> Result<(&mut T, bool, usize), String> {
        if let Some(index) = self.entries.iter().position(|entry| entry.layout == layout) {
            let entry = self.entries.remove(index);
            self.entries.push(entry);
            return Ok((&mut self.entries.last_mut().unwrap().value, true, 0));
        }

        let required = layout.reserved_bytes();
        if required > self.budget {
            return Err("Video blur layout exceeds scratch cache budget".into());
        }

        let mut evicted = 0;
        while self.entries.len() >= self.max_layouts || self.reserved > self.budget - required {
            let old = self.entries.remove(0);
            self.reserved -= old.layout.reserved_bytes();
            drop(old);
            evicted += 1;
        }
        let value = create()?;
        self.entries.push(Entry { layout, value });
        self.reserved += required;
        Ok((&mut self.entries.last_mut().unwrap().value, false, evicted))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{cell::Cell, rc::Rc};

    fn small(w: u32, h: u32) -> BlurLayout {
        BlurLayout::new((w, h), (w, h)).unwrap()
    }

    #[test]
    fn reserves_lazy_grade_and_resized_surfaces() {
        assert_eq!(small(160,80).reserved_bytes(), 160 * 80 * 24);
        let hd = BlurLayout::new((1920,1080), (540,304)).unwrap();
        assert_eq!(hd.reserved_bytes(), 540 * 304 * 24 + 1920 * 1080 * 8);
        assert!(BlurLayout::new((0,80), (0,80)).is_err());
        assert!(BlurLayout::new((160,80), (161,80)).is_err());
        assert!(BlurLayout::new((1921,1080), (540,304)).is_err());
        assert!(BlurLayout::new((1920,1080), (541,304)).is_err());
    }

    #[test]
    fn alternating_layouts_reuse_with_two_entries_but_not_one() {
        let layouts = [small(160,80), small(80,160)];
        for limit in [1, 2] {
            let mut cache = BlurScratchCache::new(limit, EXPERIMENTAL_BUDGET_BYTES).unwrap();
            let mut allocations = 0;
            let mut hits = 0;
            let mut evictions = 0;
            for index in 0..7200 {
                let layout = layouts[index % 2];
                let (_, hit, evicted) = cache.get_or_try_insert(layout, || {
                    allocations += 1;
                    Ok(())
                }).unwrap();
                hits += usize::from(hit);
                evictions += evicted;
                assert!(cache.len() <= limit);
                assert!(cache.reserved_bytes() <= EXPERIMENTAL_BUDGET_BYTES);
            }
            assert_eq!((allocations, hits, evictions),
                if limit == 1 { (7200, 0, 7199) } else { (2, 7198, 0) });
            cache.clear();
            assert!(cache.is_empty());
            assert_eq!(cache.reserved_bytes(), 0);
        }
    }

    #[test]
    fn hit_updates_lru_and_budget_can_evict_before_entry_limit() {
        let a = small(160,80);
        let b = small(80,160);
        let c = small(128,100);
        let mut cache = BlurScratchCache::new(2, a.reserved_bytes()*2).unwrap();
        cache.get_or_try_insert(a, || Ok(1)).unwrap();
        cache.get_or_try_insert(b, || Ok(2)).unwrap();
        assert!(cache.get_or_try_insert(a, || panic!("cache hit allocated")).unwrap().1);
        assert_eq!(cache.get_or_try_insert(c, || Ok(3)).unwrap().2, 1);
        assert!(cache.get_or_try_insert(a, || panic!("recent entry was evicted")).unwrap().1);
        assert!(!cache.get_or_try_insert(b, || Ok(4)).unwrap().1);

        let mut cache = BlurScratchCache::new(2, a.reserved_bytes()).unwrap();
        cache.get_or_try_insert(a, || Ok(())).unwrap();
        assert_eq!(cache.get_or_try_insert(b, || Ok(())).unwrap().2, 1);
        assert_eq!(cache.len(), 1);
    }

    struct Tracked(Rc<Cell<usize>>);
    impl Drop for Tracked {
        fn drop(&mut self) { self.0.set(self.0.get()+1); }
    }

    #[test]
    fn drops_before_allocating_and_survives_failed_or_oversized_request() {
        let a = small(160,80);
        let b = small(80,160);
        let drops = Rc::new(Cell::new(0));
        let mut cache = BlurScratchCache::new(1, a.reserved_bytes()).unwrap();
        cache.get_or_try_insert(a, || Ok(Tracked(drops.clone()))).unwrap();
        assert!(cache.get_or_try_insert(small(200,100), || panic!("oversized allocation")).is_err());
        assert_eq!(drops.get(), 0);
        assert_eq!(cache.reserved_bytes(), a.reserved_bytes());
        assert!(cache.get_or_try_insert(b, || {
            assert_eq!(drops.get(), 1);
            Err("allocation failed".into())
        }).is_err());
        assert!(cache.is_empty());
        assert_eq!(cache.reserved_bytes(), 0);
        cache.get_or_try_insert(b, || Ok(Tracked(drops.clone()))).unwrap();
        cache.clear();
        cache.clear();
        assert_eq!(drops.get(), 2);
        assert_eq!(cache.reserved_bytes(), 0);
    }

    #[test]
    fn two_hd_layouts_cannot_exceed_candidate_budget() {
        let a = BlurLayout::new((1920,1080), (540,304)).unwrap();
        let b = BlurLayout::new((1600,900), (540,304)).unwrap();
        let mut cache = BlurScratchCache::new(2, EXPERIMENTAL_BUDGET_BYTES).unwrap();
        cache.get_or_try_insert(a, || Ok(())).unwrap();
        assert_eq!(cache.get_or_try_insert(b, || Ok(())).unwrap().2, 1);
        assert_eq!(cache.len(), 1);
        assert!(cache.reserved_bytes() <= EXPERIMENTAL_BUDGET_BYTES);
        assert!(BlurScratchCache::<()>::new(0, EXPERIMENTAL_BUDGET_BYTES).is_err());
        assert!(BlurScratchCache::<()>::new(3, EXPERIMENTAL_BUDGET_BYTES).is_err());
        assert!(BlurScratchCache::<()>::new(2, EXPERIMENTAL_BUDGET_BYTES+1).is_err());
    }
}
