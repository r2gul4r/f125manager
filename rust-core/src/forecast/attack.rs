use super::*;
mod reactions;
pub(super) use reactions::CounterMoves;
pub(crate) mod expectation;

pub(super) struct Field<'a> {
    pub race: &'a Race,
    pub cars: &'a [Car],
    pub player: usize,
    pub schedules: &'a [Vec<(i32, Tyre)>],
    pub finishes: &'a [(usize, [i64; 5])],
    pub moves: CounterMoves,
    pub timelines: &'a [Vec<i64>],
}

impl Field<'_> {
    // Ordinary pace and timing uncertainty are independent of our action.
    // Conditional decisions are compared separately at a common pace.
    pub fn boundaries(&self) -> Vec<[i64; 5]> {
        let race = self.race;
        let me = &self.cars[self.player];
        self.finishes
            .iter()
            .map(|(idx, times)| {
                let rival = &self.cars[*idx];
                std::array::from_fn(|i| {
                    let finish = times[i];
                    finish
                        - me.gap
                        - ((i as f64 - 2.)
                            * (me.spread + rival.spread) as f64
                            * (f64::from(race.end - race.lap) + race.fraction)
                            / 2.)
                            .round() as i64
                        - i64::from(*idx < self.player)
                })
            })
            .collect()
    }

    /// Resolve the group at each rejoin until the next stop or the flag.
    /// Cars leaving the track to pit leave the queue. Delay carries forward.
    pub fn traffic(&self, stops: &[(i32, Tyre)], through: i32) -> i64 {
        self.encounters(stops, through).loss
    }

    pub fn encounters(&self, stops: &[(i32, Tyre)], through: i32) -> Congestion {
        self.after_delay(stops, through, 0)
    }

    /// A delay on the first stop advances the opponent clocks relative to
    /// us. Carry it once through the merge, the next stint and later stops.
    fn after_delay(&self, stops: &[(i32, Tyre)], through: i32, delay: i64) -> Congestion {
        self.resolve(stops, through, delay, &[])
    }

    fn resolve(
        &self,
        stops: &[(i32, Tyre)],
        through: i32,
        delay: i64,
        moves: &[reactions::Change],
    ) -> Congestion {
        let race = self.race;
        let me = &self.cars[self.player];
        let change = |i| moves.iter().find(|p| p.index == i);
        let elapsed = |i: usize, n: i32| {
            let timeline = change(i).map_or(&self.timelines[i], |a| &a.timeline);
            timeline[(n - race.lap) as usize]
        };
        self.traffic_context().resolve_clocks::<true>(
            &mut TrafficScratch::default(),
            stops,
            through,
            delay,
            |n, _| race.at_exit(me, stops, n),
            elapsed,
            |i, n| {
                change(i)
                    .map_or(&self.schedules[i], |a| &a.stops)
                    .iter()
                    .any(|s| s.0 == n)
            },
            |_, attempts| race.hold_rate.powi(attempts),
        )
    }

    fn traffic_context(&self) -> Traffic<'_> {
        Traffic {
            race: self.race,
            cars: self.cars,
            player: self.player,
        }
    }
}

// Only immutable race inputs cross worker boundaries. In particular the
// conditional-response cache on Field remains exclusive to its owner.
#[derive(Clone, Copy)]
struct Traffic<'a> {
    race: &'a Race,
    cars: &'a [Car],
    player: usize,
}

// One set of buffers per schedule. A large search resolves hundreds of
// thousands of exits, most with no cars blocking the lane.
#[derive(Default)]
struct TrafficScratch {
    pack: Vec<usize>,
    attempts: Vec<i32>,
}

