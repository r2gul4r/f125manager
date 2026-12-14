//! Bounded, current-session observations. Only completed green laps leave
//! this reducer. UI event selection and strategy evidence are independent.
use crate::live::{split, u32_at};
use pyo3::{prelude::*, types::PyDict};
use std::collections::BTreeMap;

const CARS: usize = 24;
const HISTORY: u8 = 10;

#[derive(Default, Clone, Copy)]
struct Run {
    rank: u8,
    interval: u32,
    warnings: u8,
    overtook: u32,
    clean: bool,
}

#[derive(Default, Clone)]
struct Lap {
    runs: [Run; CARS],
    ranks: [u8; CARS],
    player: Sensors,
}

#[derive(Default, Clone)]
struct Sensors {
    first_c: Option<f32>,
    last_c: Option<f32>,
    energy: Option<f32>,
    harvested: f32,
    temperature_frames: u32,
    status_frames: u32,
    slip: f64,
    wheels: u32,
    boost: u32,
    modes: u32,
}

#[derive(Default, Clone)]
pub(crate) struct Evidence {
    laps: BTreeMap<u8, Lap>,
    current: [u8; CARS],
    player: Option<u8>,
    time: Option<u64>,
    surface: Option<u8>,
}

// Slot, lap and actual outcome of a one-second battle. Require both drivers
// on the racing surface for the entire lap and official start-of-lap ranks.
type Battle = (u8, usize, usize, bool);

impl Evidence {
    pub fn timing(
        &mut self,
        packet: &[u8],
        rows: &[u8],
        clock: u64,
        session: &[u8],
        caution: bool,
    ) {
        let surface = session[29];
        if !matches!(session[35], 15..=17 | 19 | 20) || session[44] != 0 || surface > 5 {
            if self.time.is_some() {
                *self = Self::default();
            }
            return;
        }
        if self
            .time
            .is_some_and(|last| clock.checked_sub(last).is_none_or(|d| d > 2000))
            || self.player != Some(packet[27])
            || self.surface != Some(surface)
        {
            *self = Self::default();
        }
        self.player = Some(packet[27]);
        self.surface = Some(surface);
        self.time = Some(clock);
        let mut leader = 0;
        for (slot, row) in rows.as_chunks::<57>().0.iter().enumerate() {
            let lap = row[33];
            if lap == 0 || lap > session[32] || row[45] != 2 {
                if let Some(old) = self.laps.get_mut(&self.current[slot]) {
                    old.runs[slot].clean = false;
                }
                self.current[slot] = 0;
                continue;
            }
            leader = leader.max(lap);
            let prior = std::mem::replace(&mut self.current[slot], lap);
            let run = &mut self.laps.entry(lap).or_default().runs[slot];
            if prior != lap {
                *run = Run {
                    rank: row[32],
                    interval: split(row, 14),
                    warnings: row[40],
                    clean: prior > 0 && prior.checked_add(1) == Some(lap) && u32_at(row, 4) <= 2000,
                    ..Default::default()
                };
            }
            run.clean &= !caution
                && row[34] == 0
                && row[46] == 0
                && row[37] == 0
                && row[40] == run.warnings
                && matches!(row[44], 1 | 4);
        }
        if let Some(first) = self.laps.keys().next().copied() {
            if first < leader.saturating_sub(HISTORY) {
                self.laps
                    .retain(|&lap, _| lap >= leader.saturating_sub(HISTORY));
            }
        }
    }

    pub fn positions(&mut self, b: &[u8], slots: usize) {
        // ID 15 may be split across two packets in the same overall frame.
        // Index zero is the grid. Never create a lap from an advertised row.
        for (offset, ranks) in b[31..].chunks_exact(slots).take(b[29] as usize).enumerate() {
            let Some(lap) = b[30].checked_add(offset as u8 + 1) else {
                break;
            };
            let Some(known) = self.laps.get_mut(&lap) else {
                continue;
            };
            if ranks.iter().all(|&v| v as usize <= slots) {
                known.ranks[..slots].copy_from_slice(ranks);
            }
        }
    }

    pub fn event(&mut self, b: &[u8], slots: usize) {
        let (a, b_slot) = (b[33] as usize, b[34] as usize);
        if a == b_slot || a >= slots || b_slot >= slots || self.time.is_none() {
            return;
        }
        let clock = f32::from_bits(u32_at(b, 15)) * 1000.;
        if !clock.is_finite() || (clock - self.time.unwrap_or_default() as f32).abs() > 1000. {
            return;
        }
        if &b[29..33] == b"COLL" {
            for i in [a, b_slot] {
                if let Some(lap) = self.laps.get_mut(&self.current[i]) {
                    lap.runs[i].clean = false;
                }
            }
        } else if self.current[a] == self.current[b_slot] {
            if let Some(lap) = self.laps.get_mut(&self.current[a]) {
                lap.runs[a].overtook |= 1 << b_slot;
            }
        }
    }

