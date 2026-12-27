//! Compact slab storage for merged BGP path aliases keyed by network address.

use super::RteFlags;
use crate::arena::ShortId;
use crate::attrs::{Rta, RteSrc};
use crate::channel::Channel;
use bird_lib::NetAddr;
use smallvec::SmallVec;
use std::collections::HashMap;
use std::rc::Rc;

const NO_ALIAS: u32 = u32::MAX;

/// A BGP path merged into another stored route that shares the same resolved hostentry.
pub(crate) struct RteAlias {
    pub(crate) src: Rc<RteSrc>,
    pub(crate) primary: Rc<RteSrc>,
    /// Own stored attributes when `merge_keep_attrs` is enabled, or `None` to reuse primary's.
    pub(crate) attrs: Option<Rc<Rta>>,
    pub(crate) sender: ShortId<Channel>,
    pub(crate) flags: RteFlags,
}

enum AliasSlot {
    Used { alias: RteAlias, next: u32 },
    Free { next: u32 },
}

const _: () = assert!(size_of::<AliasSlot>() == 40);

/// Per-table alias map using a single contiguous slot slab instead of one `Vec` per prefix.
pub(crate) struct Aliases {
    heads: HashMap<NetAddr, u32>,
    slots: Vec<AliasSlot>,
    free_head: u32,
    count: u32,
}

impl Default for Aliases {
    fn default() -> Self {
        Self { heads: HashMap::new(), slots: Vec::new(), free_head: NO_ALIAS, count: 0 }
    }
}

impl Aliases {
    #[inline]
    pub(crate) fn len(&self) -> u32 {
        self.count
    }

    #[inline]
    pub(crate) fn is_empty(&self) -> bool {
        self.count == 0
    }

    #[inline]
    pub(crate) fn has_net(&self, n: &NetAddr) -> bool {
        self.count > 0 && self.heads.contains_key(n)
    }

    pub(crate) fn has_for(&self, n: &NetAddr, primary: &Rc<RteSrc>) -> bool {
        if self.count == 0 {
            return false;
        }
        let Some(&mut_head) = self.heads.get(n) else { return false };
        let mut cur = mut_head;
        while cur != NO_ALIAS {
            match &self.slots[cur as usize] {
                AliasSlot::Used { alias, next } => {
                    if Rc::ptr_eq(&alias.primary, primary) {
                        return true;
                    }
                    cur = *next;
                }
                AliasSlot::Free { .. } => unreachable!("free slot in alias chain"),
            }
        }
        false
    }

    pub(crate) fn count_for(&self, n: &NetAddr, primary: &Rc<RteSrc>) -> usize {
        if self.count == 0 {
            return 0;
        }
        let Some(&head) = self.heads.get(n) else { return 0 };
        let mut cur = head;
        let mut total = 0;
        while cur != NO_ALIAS {
            match &self.slots[cur as usize] {
                AliasSlot::Used { alias, next } => {
                    if Rc::ptr_eq(&alias.primary, primary) {
                        total += 1;
                    }
                    cur = *next;
                }
                AliasSlot::Free { .. } => unreachable!("free slot in alias chain"),
            }
        }
        total
    }

    pub(crate) fn any_net(&self, n: &NetAddr, mut f: impl FnMut(&RteAlias) -> bool) -> bool {
        if self.count == 0 {
            return false;
        }
        let Some(&head) = self.heads.get(n) else { return false };
        let mut cur = head;
        while cur != NO_ALIAS {
            match &self.slots[cur as usize] {
                AliasSlot::Used { alias, next } => {
                    if f(alias) {
                        return true;
                    }
                    cur = *next;
                }
                AliasSlot::Free { .. } => unreachable!("free slot in alias chain"),
            }
        }
        false
    }

    fn alloc_slot(&mut self, alias: RteAlias, next: u32) -> u32 {
        if self.free_head != NO_ALIAS {
            let idx = self.free_head;
            let old = std::mem::replace(&mut self.slots[idx as usize], AliasSlot::Used { alias, next });
            self.free_head = match old {
                AliasSlot::Free { next: free_next } => free_next,
                AliasSlot::Used { .. } => unreachable!("used slot on free list"),
            };
            idx
        } else {
            let idx = u32::try_from(self.slots.len()).expect("alias slab overflow");
            self.slots.push(AliasSlot::Used { alias, next });
            idx
        }
    }

    fn free_slot(&mut self, idx: u32) -> (RteAlias, u32) {
        let old = std::mem::replace(&mut self.slots[idx as usize], AliasSlot::Free { next: self.free_head });
        self.free_head = idx;
        match old {
            AliasSlot::Used { alias, next } => (alias, next),
            AliasSlot::Free { .. } => unreachable!("double free in alias slab"),
        }
    }

