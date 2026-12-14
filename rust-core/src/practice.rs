//! Track a flying lap from one timing-line crossing to the next.
use crate::live::u32_at;
use std::collections::BTreeMap;

#[derive(Clone)]
struct Crossing {
    lap: u8,
    tyre: u8,
    age: u8,
    surface: u8,
    wheels: Option<[f32; 4]>,
    fuel_kg: Option<f32>,
    visits: u8,
    clean: bool,
    last_clock: f32,
    before_line: bool,
}
// player, slot, lap, visual compound, age at start, surface, lap ms, mean wheel wear change (percentage points)
type Sample = (bool, u8, u8, u8, u8, u8, u32, Option<f32>);
#[derive(Clone)]
struct RaceWear {
    frame: u32,
    visits: u8,
    tyre: u8,
    surface: u8,
    change: [f32; 4],
}
#[derive(Default, Clone)]
pub(crate) struct Practice {
    open: BTreeMap<u8, Crossing>,
    pub rows: BTreeMap<(u8, u8), (u32, Sample)>,
    race_wear: BTreeMap<(u8, u8), RaceWear>,
    // Player slot and completed lap -> crossing frame, surface, kg burned.
    race_fuel: BTreeMap<(u8, u8), (u32, u8, f32)>,
    finish_fuel: Option<(u8, u32, f32)>,
}
impl Practice {
    pub fn rewind(&mut self, target: u32) {
        self.open.clear();
        self.rows.retain(|_, (frame, _)| *frame <= target);
        self.race_wear.retain(|_, row| row.frame <= target);
        self.race_fuel.retain(|_, (frame, _, _)| *frame <= target);
        self.finish_fuel = self.finish_fuel.filter(|(_, frame, _)| *frame <= target);
    }

    pub fn finish_fuel(&self, player: u8) -> Option<f32> {
        self.finish_fuel
            .filter(|(slot, _, _)| *slot == player)
            .map(|(_, _, kg)| kg)
    }

