//! Experimental current-lap entry hazard. No policy input and no learned
//! track/driver coefficients. Each observation belongs to this timing frame.
use pyo3::{exceptions::PyValueError, prelude::*};
use std::collections::BTreeSet;

#[derive(FromPyObject)]
#[pyo3(from_item_all)]
pub(crate) struct Driver {
    slot: u8,
    team: String,
    lap: u8,
    age: u8,
    compound: u8,
    stops: u8,
    stints: Vec<(u8, u8)>,
    excluded: Vec<u8>,
    // A driver exiting the pit can supply evidence without a price of their own.
    price: Option<u8>,
    within_three: Option<u8>,
    wear_life: Option<f64>,
}

impl Driver {
    fn valid(&self) -> bool {
        let n = usize::from(self.stops);
        if self.team.is_empty()
            || self.lap == 0
            || self.stints.len() != n + 1
            || self.stints[n] != (255, self.compound)
        {
            return false;
        }
        // A partial history or a crossover invalidates the stage comparison.
        let mut start = 0;
        for &(end, compound) in &self.stints[..n] {
            if !(16..=18).contains(&compound) || end < start || end >= self.lap - 1 {
                return false;
            }
            start = end + 1;
        }
        (16..=18).contains(&self.compound)
    }

    fn start(&self, stage: usize) -> u8 {
        if stage == 0 {
            0
        } else {
            self.stints[stage - 1].0 + 1
        }
    }

    fn age_at_line(&self) -> u8 {
        // Status sometimes arrives a frame behind timing. Preserve used sets.
        let elapsed = self.lap - 1 - self.start(usize::from(self.stops));
        self.age.max(elapsed)
    }

    // Only after the other car has crossed the line and left the lane.
    // Compare the previous compound, not the one now fitted to that car.
    fn comparable(&self, other: &Driver) -> Option<bool> {
        let stage = usize::from(self.stops);
        let their_stage = usize::from(other.stops);
        if self.lap != other.lap
            || !(stage..=stage + 1).contains(&their_stage)
            || self.compound != other.stints[stage].1
            || self.start(stage).abs_diff(other.start(stage)) > 1
        {
            return None;
        }
        if their_stage == stage {
            return (self.age_at_line().abs_diff(other.age_at_line()) <= 1).then_some(false);
        }
        let entry = other.start(their_stage);
        (entry == self.lap - 1
            && !other.excluded.contains(&entry)
            && self.age_at_line().abs_diff(entry - other.start(stage)) <= 1)
            .then_some(true)
    }
}

const TEAMMATE: u8 = 1;
const FIELD: u8 = 2;
const RESERVE: u8 = 4;

// slot, adjusted percent, evidence flags, recent teams, observable teams.
type Estimate = (u8, u8, u8, u8, u8);

fn estimate(car: &Driver, field: &[&Driver], finish: u8, ordinary: bool) -> Option<Estimate> {
    let mut p = f64::from(car.price?) / 100.;
    let mut flags = 0;
    let mut mates = 0;
    let mut followed = false;
    let mut seen = BTreeSet::new();
    let mut recent = BTreeSet::new();
    for other in field.iter().copied().filter(|c| c.slot != car.slot) {
        let same = car.team == other.team;
        mates += usize::from(same);
        if let Some(pitted) = car.comparable(other) {
            if same {
                followed |= pitted;
            } else {
                seen.insert(&other.team);
                if pitted {
                    recent.insert(&other.team);
                }
            }
        }
    }
    // These are deliberately bounded priors, not claims about team orders.
    // Neither two drivers of one team nor the teammate count twice.
    let wave = recent.len() >= 2;
    if mates == 1 && followed {
        flags |= TEAMMATE;
        // A lone teammate might have had an unobserved problem. Without
        // independent teams corroborating a wave, only move mass from
        // the driver's own next two laps, never from the no-stop tail.
        let ceiling = if wave {
            1.
        } else {
            car.within_three
                .filter(|&v| v <= 100)
                .map_or(p, |v| (f64::from(v) / 100.).max(p))
        };
        p += (ceiling - p) * 0.5;
    }
    if wave {
        flags |= FIELD;
        let share = recent.len() as f64 / (seen.len() + 2) as f64;
        p += (1. - p) * 0.5 * share;
    }
    // A soft first stint can be quite young even when the stock model
    // already favours a stop. Taper only while there is measured surplus,
    // no observed wave, and a regular two-compound race. No fixed lap gate.
    if ordinary && car.stops == 0 && !followed && recent.is_empty() {
        if let Some(life) = car.wear_life.filter(|v| (0.0..=255.).contains(v)) {
            let age = f64::from(car.age_at_line());
            let left = f64::from(finish - car.lap + 1);
            let surplus = ((life - left) / left).clamp(0., 1.);
            let progress = (2. * (age + 1.) / (age + left)).min(1.);
            if surplus > 0. && progress < 1. {
                flags |= RESERVE;
                p *= 1. - surplus * (1. - progress * progress);
            }
        }
    }
    Some((
        car.slot,
        (100. * p).round() as u8,
        flags,
        recent.len() as u8,
        seen.len() as u8,
    ))
}