    pub(crate) fn push(&mut self, n: &NetAddr, alias: RteAlias) {
        if let Some(head) = self.heads.get_mut(n) {
            let prev = *head;
            let idx = if self.free_head != NO_ALIAS {
                let idx = self.free_head;
                let old =
                    std::mem::replace(&mut self.slots[idx as usize], AliasSlot::Used { alias, next: prev });
                self.free_head = match old {
                    AliasSlot::Free { next: free_next } => free_next,
                    AliasSlot::Used { .. } => unreachable!("used slot on free list"),
                };
                idx
            } else {
                let idx = u32::try_from(self.slots.len()).expect("alias slab overflow");
                self.slots.push(AliasSlot::Used { alias, next: prev });
                idx
            };
            *self.heads.get_mut(n).expect("head vanished") = idx;
        } else {
            let idx = self.alloc_slot(alias, NO_ALIAS);
            self.heads.insert(n.clone(), idx);
        }
        self.count = self.count.saturating_add(1);
    }

    pub(crate) fn take_src(&mut self, n: &NetAddr, src: &Rc<RteSrc>) -> Option<RteAlias> {
        if self.count == 0 {
            return None;
        }
        let head = *self.heads.get(n)?;
        let mut prev = NO_ALIAS;
        let mut cur = head;
        while cur != NO_ALIAS {
            let (matched, next) = match &self.slots[cur as usize] {
                AliasSlot::Used { alias, next } => (Rc::ptr_eq(&alias.src, src), *next),
                AliasSlot::Free { .. } => unreachable!("free slot in alias chain"),
            };
            if matched {
                let (alias, next) = self.free_slot(cur);
                if prev == NO_ALIAS {
                    if next == NO_ALIAS {
                        self.heads.remove(n);
                    } else {
                        self.heads.insert(n.clone(), next);
                    }
                } else if let AliasSlot::Used { next: prev_next, .. } = &mut self.slots[prev as usize] {
                    *prev_next = next;
                } else {
                    unreachable!("free prev slot in alias chain");
                }
                self.count = self.count.saturating_sub(1);
                return Some(alias);
            }
            prev = cur;
            cur = next;
        }
        None
    }

    pub(crate) fn take_primary(&mut self, n: &NetAddr, primary: &Rc<RteSrc>) -> SmallVec<[RteAlias; 4]> {
        let mut taken = SmallVec::new();
        if self.count == 0 {
            return taken;
        }
        let Some(&head) = self.heads.get(n) else { return taken };
        let mut new_head = head;
        let mut prev = NO_ALIAS;
        let mut cur = head;
        while cur != NO_ALIAS {
            let (matched, next) = match &self.slots[cur as usize] {
                AliasSlot::Used { alias, next } => (Rc::ptr_eq(&alias.primary, primary), *next),
                AliasSlot::Free { .. } => unreachable!("free slot in alias chain"),
            };
            if matched {
                let (alias, _) = self.free_slot(cur);
                taken.push(alias);
                self.count = self.count.saturating_sub(1);
                if prev == NO_ALIAS {
                    new_head = next;
                } else if let AliasSlot::Used { next: prev_next, .. } = &mut self.slots[prev as usize] {
                    *prev_next = next;
                } else {
                    unreachable!("free prev slot in alias chain");
                }
            } else {
                prev = cur;
            }
            cur = next;
        }
        if new_head == NO_ALIAS {
            self.heads.remove(n);
        } else if new_head != head {
            *self.heads.get_mut(n).expect("head present") = new_head;
        }
        taken
    }

    pub(crate) fn reparent(&mut self, n: &NetAddr, old_primary: &Rc<RteSrc>, new_primary: &Rc<RteSrc>) {
        if self.count == 0 {
            return;
        }
        let Some(&head) = self.heads.get(n) else { return };
        let mut cur = head;
        while cur != NO_ALIAS {
            match &mut self.slots[cur as usize] {
                AliasSlot::Used { alias, next } => {
                    if Rc::ptr_eq(&alias.primary, old_primary) {
                        alias.primary = new_primary.clone();
                    }
                    cur = *next;
                }
                AliasSlot::Free { .. } => unreachable!("free slot in alias chain"),
            }
        }
    }

    pub(crate) fn retain_net(&mut self, n: &NetAddr, mut keep: impl FnMut(&RteAlias) -> bool) -> u32 {
        if self.count == 0 {
            return 0;
        }
        let Some(&head) = self.heads.get(n) else { return 0 };
        let mut new_head = head;
        let mut prev = NO_ALIAS;
        let mut cur = head;
        let mut removed = 0u32;
        while cur != NO_ALIAS {
            let (should_keep, next) = match &self.slots[cur as usize] {
                AliasSlot::Used { alias, next } => (keep(alias), *next),
                AliasSlot::Free { .. } => unreachable!("free slot in alias chain"),
            };
            if !should_keep {
                let _ = self.free_slot(cur);
                removed += 1;
                self.count = self.count.saturating_sub(1);
                if prev == NO_ALIAS {
                    new_head = next;
                } else if let AliasSlot::Used { next: prev_next, .. } = &mut self.slots[prev as usize] {
                    *prev_next = next;
                } else {
                    unreachable!("free prev slot in alias chain");
                }
            } else {
                prev = cur;
            }
            cur = next;
        }
        if new_head == NO_ALIAS {
            self.heads.remove(n);
        } else if new_head != head {
            *self.heads.get_mut(n).expect("head present") = new_head;
        }
        removed
    }

