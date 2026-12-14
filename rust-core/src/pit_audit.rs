//! Measured work and stationary intervals. No feedback into Feed's pit-loss estimator.
//! The lane clock, service timer and the player's speed are independent signals.
use crate::pit_loss::LaneClock;

const MAX_GAP_MS: u64 = 350;
const CRAWL_KMH: u16 = 2;

#[derive(Default, Clone)]
pub(crate) struct Timing {
    lane: LaneClock,
    entry: Option<u64>,
    last_timer: Option<(u64, u16)>,
    timer_broken: bool,
    last_speed: Option<(u64, bool)>,
    speed_broken: bool,
    slow: Vec<(u64, u64)>,
}

#[derive(Default, Debug, PartialEq)]
pub(crate) struct Durations {
    pub lane: Option<u64>,
    pub verified_service: bool,
    /// Time at <= 2 km/h outside the operation. Multiple queues may occur.
    pub holds: Option<(u64, u64)>,
}

impl Timing {
    pub fn new(entry: Option<u64>) -> Self {
        Self {
            entry,
            ..Self::default()
        }
    }

    pub fn lap(&mut self, row: &[u8], ms: u64, service: u16) {
        self.lane.observe(row, ms);
        if service == 0 {
            return;
        }
        if let Some((last, prev)) = self.last_timer {
            if service == prev {
                return; // the game can keep reporting the peak after release
            }
            if ms < last
                || service < prev
                || (ms - last).abs_diff(u64::from(service - prev)) > MAX_GAP_MS
            {
                self.timer_broken = true;
            }
        } else if u64::from(service) > MAX_GAP_MS {
            self.timer_broken = true;
        }
        self.last_timer = Some((ms, service));
    }

    pub fn speed(&mut self, ms: u64, kmh: u16) {
        let Some(entry) = self.entry else { return };
        if self.speed_broken || ms < entry {
            return;
        }
        let slow = kmh <= CRAWL_KMH;
        let (prev, was_slow) = self
            .last_speed
            .replace((ms, slow))
            .unwrap_or((entry, false));
        if ms < prev || ms - prev > MAX_GAP_MS {
            self.speed_broken = true;
        } else if slow && was_slow && ms > prev {
            if let Some(segment) = self.slow.last_mut().filter(|s| s.1 == prev) {
                segment.1 = ms;
            } else if self.slow.len() < 128 {
                self.slow.push((prev, ms));
            } else {
                self.speed_broken = true;
            }
        }
    }

    /// Lower bounds up to the current game-clock tick. Never assign a future
    /// duration to a car still parked, or count timer time as queueing.
    pub fn holds_so_far(&self, now: u64, peak: u16) -> Option<(u64, u64)> {
        if peak != 0 {
            return self.finish(now, peak).holds;
        }
        let (last, _) = self.last_speed?;
        if self.speed_broken || self.last_timer.is_some() || now.checked_sub(last)? > MAX_GAP_MS {
            return None;
        }
        Some((self.slow.iter().map(|&(a, b)| b - a).sum(), 0))
    }

    pub fn finish(&self, exit: u64, peak: u16) -> Durations {
        let mut d = Durations::default();
        let Some(entry) = self.entry else { return d };
        d.lane = self.lane.elapsed(exit);
        let Some((end, timer)) = self.last_timer else {
            return d;
        };
        let Some(start) = end.checked_sub(u64::from(timer)) else {
            return d;
        };
        if self.timer_broken || peak != timer || start < entry || end > exit {
            return d;
        }
        d.verified_service = true;
        let Some((last, _)) = self.last_speed else {
            return d;
        };
        if self.speed_broken || last > exit || exit - last > MAX_GAP_MS {
            return d;
        }
        let (mut before, mut during, mut after) = (0, 0, 0);
        for &(low, high) in &self.slow {
            before += high.min(start).saturating_sub(low);
            during += high.min(end).saturating_sub(low.max(start));
            after += high.saturating_sub(low.max(end));
        }
        // A trace with no stationary phase is not evidence of zero waiting.
        if during > 0 && during + MAX_GAP_MS >= u64::from(timer) {
            d.holds = Some((before, after));
        }
        d
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn sample(missing: bool) -> Timing {
        let mut timer = Timing::new(Some(1000));
        let mut row = [0u8; 57];
        row[46] = 1;
        for ms in (1000..9000u64).step_by(100) {
            row[47..49].copy_from_slice(&((ms - 1000) as u16).to_le_bytes());
            timer.lap(&row, ms, ms.saturating_sub(3000).min(2500) as u16);
            if !missing || !(5800..6600).contains(&ms) {
                timer.speed(ms, if (2000..=7500).contains(&ms) { 1 } else { 60 });
            }
        }
        timer
    }
    #[test]
    fn release_and_queue_are_outside_the_timer() {
        let t = sample(false);
        assert_eq!(
            t.finish(9000, 2500),
            Durations {
                lane: Some(8000),
                verified_service: true,
                holds: Some((1000, 2000)),
            }
        );
        assert_eq!(sample(true).finish(9000, 2500).holds, None);
    }
    #[test]
    fn reject_partial_or_reversed_service_clocks() {
        let mut t = sample(false);
        t.lap(&[0; 57], 9000, 2000);
        assert!(!t.finish(9000, 2500).verified_service);
        assert_eq!(Timing::new(None).finish(9000, 0), Durations::default());
        let mut t = Timing::new(Some(0));
        t.lap(&[0; 57], 7000, 5500);
        assert!(!t.finish(8000, 5500).verified_service);
    }
}