#[pyfunction]
pub(crate) fn rival_entry_probabilities(
    rows: Vec<Driver>,
    finish: u8,
    ordinary: bool,
) -> PyResult<Vec<Estimate>> {
    let mut slots = 0u32;
    if finish == 0 || rows.len() > 24 {
        return Err(PyValueError::new_err("Invalid field or race distance"));
    }
    for row in &rows {
        if row.slot >= 24 || slots & (1 << row.slot) != 0 || row.price.is_some_and(|v| v > 100) {
            return Err(PyValueError::new_err("Invalid driver or probability"));
        }
        slots |= 1 << row.slot;
    }
    let field: Vec<_> = rows
        .iter()
        .filter(|r| r.lap < finish && r.valid())
        .collect();
    Ok(field
        .iter()
        .filter_map(|c| estimate(c, &field, finish, ordinary))
        .collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn current(slot: u8, team: &str) -> Driver {
        Driver {
            slot,
            team: team.into(),
            lap: 8,
            age: 7,
            compound: 17,
            stops: 0,
            stints: vec![(255, 17)],
            excluded: vec![],
            price: Some(20),
            within_three: Some(40),
            wear_life: None,
        }
    }

    fn previous(slot: u8, team: &str) -> Driver {
        Driver {
            age: 0,
            compound: 18,
            stops: 1,
            price: None,
            stints: vec![(6, 17), (255, 18)],
            ..current(slot, team)
        }
    }

    #[test]
    fn evidence_is_stage_specific_and_uses_distinct_other_teams() {
        let a = current(0, "0");
        let b = previous(1, "0");
        let c = previous(2, "1");
        let d = previous(3, "1");
        let e = previous(4, "2");
        assert_eq!(
            estimate(&a, &[&a, &b, &c, &d], 25, true),
            Some((0, 30, TEAMMATE, 1, 1))
        );
        assert_eq!(
            estimate(&a, &[&d, &e, &a, &c, &b], 25, true),
            Some((0, 70, TEAMMATE | FIELD, 2, 2))
        );
        assert_eq!(
            estimate(&a, &[&a, &b, &previous(5, "0")], 25, true)
                .unwrap()
                .1,
            20
        );
        assert_eq!(
            estimate(&a, &[&a, &c, &e], 25, true),
            Some((0, 40, FIELD, 2, 2))
        );
    }

    #[test]
    fn cannot_use_neutral_unconfirmed_or_mismatched_stops() {
        let a = current(0, "0");
        let mut b = previous(1, "0");
        b.excluded.push(7);
        assert_eq!(a.comparable(&b), None);
        b.excluded.clear();
        b.stints[0].0 = 7;
        assert!(!b.valid());
        b.stints[0].0 = 5;
        assert_eq!(a.comparable(&b), None);
        b.stints[0] = (6, 16);
        assert_eq!(a.comparable(&b), None);
        let mut c = current(2, "2");
        c.stints.clear();
        assert!(!c.valid());
        c.stints = vec![(255, 17)];
        c.lap = 0;
        assert!(!c.valid());
        c.lap = 255;
        c.stops = 1;
        c.stints = vec![(254, 17), (255, 17)];
        assert!(!c.valid());
    }

    #[test]
    fn solitary_teammate_preserves_probability_outside_the_drivers_window() {
        let mut a = current(0, "0");
        let b = previous(1, "0");
        for q in [None, Some(0), Some(10), Some(20), Some(101)] {
            a.within_three = q;
            assert_eq!(estimate(&a, &[&a, &b], 25, true).unwrap().1, 20);
        }
        for prior in 0..=100 {
            a.price = Some(prior);
            for near in prior..=100 {
                a.within_three = Some(near);
                let pct = estimate(&a, &[&b, &a], 25, true).unwrap().1;
                assert!((prior..=near).contains(&pct));
            }
        }
    }

    #[test]
    fn reserve_uses_observed_life_and_preserves_used_sets() {
        let mut a = current(0, "0");
        a.wear_life = Some(36.);
        assert_eq!(estimate(&a, &[&a], 25, true), Some((0, 8, RESERVE, 0, 0)));
        assert_eq!(estimate(&a, &[&a], 25, false).unwrap().1, 20);
        a.age = 16;
        assert_eq!(estimate(&a, &[&a], 25, true).unwrap().1, 20);
        a.age = 6;
        assert_eq!(estimate(&a, &[&a], 25, true).unwrap().1, 8);
        for life in [Some(17.), None, Some(f64::NAN)] {
            a.wear_life = life;
            assert_eq!(estimate(&a, &[&a], 25, true).unwrap().1, 20);
        }
    }
}