    pub fn sensors(&mut self, packet: &[u8], modern: bool) {
        let slot = usize::from(packet[27]);
        let Some(clock) = self.time else { return };
        if Some(packet[27]) != self.player || slot >= if modern { 24 } else { 22 } {
            return;
        }
        let now = f32::from_bits(u32_at(packet, 15)) * 1000.;
        if !now.is_finite() || !(0.0..=500.0).contains(&(now - clock as f32).round()) {
            return;
        }
        let Some(lap) = self.laps.get_mut(&self.current[slot]) else {
            return;
        };
        if !lap.runs[slot].clean {
            return;
        }
        let s = &mut lap.player;
        match packet[6] {
            6 => {
                let at = 63 + slot * if modern { 59 } else { 60 };
                let temps = &packet[at..at + 4];
                if temps.iter().all(|t| (1..=200).contains(t)) {
                    s.temperature_frames = s.temperature_frames.saturating_add(1);
                    let mean = temps.iter().map(|&v| v as f32).sum::<f32>() / 4.;
                    s.first_c.get_or_insert(mean);
                    s.last_c = Some(mean);
                }
            }
            7 => {
                let at = if modern {
                    83 + slot * 59
                } else {
                    79 + slot * 55
                };
                let joules = f32::from_bits(u32_at(packet, at));
                let base = slot * if modern { 59 } else { 55 };
                let k = f32::from_bits(u32_at(packet, base + 71));
                let h = f32::from_bits(u32_at(packet, base + 75));
                if [joules, k, h]
                    .into_iter()
                    .all(|v| (0.0..=100_000_000.).contains(&v))
                {
                    s.status_frames = s.status_frames.saturating_add(1);
                    s.harvested = s.harvested.max(k + h);
                    s.energy = Some(s.energy.unwrap_or_default().max(joules));
                }
            }
            13 => {
                let ratios =
                    [93, 97, 101, 105].map(|off| f32::from_bits(u32_at(packet, off)).abs());
                if ratios.iter().all(|v| v.is_finite() && *v <= 100.) {
                    s.slip += f64::from(ratios.into_iter().fold(0.0, f32::max));
                    s.wheels = s.wheels.saturating_add(1);
                }
            }
            16 if modern => {
                let off = 29 + slot * 10;
                if packet[off + 8] == 1 && packet[off + 5] <= 1 {
                    s.boost = s.boost.saturating_add(u32::from(packet[off + 5]));
                    s.modes = s.modes.saturating_add(1);
                }
            }
            _ => (),
        }
    }

    fn battles(&self) -> Vec<Battle> {
        let mut out = vec![];
        for (&n, lap) in &self.laps {
            let Some(next) = n.checked_add(1).and_then(|n| self.laps.get(&n)) else {
                continue;
            };
            for (i, r) in lap.runs.iter().enumerate() {
                if !r.clean
                    || r.rank < 2
                    || lap.ranks[i] != r.rank
                    || !(1..=1000).contains(&r.interval)
                    || self.current[i] <= n
                    || next.ranks[i] == 0
                {
                    continue;
                }
                let Some(j) = lap.ranks.iter().position(|&pos| pos == r.rank - 1) else {
                    continue;
                };
                if !lap.runs[j].clean
                    || lap.runs[j].rank != lap.ranks[j]
                    || self.current[j] <= n
                    || next.ranks[j] == 0
                {
                    continue;
                }
                let passed = next.ranks[i] < next.ranks[j];
                let held = next.ranks[i] == next.ranks[j] + 1
                    && (1..=1000).contains(&next.runs[i].interval);
                // A missing event, dropped position, or the other car driving
                // away cannot be counted as a failed attempt.
                if (passed || held) && passed == (r.overtook & (1 << j) != 0) {
                    out.push((n, i, j, passed));
                }
            }
        }
        out
    }