    pub fn recent_fuel(&self, slot: u8, lap: u8) -> Vec<(u8, u8, f32)> {
        self.race_fuel
            .range((slot, 0)..(slot, lap))
            .rev()
            .take(8)
            .map(|((_, number), (_, surface, kg))| (*number, *surface, *kg))
            .collect()
    }
    pub fn recent_wear(
        &self,
        slot: u8,
        lap: u8,
        visits: u8,
        tyre: u8,
        weather: u8,
    ) -> Vec<[f32; 4]> {
        self.race_wear
            .range((slot, 0)..(slot, lap))
            .rev()
            .filter(|(_, r)| {
                r.visits == visits && r.tyre == tyre && r.surface == surface_for(weather)
            })
            .take(5)
            .map(|(_, r)| r.change)
            .collect()
    }
    pub fn observe(
        &mut self,
        laps: &[u8],
        status: &[u8],
        session: &[u8],
        damage: Option<&[u8]>,
        modern: bool,
        participants: Option<&[u8]>,
    ) {
        let player = laps[27];
        let clock = f32::from_bits(u32_at(laps, 15));
        let status_clock = f32::from_bits(u32_at(status, 15));
        let fresh = (clock - status_clock).abs() < 1.0;
        let surface = surface_for(session[29]);
        let race = matches!(session[35], 15..=17 | 19 | 20);
        let stride = if modern { 59 } else { 55 };
        for (i, (a, s)) in laps[29..]
            .as_chunks::<57>()
            .0
            .iter()
            .zip(status[29..].chunks_exact(stride))
            .enumerate()
        {
            let slot = i as u8;
            let visible = slot == player
                || session[154] == 0
                || (race
                    && participants.is_some_and(|p| {
                        let offset = 30 + i * if modern { 60 } else { 57 };
                        p.get(offset) == Some(&1)
                            || p.get(offset + if modern { 42 } else { 39 }) == Some(&1)
                    }));
            // First fresh status beside the player's first finish packet.
            // Later parc ferme or cooldown fuel cannot replace this reading.
            if race
                && slot == player
                && a[45] == 3
                && self.finish_fuel.is_none()
                && self
                    .open
                    .get(&slot)
                    .is_some_and(|last| (0.0..=3.0).contains(&(clock - last.last_clock)))
                && fresh
            {
                let mass = f32::from_bits(u32_at(s, 5));
                if mass.is_finite() && mass >= 0. {
                    self.finish_fuel = Some((slot, u32_at(laps, 19), mass));
                }
            }
            if !visible || a[45] != 2 || a[33] == 0 {
                self.open.remove(&slot);
                continue;
            }
            let lap = a[33];
            let tyre = s[26];
            let clean = fresh
                && surface != 255
                && session[153] == 0
                && !matches!(s[28], 3 | 4)
                && a[34] == 0
                && matches!(a[44], 1 | 4)
                && a[37] == 0
                && matches!(tyre, 7 | 8 | 16..=18);
            let entry = self.open.entry(slot).or_insert(Crossing {
                lap: 0,
                wheels: None,
                fuel_kg: None,
                visits: a[35],
                tyre,
                age: 0,
                surface,
                clean: false,
                last_clock: clock,
                before_line: false,
            });
            let contiguous = (0.0..=3.0).contains(&(clock - entry.last_clock));
            let distance = f32::from_bits(u32_at(a, 20));
            let before_line = distance < 0.0 && u32_at(a, 4) == 0;
            let flying_start = entry.before_line
                && (0.0..=200.0).contains(&distance)
                && u32_at(a, 4) < 1500
                && clean;
            if entry.lap != lap || flying_start {
                let wheels = damage
                    .filter(|d| (f32::from_bits(u32_at(d, 15)) - clock).abs() < 1.5)
                    .and_then(|d| {
                        let wheels =
                            [0, 4, 8, 12].map(|n| f32::from_bits(u32_at(d, 29 + 46 * i + n)));
                        wheels
                            .iter()
                            .all(|v| (0.0..=100.0).contains(v))
                            .then_some(wheels)
                    });
                let fuel_kg = if race && slot == player && fresh {
                    let mass = f32::from_bits(u32_at(s, 5));
                    (mass.is_finite() && mass > 0.).then_some(mass)
                } else {
                    None
                };
                let time = u32_at(a, 0);
                let at_line = u32_at(a, 4) < 1500;
                if entry.clean
                    && clean
                    && contiguous
                    && entry.lap.checked_add(1) == Some(lap)
                    && at_line
                    && entry.tyre == tyre
                    && entry.visits == a[35]
                    && entry.surface == surface
                    && (30000..=600000).contains(&time)
                {
                    let pair = wheels.zip(entry.wheels);
                    if race {
                        if let Some((start, end)) = entry.fuel_kg.zip(fuel_kg) {
                            let burn = start - end;
                            // Skip the launch. A missing damage packet does not
                            // invalidate a clean pair of fuel measurements.
                            if entry.lap > 1 && burn > 0. && burn < 10. {
                                self.race_fuel
                                    .insert((slot, entry.lap), (u32_at(laps, 19), surface, burn));
                            }
                        }
                        if let Some((end, start)) = pair {
                            let change = std::array::from_fn(|w| end[w] - start[w]);
                            if change.iter().all(|v| *v >= 0.) {
                                self.race_wear.insert(
                                    (slot, entry.lap),
                                    RaceWear {
                                        frame: u32_at(laps, 19),
                                        visits: a[35],
                                        tyre,
                                        surface,
                                        change,
                                    },
                                );
                            }
                        }
                    } else {
                        self.rows.insert(
                            (slot, entry.lap),
                            (
                                u32_at(laps, 19),
                                (
                                    slot == player,
                                    slot,
                                    entry.lap,
                                    tyre,
                                    entry.age,
                                    surface,
                                    time,
                                    pair.map(|(end, start)| {
                                        (end.iter().sum::<f32>() - start.iter().sum::<f32>()) / 4.
                                    })
                                    .filter(|v| (0.0..=100.0).contains(v)),
                                ),
                            ),
                        );
                    }
                }
                *entry = Crossing {
                    lap,
                    tyre,
                    age: s[27],
                    wheels,
                    fuel_kg,
                    visits: a[35],
                    surface,
                    clean: clean && at_line,
                    last_clock: clock,
                    before_line,
                };
            } else {
                entry.clean &= contiguous
                    && clean
                    && entry.tyre == tyre
                    && entry.surface == surface
                    && entry.visits == a[35];
                entry.last_clock = clock;
                entry.before_line = before_line;
            }
        }
    }
}

