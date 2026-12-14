//! Observed passage gaps at the player's pit-exit lap distance.
use crate::pit_loss::distance;
use std::{collections::VecDeque, sync::Arc};

#[derive(Clone)]
struct Sample {
    clock: u64,
    metres: [Option<f64>; 24],
    surface: Option<bool>,
}

fn passage(a: &Sample, b: &Sample, slot: usize, line: f64) -> Option<u64> {
    let (x, y) = (a.metres[slot]?, b.metres[slot]?);
    let dt = b.clock.checked_sub(a.clock)?;
    // Bound interpolation to nearby packets and physically continuous movement.
    if dt == 0 || dt > 350 || y <= x || x > line || line > y || y - x > 2.0 + 0.12 * dt as f64 {
        return None;
    }
    Some(a.clock + ((line - x) / (y - x) * dt as f64).round() as u64)
}

#[derive(Clone)]
pub(crate) struct Exit {
    pub at: u64,
    frame: u32,
    pub rank: u8,
    pub ahead: Option<usize>,
    pub behind: Option<usize>,
    pub front_ms: Option<u64>,
    pub rear_ms: Option<u64>,
    rear_frame: Option<u32>,
    pub waiting: bool,
    clock: u64,
    line: f64,
}

#[derive(Clone, Default)]
pub(crate) struct ExitTiming {
    history: Arc<VecDeque<Arc<Sample>>>,
    previous: Option<Sample>,
    pub exits: Vec<Exit>,
}

impl ExitTiming {
    /// Relative time at the trailing car's current distance, derived from a
    /// prior on-track crossing. No crossing is inferred through a pit, packet
    /// outage, reset, change of player or a gap of a full lap.
    pub fn observed_gaps(&self, player: usize, now: u64, length: u16) -> Vec<(usize, i32)> {
        let Some(current) = self.previous.as_ref().filter(|p| p.clock == now) else {
            return vec![];
        };
        let Some(from) = current.metres.get(player).copied().flatten() else {
            return vec![];
        };
        let mut gaps = Vec::new();
        for (slot, position) in current.metres.iter().enumerate() {
            let Some(at) = *position else {
                continue;
            };
            if slot == player || (from - at).abs() >= f64::from(length) {
                continue;
            }
            let (ahead, line, sign) = if at < from {
                (player, at, 1)
            } else {
                (slot, from, -1)
            };
            let mut right = current;
            for left in self.history.iter().rev() {
                if left.clock == right.clock {
                    continue;
                }
                let (Some(a), Some(b)) = (left.metres[ahead], right.metres[ahead]) else {
                    break;
                };
                let dt = right.clock.saturating_sub(left.clock);
                if !(1..=350).contains(&dt) || b < a || b - a > 2. + 0.12 * dt as f64 {
                    break;
                }
                if a <= line {
                    if let Some(t) = passage(left, right, ahead, line) {
                        gaps.push((slot, sign * (now - t) as i32));
                    }
                    break;
                }
                right = left;
            }
        }
        gaps
    }

    /// Median road travel time from each point 20 m further upstream of
    /// this measured pit exit. One continuous, already completed passage
    /// per car. Drop the tail as soon as fewer than two cars support it.
    pub fn road(&self, length: u16, exit: f64, wet: bool) -> Vec<u32> {
        let circuit = f64::from(length);
        if circuit <= 0. || !exit.is_finite() {
            return vec![];
        }
        let mut bins = vec![Vec::<u32>::new(); (usize::from(length) / 40).min(300)];
        for slot in 0..24 {
            let mut next = None;
            let mut target = None;
            let mut previous = None;
            let mut index = 0;
            for p in self.history.iter().rev() {
                let Some(a) = p.metres[slot].filter(|_| p.surface == Some(wet)) else {
                    if target.is_some() {
                        break;
                    }
                    next = None;
                    continue;
                };
                let Some((b, later)) = next.replace((a, p.as_ref())) else {
                    continue;
                };
                if target.is_none() {
                    let marker = exit + ((b - exit) / circuit).floor() * circuit;
                    if marker < a || marker > b {
                        continue;
                    }
                    let Some(at) = passage(p, later, slot, marker) else {
                        continue;
                    };
                    previous = Some(at);
                    target = Some(marker - 20.);
                }
                let Some(mut line) = target else {
                    break;
                };
                let dt = later.clock.saturating_sub(p.clock);
                if !(1..=350).contains(&dt) || b < a || b - a > 2. + 0.12 * dt as f64 {
                    break;
                }
                while a <= line && index < bins.len() {
                    let Some(at) = passage(p, later, slot, line) else {
                        break;
                    };
                    let elapsed = previous.replace(at).unwrap_or(at).saturating_sub(at);
                    if !(125..=4000).contains(&elapsed) {
                        break;
                    }
                    bins[index].push(elapsed as u32);
                    index += 1;
                    line -= 20.;
                }
                if a <= line || index == bins.len() {
                    break;
                }
                target = Some(line);
            }
        }
        let mut clock = 0;
        let mut result = vec![0];
        for mut group in bins.into_iter().take_while(|v| v.len() >= 2) {
            group.sort_unstable();
            clock += group[(group.len() - 1) / 2].midpoint(group[group.len() / 2]);
            result.push(clock);
        }
        result
    }