impl Traffic<'_> {
    // Use the same rejoin, queue removal and pass rules in the nominal,
    // stress and probability-weighted calculations. All clocks include
    // the driving time and the service already owed through each lap.
    #[allow(clippy::too_many_arguments)]
    fn resolve_clocks<const RECORD_POSITIONS: bool>(
        &self,
        scratch: &mut TrafficScratch,
        stops: &[(i32, Tyre)],
        through: i32,
        delay: i64,
        own: impl Fn(i32, bool) -> i64,
        elapsed: impl Fn(usize, i32) -> i64,
        leaving: impl Fn(usize, i32) -> bool,
        retention: impl Fn(usize, i32) -> f64,
    ) -> Congestion {
        let race = self.race;
        let me = &self.cars[self.player];
        let TrafficScratch { pack, attempts } = scratch;
        let mut result = Congestion {
            loss: delay,
            ..Default::default()
        };
        for (j, &(at, _)) in stops.iter().enumerate().take_while(|(_, s)| s.0 < through) {
            let exit = own(at, true) + result.loss;
            pack.clear();
            let mut rejoin = 1;
            for i in 0..self.cars.len() {
                if i == self.player {
                    continue;
                }
                let time = elapsed(i, at);
                if (time, i) < (exit, self.player) {
                    rejoin += 1;
                    if exit - time <= REJOIN_TRAFFIC_MS {
                        pack.push(i);
                    }
                }
            }
            if RECORD_POSITIONS {
                result.rejoin.push(rejoin);
            }
            if pack.is_empty() {
                continue;
            }
            result.cars += pack.len();
            attempts.clear();
            attempts.resize(self.cars.len(), 0);
            let last = stops.get(j + 1).map_or(through, |s| through.min(s.0));
            for n in at + 1..=last {
                pack.retain(|&i| !leaving(i, n));
                if pack.is_empty() {
                    break;
                }
                let mut mine = own(n, false) + result.loss;
                if stops.get(j + 1).is_some_and(|s| s.0 == n) {
                    mine -= race.stop_cost(me, n);
                }
                pack.sort_unstable_by_key(|&i| (elapsed(i, n), i));
                let mut allowed = true;
                let before = result.loss;
                while let Some(&i) = pack.last() {
                    let other = elapsed(i, n);
                    if mine < other {
                        let (next, passed) = pass_with_cost(
                            mine,
                            other,
                            race.pass_ms as f64 * retention(i, attempts[i]),
                            allowed,
                            &mut attempts[i],
                        );
                        result.loss += next - mine;
                        mine = next;
                        if passed {
                            pack.pop();
                            result.passes += 1;
                            allowed = false;
                            continue;
                        }
                    } else {
                        attempts[i] = 0;
                    }
                    break;
                }
                result.delayed += usize::from(result.loss > before);
            }
        }
        result
    }
}

impl Field<'_> {
    /// Price exactly the same observed pairs on both schedules. Keep the
    /// actual cost breakdown nominal; these are alternative outcomes only.
    pub(super) fn delayed_stops(
        &self,
        stops: &[(i32, Tyre)],
        normal: &Congestion,
        delays: &DelayInputs,
    ) -> Option<Vec<(i64, usize, i64)>> {
        let &(lap, _) = stops.first()?;
        if (self.race.lap..=lap).any(|n| self.race.conditions(n) != self.race.surface) {
            return None;
        }
        let base = *normal.rejoin.first()?;
        let (queue, samples) = delays;
        // A teammate currently occupying the box cannot block a later lap.
        let wait = if lap == self.race.lap { *queue } else { 0 };
        let mut trials = Vec::with_capacity(samples.len().max(1));
        let mut append = |(before, occupied): (u32, u32)| {
            let delay = i64::from(wait.max(before)) + i64::from(occupied);
            if delay == 0 {
                trials.push((0, 0, 0));
                return;
            }
            let alternate = self.after_delay(stops, self.race.end, delay);
            // Subtract traffic already charged in the nominal plan. A
            // temporary loss of places is not a permanent finish penalty.
            trials.push((
                delay,
                alternate
                    .rejoin
                    .first()
                    .copied()
                    .unwrap_or(base)
                    .saturating_sub(base),
                (alternate.loss - normal.loss).max(0),
            ));
        };
        if samples.is_empty() {
            append((0, 0));
        } else {
            samples.iter().copied().for_each(append);
        }
        Some(trials)
    }
}

#[derive(Default)]
pub(super) struct Congestion {
    pub loss: i64,
    pub rejoin: Vec<usize>,
    pub delayed: usize,
    pub cars: usize,
    pub passes: usize,
}

/// Estimate the residual pass delay after unsuccessful close laps.
/// Once the gap opens all progress is lost. Charge time spent in traffic
/// once. The retention factor is session evidence, not a win probability.
pub(super) fn encounter(
    mine: i64,
    rival: i64,
    race: &Race,
    passing: bool,
    attempts: &mut i32,
) -> (i64, bool) {
    pass_with_cost(
        mine,
        rival,
        race.pass_ms as f64 * race.hold_rate.powi(*attempts),
        passing,
        attempts,
    )
}

fn pass_with_cost(
    mine: i64,
    rival: i64,
    residual: f64,
    passing: bool,
    attempts: &mut i32,
) -> (i64, bool) {
    if mine >= rival {
        *attempts = 0;
        return (mine.max(rival + 1), false);
    }
    let cost = (residual.round() as i64).max(1);
    if passing && mine + cost < rival {
        *attempts = 0;
        (mine + cost, true)
    } else {
        if passing {
            *attempts += 1;
        }
        (rival + 1, false)
    }
}

pub(super) fn finish_ranks(bounds: &[[i64; 5]], remaining: i64) -> [usize; 5] {
    std::array::from_fn(|i| 1 + bounds.iter().filter(|r| r[i] < remaining).count())
}