fn surface_for(weather: u8) -> u8 {
    match weather {
        0..=2 => 0,
        3 => 1,
        4..=5 => 2,
        _ => 255,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn player_race_wear_uses_line_deltas_from_the_same_stint_and_branch() {
        let mut tracker = Practice::default();
        let mut session = [0; 155];
        session[35] = 15;
        let mut laps = [0; 86];
        let mut status = [0; 88];
        let mut damage = [0; 75];
        status[29 + 26] = 17;
        for sec in 0..=150u32 {
            for packet in [&mut laps[..], &mut status[..], &mut damage[..]] {
                packet[15..19].copy_from_slice(&(sec as f32).to_le_bytes());
            }
            laps[19..23].copy_from_slice(&sec.to_le_bytes());
            let row = &mut laps[29..];
            row[..4].copy_from_slice(&30000u32.to_le_bytes());
            row[4..8].copy_from_slice(&(sec % 30 * 1000).to_le_bytes());
            row[33] = (1 + sec / 30) as u8;
            row[34] = u8::from(sec == 75);
            row[35] = u8::from(sec >= 75);
            row[44] = 1;
            row[45] = 2;
            for wheel in 0..4 {
                let wear = (sec as f32 / 30.) * (wheel + 1) as f32;
                damage[29 + wheel * 4..33 + wheel * 4].copy_from_slice(&wear.to_le_bytes());
            }
            tracker.observe(&laps, &status, &session, Some(&damage), true, None);
        }
        assert!(tracker.rows.is_empty());
        assert_eq!(
            tracker.recent_wear(0, 6, 1, 17, 0),
            vec![[1., 2., 3., 4.]; 2]
        );
        assert!(tracker.recent_wear(0, 6, 1, 17, 3).is_empty());
        tracker.rewind(120);
        assert_eq!(tracker.recent_wear(0, 6, 1, 17, 0), vec![[1., 2., 3., 4.]]);
    }

    #[test]
    fn fuel_requires_two_clean_player_crossings_and_follows_the_branch() {
        for modern in [false, true] {
            let mut tracker = Practice::default();
            let mut session = [0; 155];
            session[35] = 15;
            let mut laps = [0; 86];
            let mut status = [0; 88];
            status[29 + 26] = 17;
            for sec in 0..=270u32 {
                for packet in [&mut laps[..], &mut status[..]] {
                    packet[15..19].copy_from_slice(&(sec as f32).to_le_bytes());
                }
                let fuel = if sec == 210 {
                    f32::NAN
                } else {
                    40. - sec as f32 / 20.
                };
                status[34..38].copy_from_slice(&fuel.to_le_bytes());
                session[153] = u8::from(sec == 75);
                laps[19..23].copy_from_slice(&sec.to_le_bytes());
                let row = &mut laps[29..];
                row[..4].copy_from_slice(&30000u32.to_le_bytes());
                row[4..8].copy_from_slice(&(sec % 30 * 1000).to_le_bytes());
                row[33] = (1 + sec / 30) as u8;
                row[34] = u8::from(sec == 135);
                row[35] = u8::from(sec >= 135);
                row[44] = 1;
                row[45] = 2;
                tracker.observe(&laps, &status, &session, None, modern, None);
            }
            assert_eq!(
                tracker.recent_fuel(0, 10),
                vec![(9, 0, 1.5), (6, 0, 1.5), (4, 0, 1.5), (2, 0, 1.5)]
            );
            assert!(tracker.recent_fuel(1, 10).is_empty());
            laps[29 + 45] = 3;
            tracker.observe(&laps, &status, &session, None, modern, None);
            assert_eq!(tracker.finish_fuel(0), Some(26.5));
            assert_eq!(tracker.finish_fuel(1), None);
            tracker.rewind(120);
            assert_eq!(tracker.finish_fuel(0), None);
            assert_eq!(tracker.recent_fuel(0, 10), vec![(4, 0, 1.5), (2, 0, 1.5)]);
        }
    }

    #[test]
    fn race_wear_is_per_car_and_hidden_slots_cannot_form_a_pair() {
        for modern in [false, true] {
            let mut tracker = Practice::default();
            let mut session = [0; 155];
            session[35] = 15;
            session[154] = 1;
            let mut laps = [0; 29 + 3 * 57];
            let mut status = [0; 29 + 3 * 59];
            let mut damage = [0; 29 + 3 * 46];
            let mut people = [0; 30 + 3 * 60];
            people[30 + if modern { 60 + 42 } else { 57 + 39 }] = 1;
            for sec in 0..=120u32 {
                for packet in [&mut laps[..], &mut status[..], &mut damage[..]] {
                    packet[15..19].copy_from_slice(&(sec as f32).to_le_bytes());
                }
                laps[19..23].copy_from_slice(&sec.to_le_bytes());
                for i in 0..3 {
                    status[29 + i * if modern { 59 } else { 55 } + 26] = 17;
                    let row = &mut laps[29 + i * 57..];
                    row[..4].copy_from_slice(&30000u32.to_le_bytes());
                    row[4..8].copy_from_slice(&(sec % 30 * 1000).to_le_bytes());
                    row[33] = (1 + sec / 30) as u8;
                    row[44] = 1;
                    row[45] = 2;
                    for wheel in 0..4 {
                        let wear = 15.0 + sec as f32 / 30.0 * (i + 1) as f32;
                        let start = 29 + 46 * i + 4 * wheel;
                        damage[start..start + 4].copy_from_slice(&wear.to_le_bytes());
                    }
                }
                tracker.observe(
                    &laps,
                    &status,
                    &session,
                    Some(&damage),
                    modern,
                    Some(&people),
                );
            }
            assert_eq!(tracker.recent_wear(0, 5, 0, 17, 0), vec![[1.0; 4]; 4]);
            assert_eq!(tracker.recent_wear(1, 5, 0, 17, 0), vec![[2.0; 4]; 4]);
            assert!(tracker.recent_wear(2, 5, 0, 17, 0).is_empty());
            assert!(tracker.recent_wear(1, 5, 1, 17, 0).is_empty());
            tracker.rewind(75);
            assert_eq!(tracker.recent_wear(1, 5, 0, 17, 0).len(), 2);
        }
    }

    #[test]
    fn uninterrupted_personal_laps_survive_a_rewind_only_before_its_target() {
        for modern in [false, true] {
            let mut fp = Practice::default();
            let mut session = [0; 155];
            session[154] = 1;
            let mut laps = [0; 29 + 57 * 2];
            let stride = if modern { 59 } else { 55 };
            let mut status = vec![0; 29 + stride * 2];
            // Two cars cross together. The second car is private in this session.
            for sec in 0..=150u32 {
                let clock = (sec as f32).to_le_bytes();
                laps[15..19].copy_from_slice(&clock);
                status[15..19].copy_from_slice(&clock);
                laps[19..23].copy_from_slice(&sec.to_le_bytes());
                for (i, c) in laps[29..].as_chunks_mut::<57>().0.iter_mut().enumerate() {
                    c[..4].copy_from_slice(&30000u32.to_le_bytes());
                    c[4..8].copy_from_slice(&((sec % 30) * 1000).to_le_bytes());
                    c[33] = (sec / 30 + 1) as u8;
                    c[44] = 1;
                    c[45] = 2;
                    c[37] = u8::from(sec == 40);
                    c[34] = u8::from(sec == 70);
                    let s = &mut status[29 + stride * i..];
                    s[26] = 17;
                    s[27] = (sec / 30) as u8;
                    s[5..9].copy_from_slice(&(25.0 - sec as f32 * 0.05).to_le_bytes());
                }
                session[153] = u8::from(sec == 100);
                fp.observe(&laps, &status, &session, None, modern, None);
            }
            assert_eq!(
                fp.rows.keys().copied().collect::<Vec<_>>(),
                [(0, 1), (0, 5)]
            );
            fp.rewind(75);
            assert_eq!(fp.rows.len(), 1);
            assert!(fp.open.is_empty());
        }
    }
}