    pub fn rewind(&mut self, target: u32) {
        self.history = Default::default();
        self.previous = None;
        self.exits.retain(|e| e.frame <= target);
        for e in &mut self.exits {
            e.waiting = false;
            if e.rear_frame.is_some_and(|f| f > target) {
                e.rear_ms = None;
                e.rear_frame = None;
            }
        }
    }

    pub fn observe(
        &mut self,
        rows: &[u8],
        clock: u64,
        length: u16,
        frame: u32,
        exit: Option<(u64, usize)>,
        surface: Option<bool>,
    ) {
        let mut now = Sample {
            clock,
            metres: [None; 24],
            surface,
        };
        for (i, r) in rows.as_chunks::<57>().0.iter().enumerate() {
            if matches!(r[45], 2 | 3) && r[34] == 0 && r[46] == 0 && r[32] > 0 {
                now.metres[i] = distance(r, length);
            }
        }
        if self.previous.as_ref().is_some_and(|p| p.clock > clock) {
            self.history = Default::default();
            self.previous = None;
            if let Some(e) = self.exits.last_mut() {
                e.waiting = false;
            }
        }
        if let Some(e) = self.exits.last_mut().filter(|e| e.waiting) {
            let slot = e.behind.expect("waiting requires a rear neighbour");
            if let Some(at) = self
                .previous
                .as_ref()
                .and_then(|p| passage(p, &now, slot, e.line))
            {
                e.rear_ms = at.checked_sub(e.clock);
                e.rear_frame = Some(frame);
                e.waiting = false;
            } else if now.metres[slot].is_none_or(|d| d >= e.line) || exit.is_some() {
                e.waiting = false;
            }
        }
        if let Some((at, player)) = exit {
            let me = &rows[player * 57..];
            let neighbour = |rank| {
                rows.as_chunks::<57>()
                    .0
                    .iter()
                    .position(|r| rank > 0 && r[32] == rank && matches!(r[45], 2 | 3))
            };
            let (ahead, behind) = (neighbour(me[32] - 1), neighbour(me[32] + 1));
            let line = distance(me, length);
            let same_lap = |i: usize| rows[i * 57 + 33] == me[33];
            let front_ms = ahead.filter(|&i| same_lap(i)).and_then(|i| {
                let line = line?;
                let mut next = &now;
                if next.metres[i]? < line {
                    return None;
                }
                if next.metres[i]? == line {
                    return Some(0);
                }
                for prev in self.history.iter().rev() {
                    if prev.metres[i]? <= line {
                        return clock.checked_sub(passage(prev, next, i, line)?);
                    }
                    next = prev;
                }
                None
            });
            let rear = behind.filter(|&i| same_lap(i)).and_then(|i| now.metres[i]);
            let coincident = line.zip(rear).is_some_and(|(l, d)| l == d);
            self.exits.push(Exit {
                at,
                frame,
                rank: me[32],
                ahead,
                behind,
                front_ms,
                rear_ms: coincident.then_some(0),
                rear_frame: coincident.then_some(frame),
                waiting: line.zip(rear).is_some_and(|(l, d)| d < l),
                clock,
                line: line.unwrap_or_default(),
            });
        }
        // Ten observations per second suffice to bracket an earlier front-car
        // crossing. The pending rear car uses every accepted LapData packet.
        if self
            .history
            .back()
            .is_none_or(|p| clock.saturating_sub(p.clock) >= 100)
        {
            let history = Arc::make_mut(&mut self.history);
            while history
                .front()
                .is_some_and(|p| clock.saturating_sub(p.clock) > 180_000)
            {
                history.pop_front();
            }
            history.push_back(Arc::new(now.clone()));
        }
        self.previous = Some(now);
    }
}
#[cfg(test)]
mod tests {
    use super::*;

