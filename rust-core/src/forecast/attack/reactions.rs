//! Conditional stress tests at fixed pace. The six columns are not odds.
//! Each driver gets a complete plan from that driver's own legal distribution.
use super::*;
use std::{cell::RefCell, collections::BTreeMap};

type Plan = Vec<(i32, Tyre)>;
// Driver, projected pre-service gap, first pit under each case (None = finish).
type Actor = (String, i64, [Option<i32>; 6]);
pub(super) struct Change {
    pub index: usize,
    pub stops: Plan,
    pub timeline: Vec<i64>,
    finish: i64,
}

#[derive(Default)]
struct Cases {
    actors: Vec<Actor>,
    changes: [Vec<Change>; 6],
}

/// Local to one forecast. First-stop rivals are shared between the candidate
/// tyre sequences for that lap, never carried across ticks or flashbacks.
#[derive(Default)]
pub(in crate::forecast) struct CounterMoves(RefCell<BTreeMap<i32, Cases>>);

impl Field<'_> {
    fn choices(&self, at: i32, mut record: impl FnMut(usize, i64, [&Plan; 6])) {
        let race = self.race;
        if !(race.lap..race.end - 1).contains(&at) {
            return;
        }
        let me = &self.cars[self.player];
        let mine = race.at_exit(me, &[], at);
        for (i, car) in self.cars.iter().enumerate() {
            let Some(prediction) = &car.prediction else {
                continue;
            };
            let normal = &self.schedules[i];
            // A rival that has already stopped or is projected to stop on
            // the same lap has had no opportunity to react to this call.
            if i == self.player
                || car.pitting
                || prediction.responses.is_empty()
                || normal.first().is_some_and(|s| s.0 <= at)
            {
                continue;
            }
            let gap = self.timelines[i][(at - race.lap) as usize] - mine;
            if gap.abs() > 6000 {
                continue;
            }
            let front = (gap, i) < (0, self.player);
            let find = |n: i32| {
                prediction
                    .responses
                    .iter()
                    .find(|p| p.first().is_some_and(|s| s.0 == n))
            };
            // If the driver already intended to cover on that lap, retain
            // their original set and remaining stops as well.
            let cover = if normal.first().is_some_and(|s| s.0 == at + 1) {
                normal
            } else {
                // A response can be earlier than planned without being
                // immediate. Keep a supported next-lap cover available
                // when there is no scheduled stop to bring forward.
                normal
                    .first()
                    .and_then(|s| prediction.response_in(at + 1, s.0))
                    .or_else(|| find(at + 1))
                    .unwrap_or(normal)
            };
            // An overcut may run past an already delayed normal stop.
            // A delayed service and running to the flag remain separate.
            let extend = prediction.extension(at).unwrap_or(normal);
            let stay = prediction
                .responses
                .iter()
                .find(|p| p.is_empty())
                .unwrap_or(normal);
            let paths = [
                normal,
                if front { cover } else { normal },
                if front { normal } else { cover },
                cover,
                extend,
                stay,
            ];
            record(i, gap, paths);
        }
    }

    pub(in crate::forecast) fn actors(&self, at: i32) -> Vec<Actor> {
        let mut rows = Vec::new();
        self.choices(at, |i, gap, plans| {
            rows.push((
                self.cars[i].code.clone(),
                gap,
                plans.map(|p| p.first().map(|s| s.0)),
            ));
        });
        rows
    }

    fn build(&self, at: i32) -> Cases {
        let mut cases = Cases::default();
        self.choices(at, |i, gap, paths| {
            let car = &self.cars[i];
            if paths.iter().all(|p| *p == paths[0]) {
                return;
            }
            cases
                .actors
                .push((car.code.clone(), gap, paths.map(|p| p.first().map(|s| s.0))));
            for (plan, changes) in paths.into_iter().zip(&mut cases.changes) {
                if plan == paths[0] {
                    continue;
                }
                changes.push(Change {
                    index: i,
                    stops: plan.clone(),
                    timeline: (self.race.lap..=self.race.end)
                        .map(|n| self.race.at_exit(car, plan, n))
                        .collect(),
                    finish: car.gap + car.penalty + self.race.duration(car, self.race.end, plan),
                });
            }
        });
        cases
    }

    pub(in crate::forecast) fn evidence(&self) -> BTreeMap<i32, Vec<Actor>> {
        self.moves
            .0
            .borrow()
            .iter()
            .filter(|(_, c)| !c.actors.is_empty())
            .map(|(&lap, c)| (lap, c.actors.clone()))
            .collect()
    }

    /// Finish ranks and incremental traffic in milliseconds for planned,
    /// front covers, rear covers, both cover, extend, and run to the flag.
    /// Use the same player pace, service and penalties in all six cases.
    pub(in crate::forecast) fn stress(
        &self,
        stops: &[(i32, Tyre)],
        ms: i64,
        traffic: i64,
    ) -> ([usize; 6], [i64; 6]) {
        let own = self.cars[self.player].gap;
        let rank = |delta: i64, changes: &[Change]| {
            1 + self
                .finishes
                .iter()
                .filter(|(i, times)| {
                    let finish = changes
                        .iter()
                        .find(|c| c.index == *i)
                        .map_or(times[2], |c| c.finish);
                    (finish, *i) < (own + ms + delta, self.player)
                })
                .count()
        };
        let mut ranks = [rank(0, &[]); 6];
        let mut extra = [0; 6];
        if let Some(&(at, _)) = stops.first() {
            let mut cache = self.moves.0.borrow_mut();
            let cases = cache.entry(at).or_insert_with(|| self.build(at));
            for (k, changes) in cases.changes.iter().enumerate() {
                if changes.is_empty() {
                    continue;
                }
                extra[k] = self.resolve(stops, self.race.end, 0, changes).loss - traffic;
                ranks[k] = rank(extra[k], changes);
            }
        }
        (ranks, extra)
    }
}
