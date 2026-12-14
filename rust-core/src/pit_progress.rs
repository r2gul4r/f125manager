//! Live bounds on time already spent in the lane. Nothing here is a
//! decision or an observation of the eventual exit position.
use crate::pit_audit::Timing;

#[derive(Clone, Default)]
pub(crate) struct Watch {
    previous: Option<u64>,
    // Most packets have no active pit traffic. Store only running lane clocks.
    cars: Vec<Active>,
}

#[derive(Clone)]
struct Active {
    slot: usize,
    entry_ms: u64,
    entry_lap: u8,
    entry_gap: Option<(u8, i32)>,
    elapsed: u16,
    peak: u16,
    started: bool,
    in_box: bool,
    released: bool,
    audit: Timing,
    motion: Motion,
}

// Real travel outside the work timer and holds, in projected lap metres.
// Only already completed visits supply an exit marker or a launch time.
#[derive(Clone, Default)]
struct Motion {
    start: Option<f64>,
    sample: Option<(u64, f64)>,
    last_work: Option<(u64, f64)>,
    speeds: Vec<f64>,
    invalid: bool,
}

#[derive(Clone, Copy, Debug)]
pub(crate) struct Route {
    pub entry: f64, // metres relative to finish line, approach side
    pub exit: f64,  // metres relative to that same line
    pub moving: u64,
    pub coast: f64,  // projected metres per second at the limiter
    pub launch: u64, // moving time in excess of coasting after the stop
}

#[derive(Clone)]
pub(crate) struct Completed {
    pub holds: (u64, u64),
    pub route: Option<Route>,
    pub road: std::sync::Arc<Vec<u32>>,
}

impl Motion {
    fn record(&mut self, r: &[u8], now: u64, length: u16, working: bool) {
        let Some(at) = crate::pit_loss::distance(r, length) else {
            self.invalid = true;
            return;
        };
        self.start.get_or_insert(at);
        if working {
            self.last_work = Some((now, at));
        }
        let (last, d) = *self.sample.get_or_insert((now, at));
        let dt = now.saturating_sub(last);
        if dt >= 350 {
            if at < d - 1. || at - d > 1. + 0.13 * dt as f64 || self.speeds.len() >= 256 {
                self.invalid = true;
            } else if at > d {
                self.speeds.push((at - d) * 1000. / dt as f64);
            }
            self.sample = Some((now, at));
        }
    }

    fn finish(&self, now: u64, r: &[u8], length: u16, moving: u64, after: u64) -> Option<Route> {
        if self.invalid || self.speeds.len() < 4 {
            return None;
        }
        let end = crate::pit_loss::distance(r, length)?;
        let start = self.start?;
        let (last, position) = self.last_work?;
        let mut speeds = self.speeds.clone();
        let index = 3 * speeds.len() / 4;
        let coast = *speeds.select_nth_unstable_by(index, f64::total_cmp).1;
        let duration = now.checked_sub(last)?.checked_sub(after)?;
        let line = (start / f64::from(length)).ceil() * f64::from(length);
        if !(5.0..=45.).contains(&coast)
            || !(start..end).contains(&position)
            || end - start >= f64::from(length) * 0.5
            || !(1000..=65000).contains(&moving)
            || duration > moving
        {
            return None;
        }
        let launch = duration.saturating_sub(((end - position) * 1000. / coast).round() as u64);
        Some(Route {
            entry: start - line,
            exit: end - line,
            moving,
            coast,
            launch,
        })
    }
}

// Current lane timer, work timer, confirmed end of work, non-work slow intervals.
type Progress = (u16, u16, bool, Option<(u64, u64)>);

impl Watch {
    pub fn lap(&mut self, rows: &[u8], now: u64, length: u16, player: u8) {
        let continuous = self
            .previous
            .replace(now)
            .is_some_and(|v| now.checked_sub(v).is_some_and(|dt| dt <= 350));
        if !continuous {
            self.cars.clear();
        }
        let cars = rows.as_chunks::<57>().0;
        self.cars
            .retain(|v| cars.get(v.slot).is_some_and(|r| r[45] == 2 && r[46] == 1));
        for (slot, r) in cars
            .iter()
            .enumerate()
            .filter(|(_, r)| r[45] == 2 && r[46] == 1)
        {
            let elapsed = u16::from_le_bytes([r[47], r[48]]);
            let service = u16::from_le_bytes([r[49], r[50]]);
            if let Some(car) = self.cars.iter_mut().find(|c| c.slot == slot) {
                // A wrap, a partial stop after reconnect or a cut across a pause
                // must never turn a missing observation into a short clean stop.
                if elapsed < car.elapsed
                    || now
                        .saturating_sub(car.entry_ms)
                        .abs_diff(u64::from(elapsed))
                        > 350
                    || service > elapsed
                    || (service != 0 && service < car.peak)
                {
                    car.started = false;
                }
                car.elapsed = elapsed;
                car.in_box |= r[34] == 2;
                car.audit.lap(r, now, service);
                car.motion.record(r, now, length, service > car.peak);
                if service > car.peak {
                    car.peak = service;
                    car.released = false;
                } else if car.peak > 0 && (r[44] == 3 || (car.in_box && r[34] == 1)) {
                    // A plateau alone is not enough. Also require leaving the
                    // box area. The peak can stay visible until the lane exit.
                    car.released = true;
                }
            } else {
                let mut audit = Timing::new(Some(now));
                audit.lap(r, now, service);
                let mut motion = Motion::default();
                motion.record(r, now, length, false);
                // A rival may be finishing the previous lap. Save the last
                // simultaneous race gap before lane loss builds up, never a
                // gap based on the player's position during their own stop.
                let entry_gap = cars.get(usize::from(player)).and_then(|me| {
                    if me[45] != 2 || me[34] != 0 || me[46] != 0 {
                        return None;
                    }
                    let gap = crate::live::race_gap(rows, r)? as i32
                        - crate::live::race_gap(rows, me)? as i32;
                    Some((player, gap))
                });
                self.cars.push(Active {
                    slot,
                    entry_ms: now.saturating_sub(u64::from(elapsed)),
                    entry_lap: r[33],
                    entry_gap,
                    elapsed,
                    peak: service,
                    released: false,
                    in_box: r[34] == 2,
                    started: continuous && elapsed <= 350 && service == 0,
                    audit,
                    motion,
                });
            }
        }
    }