    fn packet(front: f32, back: f32) -> Vec<u8> {
        let mut rows = vec![0; 57 * 3];
        for (i, (row, d)) in rows
            .as_chunks_mut::<57>()
            .0
            .iter_mut()
            .zip([front, 100., back])
            .enumerate()
        {
            row[20..24].copy_from_slice(&d.to_le_bytes());
            row[32] = i as u8 + 1;
            row[33] = 2;
            row[45] = 2;
        }
        rows
    }
    #[test]
    fn recent_passage_clock_handles_both_sides_and_never_crosses_pit_or_rewind() {
        let mut m = ExitTiming::default();
        for i in 0..=40 {
            let d = i as f32 * 5.;
            let mut p = packet(d + 40., d - 40.);
            p[57 + 20..57 + 24].copy_from_slice(&d.to_le_bytes());
            m.observe(&p, 100 * u64::from(i), 5000, i, None, Some(false));
        }
        assert_eq!(m.observed_gaps(1, 4000, 5000), vec![(0, -800), (2, 800)]);
        assert!(m.observed_gaps(1, 4001, 5000).is_empty());
        let mut p = packet(245., 165.);
        p[57 + 20..57 + 24].copy_from_slice(&205f32.to_le_bytes());
        p[34] = 1;
        m.observe(&p, 4100, 5000, 41, None, Some(false));
        assert_eq!(m.observed_gaps(1, 4100, 5000), vec![(2, 800)]);
        m.rewind(35);
        assert!(m.observed_gaps(1, 4100, 5000).is_empty());
    }
    #[test]
    fn road_is_measured_before_the_exit_on_continuous_independent_paths() {
        let mut m = ExitTiming::default();
        for i in 0..=40 {
            let d = i as f32 * 5.;
            m.observe(
                &packet(d, d - 10.),
                100 * u64::from(i),
                5000,
                i,
                None,
                Some(false),
            );
        }
        // Two cars traversed the last 100 metres at 50 m/s.
        assert_eq!(
            &m.road(5000, 150., false)[..6],
            &[0, 400, 800, 1200, 1600, 2000]
        );
        assert_eq!(m.road(5000, 195., false), vec![0]);
        assert_eq!(m.road(5000, 150., true), vec![0]);
        m.rewind(20);
        assert_eq!(m.road(5000, 150., false), vec![0]);
    }

    #[test]
    fn road_rejects_teleports_lane_cars_and_a_gap_across_the_line() {
        for reason in 0..3 {
            let mut m = ExitTiming::default();
            for i in 0..=60 {
                let d = i as f32 * 4.;
                let mut p = packet(d, d);
                if reason == 0 && i > 25 {
                    p[2 * 57 + 34] = 1;
                }
                if reason == 1 && i == 30 {
                    p[2 * 57 + 20..2 * 57 + 24].copy_from_slice(&400f32.to_le_bytes());
                }
                let time = 100 * u64::from(i) + if reason == 2 && i >= 30 { 450 } else { 0 };
                m.observe(&p, time, 5000, i, None, Some(false));
            }
            assert_eq!(m.road(5000, 130., false), vec![0]);
        }
    }

    #[test]
    fn interpolates_past_and_future_and_freezes_the_exit_order() {
        let mut m = ExitTiming::default();
        m.observe(&packet(95., 75.), 100, 5000, 1, None, None);
        m.observe(&packet(105., 85.), 200, 5000, 2, None, None);
        m.observe(&packet(115., 95.), 300, 5000, 3, Some((800, 1)), None);
        assert_eq!(m.exits[0].front_ms, Some(150));
        assert!(m.exits[0].waiting);
        let mut later = packet(125., 105.);
        later[32] = 3;
        later[2 * 57 + 32] = 1;
        m.observe(&later, 400, 5000, 4, None, None);
        assert_eq!((m.exits[0].behind, m.exits[0].rear_ms), (Some(2), Some(50)));
        m.rewind(3);
        assert_eq!((m.exits[0].rear_ms, m.exits[0].waiting), (None, false));
        m.rewind(2);
        assert!(m.exits.is_empty());
    }
    #[test]
    fn missing_crossing_and_lapped_car_have_no_measured_gap() {
        let mut m = ExitTiming::default();
        let mut at_exit = packet(115., 95.);
        at_exit[33] = 3;
        m.observe(&at_exit, 1000, 5000, 5, Some((9000, 1)), None);
        m.observe(&packet(140., 125.), 1600, 5000, 6, None, None);
        assert_eq!(
            (m.exits[0].front_ms, m.exits[0].rear_ms, m.exits[0].waiting),
            (None, None, false)
        );
    }
}