    pub(crate) fn iter_mut(&mut self) -> impl Iterator<Item = &mut RteAlias> {
        self.slots.iter_mut().filter_map(|slot| match slot {
            AliasSlot::Used { alias, .. } => Some(alias),
            AliasSlot::Free { .. } => None,
        })
    }

    pub(crate) fn clear(&mut self) {
        self.heads.clear();
        self.slots.clear();
        self.free_head = NO_ALIAS;
        self.count = 0;
    }

    pub(crate) fn compact(&mut self) {
        if self.count == 0 {
            self.clear();
            self.heads.shrink_to_fit();
            self.slots.shrink_to_fit();
        } else if crate::is_sparse(self.heads.len(), self.heads.capacity()) {
            self.heads.shrink_to_fit();
        }
    }

    pub(crate) fn mem_size(&self) -> usize {
        self.heads.capacity() * (size_of::<(NetAddr, u32)>() + 1)
            + self.slots.capacity() * size_of::<AliasSlot>()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::proto::ProtoId;
    use bird_lib::Ip4;
    use std::cell::RefCell;

    fn fake_src(private_id: u64) -> Rc<RteSrc> {
        Rc::new(RteSrc {
            proto: ProtoId::NONE,
            class: &crate::testutil::DUMMY,
            private_id,
            global_id: private_id as u32,
            info: RefCell::new(None),
            proto_name: RefCell::new("test".into()),
        })
    }

    fn alias(src: &Rc<RteSrc>, primary: &Rc<RteSrc>, flags: RteFlags) -> RteAlias {
        RteAlias {
            src: src.clone(),
            primary: primary.clone(),
            attrs: None,
            sender: ShortId::NONE,
            flags,
        }
    }

    #[test]
    fn slab_push_take_reparent_retain_reuse_compact() {
        let n1 = NetAddr::ip4(Ip4::new(10, 0, 1, 0), 24);
        let n2 = NetAddr::ip4(Ip4::new(10, 0, 2, 0), 24);
        let p1 = fake_src(1);
        let p2 = fake_src(2);
        let s1 = fake_src(11);
        let s2 = fake_src(12);
        let s3 = fake_src(13);

        let mut a = Aliases::default();
        assert!(a.is_empty());
        assert_eq!(a.len(), 0);
        assert!(!a.has_net(&n1));

        a.push(&n1, alias(&s1, &p1, RteFlags::empty()));
        a.push(&n1, alias(&s2, &p1, RteFlags::STALE));
        a.push(&n2, alias(&s3, &p2, RteFlags::empty()));
        assert_eq!(a.len(), 3);
        assert!(a.has_net(&n1) && a.has_for(&n1, &p1) && !a.has_for(&n1, &p2));
        assert_eq!(a.count_for(&n1, &p1), 2);
        assert!(a.any_net(&n1, |x| x.flags.contains(RteFlags::STALE)));
        assert!(a.mem_size() > 0);

        // take_src removes head/middle cleanly and frees a slot for reuse.
        let taken = a.take_src(&n1, &s2).unwrap();
        assert!(Rc::ptr_eq(&taken.src, &s2));
        assert_eq!(a.len(), 2);
        assert_eq!(a.slots.len(), 3);
        a.push(&n1, alias(&s2, &p2, RteFlags::empty()));
        assert_eq!(a.len(), 3);
        assert_eq!(a.slots.len(), 3, "freed slot must be reused");

        // reparent updates only matching primary.
        a.reparent(&n1, &p1, &p2);
        assert!(!a.has_for(&n1, &p1));
        assert_eq!(a.count_for(&n1, &p2), 2);

        // take_primary clears network key when empty.
        let drained = a.take_primary(&n1, &p2);
        assert_eq!(drained.len(), 2);
        assert!(!a.has_net(&n1));
        assert_eq!(a.len(), 1);

        // iter_mut marks remaining alias on n2, retain_net removes it.
        for x in a.iter_mut() {
            x.flags |= RteFlags::DISCARD;
        }
        assert_eq!(a.retain_net(&n2, |x| !x.flags.contains(RteFlags::DISCARD)), 1);
        assert!(!a.has_net(&n2));
        assert!(a.is_empty());

        a.compact();
        assert_eq!(a.slots.capacity(), 0);
        assert_eq!(a.heads.capacity(), 0);
    }
}