    pub fn speeds(&mut self, packet: &[u8], now: u64, stride: usize) {
        for car in &mut self.cars {
            let off = 29 + stride * car.slot;
            if let Some(speed) = packet.get(off..off + 2) {
                car.audit
                    .speed(now, u16::from_le_bytes([speed[0], speed[1]]));
            }
        }
    }

    pub fn progress(&self, slot: usize, now: u64) -> Option<Progress> {
        let car = self.cars.iter().find(|c| c.slot == slot && c.started)?;
        (self.previous == Some(now)).then(|| {
            (
                car.elapsed,
                car.peak,
                car.released,
                car.audit.holds_so_far(now, car.peak),
            )
        })
    }

    pub fn origin(&self, slot: usize, player: u8) -> Option<(u8, Option<i32>)> {
        let car = self.cars.iter().find(|c| c.slot == slot && c.started)?;
        let gap = car.entry_gap.filter(|(s, _)| *s == player).map(|(_, t)| t);
        Some((car.entry_lap, gap))
    }

    pub fn completed(
        &self,
        slot: usize,
        now: u64,
        service: u16,
        row: &[u8],
        length: u16,
    ) -> Option<Completed> {
        let car = self
            .cars
            .iter()
            .find(|c| c.slot == slot && c.started && c.peak == service)?;
        let d = car.audit.finish(now, service);
        let holds = d.holds?;
        let moving = d
            .lane?
            .checked_sub(holds.0 + holds.1 + u64::from(service))?;
        Some(Completed {
            holds,
            route: car.motion.finish(now, row, length, moving, holds.1),
            road: Default::default(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn entry_gap_precedes_lane_loss_and_follows_the_original_player_only() {
        let mut w = Watch::default();
        let mut rows = [0u8; 114];
        rows[32] = 1;
        rows[33] = 3;
        rows[45] = 2;
        rows[57 + 32] = 2;
        rows[57 + 33] = 2;
        rows[57 + 45] = 2;
        rows[57 + 17..57 + 19].copy_from_slice(&5849u16.to_le_bytes());
        w.lap(&rows, 900, 5000, 0);
        rows[57 + 46] = 1;
        w.lap(&rows, 1000, 5000, 0);
        rows[57 + 33] = 3;
        rows[57 + 17..57 + 19].copy_from_slice(&6100u16.to_le_bytes());
        rows[57 + 47] = 100;
        w.lap(&rows, 1100, 5000, 0);
        assert_eq!(w.origin(1, 0), Some((2, Some(5849))));
        assert_eq!(w.origin(1, 1), Some((2, None)));
        assert_eq!(w.origin(0, 0), None);
    }

    #[test]
    fn missing_partial_reversed_and_released_clocks() {
        let mut w = Watch::default();
        let mut r = [0u8; 57];
        r[45] = 2;
        w.lap(&r, 900, 5000, 0);
        r[46] = 1;
        let mut speeds = [0u8; 31];
        for t in (0..=4000_u16).step_by(100) {
            let at = 1000 + u64::from(t);
            r[47..49].copy_from_slice(&t.to_le_bytes());
            r[34] = if (500..3500).contains(&t) { 2 } else { 1 };
            r[49..51].copy_from_slice(&t.saturating_sub(700).min(2400).to_le_bytes());
            w.lap(&r, at, 5000, 0);
            speeds[29] = if (400..=3500).contains(&t) { 0 } else { 80 };
            w.speeds(&speeds, at, 60);
            if t == 3400 {
                assert_eq!(
                    w.progress(0, at),
                    Some((3400, 2400, false, Some((300, 300))))
                );
            }
        }
        assert_eq!(
            w.progress(0, 5000),
            Some((4000, 2400, true, Some((300, 400))))
        );
        assert_eq!(w.progress(0, 5001), None);
        let mut broken = w.clone();
        broken.lap(&r, 5600, 5000, 0);
        assert_eq!(broken.progress(0, 5600), None);
        r[47..49].copy_from_slice(&3999u16.to_le_bytes());
        w.lap(&r, 5100, 5000, 0);
        assert_eq!(w.progress(0, 5100), None);
        r[46] = 0;
        w.lap(&r, 5200, 5000, 0);
        assert_eq!(w.progress(0, 5200), None);
    }
}