    pub fn render(&self, d: &Bound<'_, PyDict>) -> PyResult<()> {
        let Some(slot) = self.player.map(usize::from).filter(|i| *i < CARS) else {
            return Ok(());
        };
        let mut sensors = vec![];
        let mut clear = vec![];
        for (&n, lap) in &self.laps {
            for (i, r) in lap.runs.iter().enumerate() {
                if n < self.current[i]
                    && r.clean
                    && r.overtook == 0
                    && r.rank > 0
                    && lap.ranks[i] == r.rank
                    && (r.rank == 1 || r.interval > 1000)
                {
                    clear.push((i, n));
                }
            }
            if n >= self.current[slot] || !lap.runs[slot].clean {
                continue;
            }
            let s = &lap.player;
            // A single packet or a late first frame cannot represent a lap.
            // Even the lowest supported streaming rate gives many samples.
            let enough = 30;
            sensors.push((
                n,
                s.first_c.filter(|_| s.temperature_frames >= enough),
                s.last_c.filter(|_| s.temperature_frames >= enough),
                s.energy
                    .filter(|_| s.status_frames >= enough)
                    .map(|j| j - s.harvested),
                (s.wheels >= enough).then(|| s.slip / f64::from(s.wheels)),
                (s.modes >= enough).then(|| f64::from(s.boost) / f64::from(s.modes)),
            ));
        }
        d.set_item("cleanBattles", self.battles())?;
        d.set_item("clearRaceLaps", clear)?;
        d.set_item("driverLapSensors", sensors)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn timing(
        e: &mut Evidence,
        lap: u8,
        stamp: u64,
        swap: bool,
        caution: bool,
        dirty: Option<usize>,
    ) {
        let mut session = [0; 46];
        session[32] = 30;
        session[35] = 15;
        let mut b = [0; 29];
        b[27] = 2;
        let mut rows = [[0; 57]; 3];
        for (i, row) in rows.iter_mut().enumerate() {
            row[32] = if swap && i < 2 {
                2 - i as u8
            } else {
                i as u8 + 1
            };
            row[33] = lap;
            row[44] = 4;
            row[45] = 2;
            if row[32] == 2 {
                row[14..16].copy_from_slice(&600u16.to_le_bytes());
            }
        }
        if let Some(field) = dirty {
            rows[1][field] = 1;
        }
        e.timing(&b, rows.as_flattened(), stamp, &session, caution);
    }

    fn fight(event: &[u8; 4], passed: bool, caution: bool, dirty: Option<usize>) -> Evidence {
        let mut e = Evidence::default();
        timing(&mut e, 1, 1000, false, false, None);
        timing(&mut e, 2, 2000, false, false, None);
        timing(&mut e, 2, 3000, false, caution, dirty);
        let mut packet = [0; 45];
        packet[15..19].copy_from_slice(&3f32.to_le_bytes());
        packet[29..33].copy_from_slice(event);
        packet[33] = 1;
        if event == b"OVTK" || event == b"COLL" {
            e.event(&packet, 3);
            e.event(&packet, 3);
        }
        timing(&mut e, 3, 4000, passed, false, None);
        let mut pos = [0; 34];
        pos[29] = 1;
        pos[30] = 1;
        pos[31..].copy_from_slice(&[1, 2, 3]);
        e.positions(&pos, 3);
        assert!(e.battles().is_empty());
        pos[30] = 2;
        if passed {
            pos[31..].copy_from_slice(&[2, 1, 3]);
        }
        e.positions(&pos, 3);
        e
    }

    #[test]
    fn needs_agreeing_ranks_and_events_even_for_two_other_cars() {
        let mut e = fight(b"OVTK", true, false, None);
        assert_eq!(e.battles(), [(2, 1, 0, true)]);
        timing(&mut e, 4, 7000, true, false, None);
        assert!(e.battles().is_empty());
        assert_eq!(
            fight(b"NONE", false, false, None).battles(),
            [(2, 1, 0, false)]
        );
        assert!(fight(b"OVTK", false, false, None).battles().is_empty());
        assert!(fight(b"NONE", true, false, None).battles().is_empty());
        assert!(fight(b"COLL", false, false, None).battles().is_empty());
        assert!(fight(b"OVTK", true, true, None).battles().is_empty());
        for field in [34, 37, 40, 46] {
            assert!(fight(b"OVTK", true, false, Some(field))
                .battles()
                .is_empty());
        }
    }

    #[test]
    fn local_sensor_offsets_and_freshness() {
        for modern in [false, true] {
            let mut e = Evidence::default();
            timing(&mut e, 1, 1000, false, false, None);
            timing(&mut e, 2, 2000, false, false, None);
            let mut p = [0; 1450];
            p[27] = 2;
            p[15..19].copy_from_slice(&2f32.to_le_bytes());
            p[6] = 6;
            let temp = 63 + 2 * if modern { 59 } else { 60 };
            p[temp..temp + 4].copy_from_slice(&[90, 92, 94, 96]);
            e.sensors(&p, modern);
            p[6] = 7;
            let base = 2 * if modern { 59 } else { 55 };
            for (i, v) in [
                (71, 500_000f32),
                (75, 200_000.),
                (if modern { 83 } else { 79 }, 2_000_000.),
            ] {
                p[base + i..base + i + 4].copy_from_slice(&v.to_le_bytes());
            }
            e.sensors(&p, modern);
            p[6] = 16;
            p[54] = 1;
            p[57] = 1;
            e.sensors(&p, modern);
            p[6] = 13;
            p[93..97].copy_from_slice(&(-0.125f32).to_le_bytes());
            e.sensors(&p, modern);
            p[15..19].copy_from_slice(&1f32.to_le_bytes());
            e.sensors(&p, modern);
            let s = &e.laps[&2].player;
            assert_eq!(s.first_c, Some(93.));
            assert_eq!(s.energy.unwrap() - s.harvested, 1_300_000.);
            assert_eq!((s.slip, s.wheels), (0.125, 1));
            assert_eq!(s.boost, u32::from(modern));
        }
    }
}