/// Pair each rival response with itself across alternatives. Vary the cost of
/// the changed strategy in the two tails by the measured timing uncertainty.
#[pyfunction(signature=(hold_ms,thresholds,alternatives,error_ms=None,responses=None,option_errors=None))]
pub fn compare_attack<'py>(
    py: Python<'py>,
    hold_ms: i64,
    thresholds: Vec<[i64; 5]>,
    alternatives: Vec<(String, i64, u32)>,
    error_ms: Option<(u32, u32, u32, u32)>,
    responses: Option<std::collections::HashMap<String, Vec<[i64; 5]>>>,
    option_errors: Option<std::collections::HashMap<String, (u32, u32)>>,
) -> PyResult<Bound<'py, PyDict>> {
    let out = PyDict::new(py);
    let rank = |bounds: &[[i64; 5]], time: i64, scenario: usize| {
        1 + bounds.iter().filter(|r| r[scenario] < time).count() as i32
    };
    let hold = std::array::from_fn::<_, 5, _>(|i| rank(&thresholds, hold_ms, i));
    out.set_item("holdRanks", hold)?;
    out.set_item("errorMs", error_ms.map(|e| e.0))?;
    let mut best = None;
    let mut best_score = None;
    let mut clearing_time = 0;
    let mut fastest_gain = None;
    out.set_item("evaluatedOptions", alternatives.len())?;
    for (id, ms, extra_stops) in alternatives {
        if extra_stops > u32::from(u8::MAX) {
            return Err(PyValueError::new_err("More stops than race laps"));
        }
        let gain = i128::from(hold_ms) - i128::from(ms);
        let (pace, exit, pace_tail, exit_tail) = error_ms.unwrap_or_default();
        let paired_error = option_errors.as_ref().and_then(|map| map.get(&id));
        let measured = paired_error.is_some() || (option_errors.is_none() && error_ms.is_some());
        let uncertainty = paired_error.map_or_else(
            || i64::from(pace).max(i64::from(exit) * i64::from(extra_stops)),
            |p| i64::from(p.0),
        );
        let tail = paired_error
            .map_or_else(
                || i64::from(pace_tail).max(i64::from(exit_tail) * i64::from(extra_stops)),
                |p| i64::from(p.1),
            )
            .max(uncertainty);
        let bounds = responses
            .as_ref()
            .and_then(|r| r.get(&id))
            .unwrap_or(&thresholds);
        if bounds.len() != thresholds.len() {
            return Err(PyValueError::new_err("Compared fields differ"));
        }
        let ranks = std::array::from_fn::<_, 5, _>(|i| {
            rank(bounds, ms.saturating_add(tail * (i as i64 - 2) / 2), i)
        });
        let swings = std::array::from_fn::<_, 5, _>(|i| hold[i] - ranks[i]);
        let net = swings.iter().sum::<i32>();
        let upside = *swings.iter().max().unwrap();
        let downside = (-swings.iter().min().unwrap()).max(0);
        // A large saving against a slow baseline need not secure an overtake.
        // Require at least one paired response to retain a gained position
        // after charging the measured error to the attacking car.
        let cleared = (0..5)
            .filter(|&i| {
                rank(bounds, ms.saturating_add(uncertainty).saturating_add(1), i) < hold[i]
            })
            .count();
        let faster = measured && gain > i128::from(uncertainty);
        let nominal_net = (0..5).map(|i| hold[i] - rank(bounds, ms, i)).sum::<i32>();
        // In automatic mode require a central improvement as well as the
        // paired net advantage. A speculative extra service must also keep
        // its gain on a majority of the responses after paying the margin.
        let additional_ok = option_errors.is_none()
            || (ranks[2] < hold[2] && downside <= upside && (extra_stops == 0 || cleared >= 3));
        let allowed = faster && cleared > 0 && nominal_net > 0 && net > 0 && additional_ok;
        clearing_time += usize::from(faster);
        fastest_gain = Some(fastest_gain.map_or(gain, |old: i128| old.max(gain)));
        let score = (allowed, measured, net, -downside, upside, gain);
        if best_score.is_none_or(|old| score > old) {
            best_score = Some(score);
            best = Some((score, id, ranks, swings, gain, uncertainty, cleared));
        }
    }
    out.set_item(
        "aboveErrorOptions",
        (error_ms.is_some() || option_errors.is_some()).then_some(clearing_time),
    )?;
    out.set_item("fastestGainMs", fastest_gain)?;
    if let Some((
        (allowed, measured, _, loss, upside, _),
        id,
        ranks,
        swings,
        gain,
        uncertainty,
        cleared,
    )) = best
    {
        out.set_item("attackId", id)?;
        out.set_item("attackRanks", ranks)?;
        out.set_item("placesByScenario", swings)?;
        out.set_item("upside", upside.max(0))?;
        out.set_item("downside", -loss)?;
        out.set_item("gainMs", gain)?;
        out.set_item("thresholdMs", measured.then_some(uncertainty))?;
        out.set_item("change", allowed)?;
        out.set_item("clearedScenarios", measured.then_some(cleared))?;
    }
    Ok(out)
}
