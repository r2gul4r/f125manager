//! Price concrete schedules before assigning any display labels.
//! Explore every feasible single-stop change, including later stops.
//! Extra legs start at stock expiry, balanced splits or rival windows.
use super::*;
use std::collections::HashSet;
type Path = Vec<(i32, Tyre)>;

impl attack::Field<'_> {
    pub(super) fn search(&self, accepted: &[(i32, Tyre)]) -> Vec<Path> {
        let race = self.race;
        let me = &self.cars[self.player];
        let mut seen = HashSet::new();
        let mut options = Vec::new();
        let mut add = |path: &[(i32, Tyre)]| {
            let first = path.first().map_or(race.end, |s| s.0);
            if path.len() > 8
                || race.fitted_shortfall(me, first) > 0
                || path.iter().any(|s| !(race.lap..race.end).contains(&s.0))
                || path.windows(2).any(|w| w[0].0 >= w[1].0)
                || !(race.lap..=first).all(|n| me.tyre.suits(race.conditions(n)))
            {
                return;
            }
            let (plan, missing) = race.stint_stops(me, path, |_, _, _, _| {});
            if missing > 0
                || plan.len() > 8
                || (me.must_change && plan.iter().all(|s| s.1 == me.tyre))
                || plan.iter().any(|(n, t)| !t.suits(race.conditions(*n + 1)))
            {
                return;
            }
            if seen.insert(plan.clone()) {
                options.push(plan);
            }
        };
        let mut tyres = Vec::new();
        for &(t, _, _) in &me.stock {
            if !tyres.contains(&t) {
                tyres.push(t);
            }
        }
        add(&[]);
        add(accepted);
        let mut windows = Vec::new();
        for (i, path) in self.schedules.iter().enumerate() {
            if i.abs_diff(self.player) > 2 || i == self.player {
                continue;
            }
            if let Some(&(at, _)) = path.first() {
                windows.extend([at - 1, at, at + 1]);
            }
        }
        windows.sort_unstable();
        windows.dedup();
        for at in race.lap..race.end {
            if race.fitted_shortfall(me, at) > 0 {
                break;
            }
            for &t in &tyres {
                if !t.suits(race.conditions(at + 1)) {
                    continue;
                }
                add(&[(at, t)]);
                let life = me.stock.iter().find(|s| s.0 == t).map_or(0, |s| s.2);
                let split = (race.end - at) / 2;
                let mut points = vec![at + split, at + split + 1, at + life];
                points.extend(&windows);
                points.sort_unstable();
                points.dedup();
                for next in points {
                    if next <= at || next >= race.end || next - at > life {
                        continue;
                    }
                    for &second in &tyres {
                        if second.suits(race.conditions(next + 1)) {
                            add(&[(at, t), (next, second)]);
                        }
                    }
                }
            }
        }
        // Retain every unaffected stop. Explicitly try shorter and longer
        // schedules, then let the rules and rank comparison decide.
        for i in 0..=accepted.len() {
            let lo = if i == 0 {
                race.lap
            } else {
                accepted[i - 1].0 + 1
            };
            let hi = accepted.get(i + 1).map_or(race.end, |s| s.0);
            if i < accepted.len() {
                let mut shorter = accepted.to_vec();
                shorter.remove(i);
                add(&shorter);
            }
            for n in lo..hi {
                for &t in &tyres {
                    if !t.suits(race.conditions(n + 1)) {
                        continue;
                    }
                    if i < accepted.len() {
                        let mut candidate = accepted.to_vec();
                        candidate[i] = (n, t);
                        add(&candidate);
                    }
                    if i == accepted.len() || n < accepted[i].0 {
                        let mut longer = accepted.to_vec();
                        longer.insert(i, (n, t));
                        add(&longer);
                    }
                }
            }
        }
        options
    }
}
