//! Conditional distribution over feasible next stops and total race stop counts.
//! All times are race laps. Do not treat the game's usable life as a pit order.
use super::*;

#[derive(FromPyObject)]
#[pyo3(from_item_all)]
pub struct Evidence {
    pub(super) code: String,
    lap: u8,
    done: u8,
    age: u8,
    // The same compound on other cars, in completed racing laps.
    peers: Vec<(u8, bool, bool)>,
    patterns: Vec<(u8, f64, u8)>,
    previous: Option<u8>,
    minimum: u8,
    wear: Option<f64>,
}

#[derive(FromPyObject)]
#[pyo3(from_item_all)]
pub struct Measurements {
    pub(super) code: String,
    phase: f64,
    lag: u8,
    wheels: Option<[f64; 4]>,
    changes: Vec<[f64; 4]>,
    traffic: bool,
    switched: u8,
    visible: u8,
    caution: bool,
}

#[derive(Clone, Default)]
struct Trend {
    samples: usize,
    neutral_plan_weight: f64,
    remaining: Option<f64>,
    rate: Option<f64>,
    pace_ms: Option<i64>,
    lag: i32,
    switched: f64,
    traffic: bool,
}

fn median(values: &mut [f64]) -> Option<f64> {
    values.sort_by(f64::total_cmp);
    let n = values.len();
    (n > 0).then(|| (values[(n - 1) / 2] + values[n / 2]) * 0.5)
}

impl Trend {
    fn observed(car: &Car, cars: &[Car], obs: Option<&Measurements>) -> Self {
        let Some(obs) = obs else {
            return Self::default();
        };
        let mut trend = Self {
            lag: i32::from(obs.lag.min(1)),
            switched: if obs.visible >= 3 && obs.switched <= obs.visible {
                f64::from(obs.switched) / f64::from(obs.visible)
            } else {
                0.
            },
            traffic: obs.traffic,
            ..Self::default()
        };
        if let Some(wheels) = obs
            .wheels
            .filter(|w| w.iter().all(|v| (0.0..=100.0).contains(v)))
        {
            let clean = obs
                .changes
                .iter()
                .take(5)
                .filter(|row| row.iter().all(|v| (0.0..=100.0).contains(v)))
                .collect::<Vec<_>>();
            trend.samples = clean.len();
            if clean.len() >= 3 && (0.0..=1.0).contains(&obs.phase) {
                // Preserve the wear paid for a slide or used starting set.
                // Only the rate is smoothed, separately for each wheel.
                for (i, used) in wheels.iter().enumerate() {
                    let mut samples = clean.iter().map(|w| w[i]).collect::<Vec<_>>();
                    if let Some(rate) = median(&mut samples).filter(|r| *r > 0.) {
                        let left = (75. - used).max(0.) / rate + obs.phase;
                        if trend.remaining.is_none_or(|old| left < old) {
                            trend.remaining = Some(left.min(255.));
                            trend.rate = Some(rate);
                        }
                    }
                }
            }
        }
        if !obs.caution && !obs.traffic {
            // Subtract concurrent field drift (fuel and track evolution).
            // A single anomalous lap cannot establish sustained slowing.
            let pace = |c: &Car| {
                let rows = &c.clean_laps;
                if rows.len() < 4 || i32::from(rows.last()?.0) + 1 != c.age {
                    return None;
                }
                let mut changes = rows
                    .windows(2)
                    .rev()
                    .take(4)
                    .filter(|w| w[0].0.checked_add(1) == Some(w[1].0))
                    .map(|w| f64::from(w[1].1) - f64::from(w[0].1))
                    .collect::<Vec<_>>();
                (changes.len() >= 3).then(|| median(&mut changes)).flatten()
            };
            if let Some(own) = pace(car) {
                let mut peers = cars
                    .iter()
                    .filter(|p| {
                        !p.pitting && p.code != car.code && p.tyre.surface() == car.tyre.surface()
                    })
                    .filter_map(pace)
                    .collect::<Vec<_>>();
                if peers.len() >= 3 {
                    trend.pace_ms =
                        median(&mut peers).map(|v| (own - v).clamp(-1000., 1000.).round() as i64);
                }
            }
        }
        trend
    }

    fn wire<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let row = PyDict::new(py);
        row.set_item("wearSamples", self.samples)?;
        if self.neutral_plan_weight > 0. {
            row.set_item("neutralPlanWeight", self.neutral_plan_weight)?;
        }
        row.set_item("wearPerLap", self.rate)?;
        row.set_item("wearLife", self.remaining)?;
        row.set_item("relativeFadeMs", self.pace_ms)?;
        row.set_item("inTraffic", self.traffic)?;
        row.set_item("ageLag", self.lag)?;
        row.set_item("fieldOnTarget", self.switched)?;
        Ok(row)
    }
}

type Schedule = Vec<(i32, Tyre)>;

#[derive(Clone)]
pub(super) struct Prediction {
    pub paths: [Schedule; 5],
    pub(super) responses: Vec<Schedule>,
    // The five display paths replace their middle quantile with the modal
    // stop count. Keep the actual joint timing/count distribution as well.
    pub(super) outcomes: Vec<(Schedule, f64)>,
    lap: i32,
    completed: usize,
    mass: Vec<f64>,
    counts: Vec<f64>,
    mode: usize,
    central: Option<i32>,
    samples: usize,
    prior_cohorts: usize,
    trend: Trend,
}

impl Prediction {
    /// Representative early or delayed service, conditional on the
    /// direction of the response. Prefer smaller deviations from the
    /// driver's plan unless there is proportionally stronger evidence
    /// for a longer one. Count support before applying that preference.
    pub(super) fn response_in(&self, from: i32, until: i32) -> Option<&Schedule> {
        let mut total = 0.;
        let mut peak = 0.;
        let mut choice = None;
        for path in &self.responses {
            let Some(&(at, _)) = path.first() else {
                continue;
            };
            if !(from..until).contains(&at) {
                continue;
            }
            let p = self.mass.get(at as usize).copied().unwrap_or(0.);
            total += p;
            // Paths are ordered. Ties favour the earlier opportunity.
            let shift = self
                .central
                .map_or(1, |planned| (at - planned).abs().max(1));
            let score = p / f64::from(shift);
            if score > peak {
                peak = score;
                choice = Some(path);
            }
        }
        choice.filter(|_| total >= 0.10)
    }

    pub(super) fn extension(&self, our_stop: i32) -> Option<&Schedule> {
        let earliest = (our_stop + 2).max(self.central.map_or(0, |at| at + 1));
        self.response_in(earliest, self.mass.len() as i32)
    }

    pub fn wire(&self, row: &Bound<'_, PyDict>) -> PyResult<()> {
        let percent = |p: f64| (p * 100.).round().clamp(0., 100.) as u16;
        let p = |at: i32| self.mass.get(at as usize).copied().unwrap_or(0.);
        row.set_item(
            "probability",
            [1, 3, 5].map(|n| percent((self.lap..self.lap + n).map(p).sum())),
        )?;
        row.set_item(
            "pitByLap",
            self.mass
                .iter()
                .enumerate()
                .filter(|(_, v)| **v > 0.)
                .map(|(lap, v)| (lap, percent(*v)))
                .collect::<Vec<_>>(),
        )?;
        row.set_item("nextLapProbability", percent(p(self.lap + 1)))?;
        row.set_item("nextPitLap", self.central)?;
        row.set_item("driverLap", self.lap)?;
        row.set_item("expectedStops", self.completed + self.mode)?;
        row.set_item(
            "stopProbabilities",
            self.counts
                .iter()
                .enumerate()
                .map(|(n, x)| (n + self.completed, percent(*x)))
                .collect::<Vec<_>>(),
        )?;
        row.set_item("noMoreStops", percent(self.counts[0]))?;
        row.set_item("peerStints", self.samples)?;
        row.set_item("priorCohorts", self.prior_cohorts)?;
        row.set_item("trend", self.trend.wire(row.py())?)?;
        // Conditional interval for cars with a projected stop. Its width
        // comes from the distribution, not a fixed number of laps.
        let quantile = |q: f64| {
            let mut left = q * (1. - self.counts[0]);
            for (at, &p) in self.mass.iter().enumerate().skip(self.lap as usize) {
                left -= p;
                if p > 0. && left <= 1e-10 {
                    return at as i32;
                }
            }
            self.mass.len() as i32 - 1
        };
        let interval = self
            .central
            .map(|at| (quantile(0.10).min(at), quantile(0.90).max(at)));
        row.set_item("window", interval)?;
        row.set_item(
            "windowMass",
            interval.map(|(a, b)| percent((a..=b).map(p).sum())),
        )?;
        Ok(())
    }
}

struct Candidate {
    path: Schedule,
    score: f64,
}

// Compare actual stints, giving more weight to the same team and stop number.
// Sparse, early stoppers must not pull the entire field into the pits.
fn peer_target(e: &Evidence) -> Option<(f64, f64)> {
    let mut samples = Vec::new();
    for &(length, team, same) in &e.peers {
        if length >= 3 {
            samples.extend(std::iter::repeat_n(
                f64::from(length),
                1 + usize::from(team) + usize::from(same),
            ));
        }
    }
    if samples.is_empty() {
        return None;
    }
    samples.sort_by(f64::total_cmp);
    let target = samples[samples.len() / 2];
    let n = samples.len() as f64;
    Some((target, n / (n + 8.)))
}

fn traffic(race: &Race, cars: &[Car], car: &Car, at: i32) -> f64 {
    let exit = car.gap + race.stop_cost(car, at);
    let ahead = cars
        .iter()
        .filter(|c| {
            c.code != car.code && !c.pitting && c.gap <= exit && exit - c.gap <= REJOIN_TRAFFIC_MS
        })
        .count();
    (race.pass_ms * ahead.min(3) as i64) as f64 / f64::from(1 + at - race.lap)
}

pub(super) fn predict(
    race: &Race,
    cars: &[Car],
    car: &Car,
    e: &Evidence,
    obs: Option<&Measurements>,
    neutral_start: Option<(i32, i32)>,
) -> Option<Prediction> {
    if car.pitting || e.lap == 0 || i32::from(e.lap) >= race.end {
        return None;
    }
    let lap = i32::from(e.lap);
    if lap != race.lap {
        // A car on the other side of the timing line is still running its
        // own lap. Publish that clock and translate for player-time scenarios.
        let mut own = race.clone();
        own.lap = lap;
        let mut driver = car.clone();
        driver.age = i32::from(e.age);
        let mut prediction = predict(&own, cars, &driver, e, obs, neutral_start)?;
        prediction.responses.clear();
        for path in prediction
            .paths
            .iter_mut()
            .chain(prediction.outcomes.iter_mut().map(|(path, _)| path))
        {
            for (at, _) in path.iter_mut() {
                *at = (*at).max(race.lap);
            }
            path.dedup_by_key(|s| s.0);
        }
        return Some(prediction);
    }
    let end = race.end;
    let mut trend = Trend::observed(car, cars, obs);
    let age = i32::from(e.age) + trend.lag;
    let reported = car
        .remaining
        .map(|v| v - trend.lag)
        .unwrap_or(car.tyre.life() - age)
        .max(1);
    // The reported countdown is a service window, while 75% is a
    // physical wear threshold. Slower wear is reserve, not evidence
    // that this driver intends to extend the strategy by multiple laps.
    let left = trend
        .remaining
        .map_or(reported, |m| reported.min((m.ceil() as i32).max(1)));
    let fresh = reported + age;
    let peer = peer_target(e);
    let mut choices = Vec::new();
    let cross = (race.lap..end).find(|n| !car.tyre.suits(race.conditions(*n + 1)));
    let minimum = usize::from(e.minimum);
    let distance = end - race.lap + 1;
    let need_change = car.must_change && cross.is_none();
    let mut limit = f64::from(fresh);
    if let Some(remaining) = trend.remaining {
        let weight = trend.samples as f64 / (trend.samples as f64 + 3.);
        limit += weight * ((remaining + f64::from(age)).clamp(limit * 0.65, limit) - limit);
    } else if let Some(wear) = e.wear.filter(|w| w.is_finite() && *w > 0. && age >= 3) {
        // An initial worn set can bias raw wear/age. Bound this correction.
        let observed = 75. * f64::from(age) / wear;
        limit = 0.7 * limit + 0.3 * observed.clamp(limit * 0.65, limit * 1.2);
    }
    // A forecast is not a stop. Let the cumulative wet/dry pace loss
    // compete against a real pit loss when the fitted set can reach the flag.
    if !car.must_change
        && minimum == 0
        && distance <= left + 1
        && trend
            .remaining
            .is_none_or(|l| l + 1. >= f64::from(distance))
    {
        let stress = (f64::from(end - lap + 1 + age) - limit).max(0.);
        // Driving slicks through a persistent wet spell carries more risk
        // than an I/W mismatch. Use one additional mismatch-lap as a
        // conservative risk budget, bounded by the actual loss of a pit.
        let exposed = (lap + 1..=end).filter(|n| race.conditions(*n) > 0).count();
        let committed_field = trend.switched > 0.5 && race.surface > 0;
        let risk = if car.tyre.suits(0)
            && cross.is_some()
            && (exposed >= 2 || (exposed > 0 && committed_field))
        {
            let surface = race.conditions(cross.unwrap_or(lap) + 1);
            let target = if surface == 2 { Wet } else { Inter };
            let nominal = car.tyre.penalty(surface) - target.penalty(surface);
            let observed = car
                .stock
                .iter()
                .find(|s| s.0 == target && surface == race.surface)
                .map_or(0, |s| -s.1);
            // Cars already mounting the appropriate tyres increase the
            // evidence for a real rather than forecast-only crossover.
            let on_target = if surface == race.surface {
                trend.switched
            } else {
                0.
            };
            // One extra mismatch lap is a safety margin. A majority that
            // already changed on this surface makes the remaining friction
            // risk more credible, even if just the final lap remains.
            ((nominal.max(observed) as f64 + race.loss(lap) as f64 * on_target).round() as i64)
                .min(race.loss(lap))
        } else {
            0
        };
        choices.push(Candidate {
            path: vec![],
            score: (race.duration(car, end, &[]) + risk) as f64 + stress * 3500.,
        });
    }
    // Model a balanced multi-stop run when the driver has already stopped.
    // Estimate the number of legs from usable inventory, never from player pace.
    let mut stock = car
        .stock
        .iter()
        .filter(|s| s.0.suits(race.surface) && (!need_change || s.0 != car.tyre))
        .map(|s| s.2)
        .collect::<Vec<_>>();
    stock.sort_unstable_by(|a, b| b.cmp(a));
    let replacement_life = stock.first().copied();
    let mut capacity = left;
    for (legs, life) in (1..).zip(stock) {
        if capacity >= distance && legs > minimum {
            break;
        }
        capacity += life;
    }
    let stint = age + end - lap + 1;
    let target = |stops: usize| {
        let balanced = f64::from(stint) / (stops + 1) as f64;
        // Share the remaining distance in proportion to usable tyre life.
        // Equal-length legs are a poor prior for a soft-to-hard switch.
        let ratio = replacement_life.map_or(balanced, |next| {
            f64::from(stint) * limit / (limit + f64::from(next) * stops as f64)
        });
        // Use the stock ratio for a first stop. On subsequent legs the
        // primary comparison is the driver's own previous stint.
        // With a neutralised previous visit, lean on the largest
        // available set where it can take a longer final stint.
        let share = if e.done == 0 || (e.previous.is_none() && ratio < balanced) {
            0.5
        } else {
            0.
        };
        let mut target = (balanced + share * (ratio - balanced)).min(limit * 0.90);
        if let Some(ms) = trend.pace_ms {
            target -= (ms as f64 / race.pass_ms.max(1) as f64).clamp(-0.35, 0.85);
        }
        if let Some(&(_, ratio, n)) = e.patterns.iter().find(|(k, r, _)| {
            usize::from(*k) == stops + usize::from(e.done) && (0.0..1.0).contains(r)
        }) {
            let weight = f64::from(n) / (f64::from(n) + 6.);
            target += weight * ((ratio * f64::from(end)).min(limit) - target);
        }
        if let Some(prev) = e.previous.filter(|n| *n >= 3) {
            target = 0.65 * target + 0.35 * f64::from(prev).clamp(limit * 0.4, limit);
        }
        if let Some((observed, weight)) = peer {
            target = target * (1. - weight) + observed * weight;
        }
        target
    };
    // A current pit opportunity, or a crossover, can override normal stint timing.
    let last = (lap + left - 1)
        .max(race.lap)
        .min(end - 1)
        .min(cross.map_or(end, |n| n + 1));
    for at in race.lap.max(lap)..=last {
        let surface = race.conditions(at + 1);
        let length = f64::from(age + at - lap + 1);
        let traffic = traffic(race, cars, car, at);
        let mut best: Vec<Candidate> = Vec::new();
        for tyre in [Soft, Medium, Hard, Inter, Wet] {
            if !tyre.suits(surface)
                || (!car.stock.is_empty() && !car.stock.iter().any(|s| s.0 == tyre))
            {
                continue;
            }
            let (path, missing) = race.stint_stops(car, &[(at, tyre)], |_, _, _, _| {});
            if missing > 0
                || path.len() < minimum
                || (need_change && path.iter().all(|s| s.1 == car.tyre))
            {
                continue;
            }
            let mut cost = race.duration(car, end, &path) as f64 + traffic;
            if cross.is_none() {
                let planned = target(path.len());
                // Service timing uncertainty scales with the intended stint.
                // A long physical life should not dilute a shorter projected
                // cycle, even when the previous stop was under SC or VSC.
                let span = if e.done > 0 {
                    planned.clamp(limit * 0.50, limit)
                } else {
                    limit
                };
                let width = (span * 0.16).max(1.5);
                if let Some(ms) = trend.pace_ms {
                    cost += ms.max(0) as f64 * f64::from((at - lap).min(3));
                }
                cost += 3000. * ((length - planned) / width).powi(2);
            } else if let Some(n) = cross {
                cost += 3500. * f64::from((at - n).abs());
            }
            // Minimise per timing/count pair so duplicate tyre sets add no votes.
            if let Some(existing) = best.iter_mut().find(|x| x.path.len() == path.len()) {
                if cost < existing.score {
                    *existing = Candidate { path, score: cost };
                }
            } else {
                best.push(Candidate { path, score: cost });
            }
        }
        choices.extend(best);
    }
    if choices.is_empty() {
        return None;
    }
    choices.sort_by_key(|c| c.path.first().map_or(end, |s| s.0));
    let best = choices
        .iter()
        .map(|c| c.score)
        .fold(f64::INFINITY, f64::min);
    let mut counts = vec![0.; choices.iter().map(|c| c.path.len()).max()? + 1];
    let mut mass = vec![0.; end as usize];
    let temperature = (f64::from(race.field_pit_ms) * 0.15).clamp(1800., 4500.);
    // Separate the choice of number of stops from the choice of lap. Otherwise
    // ten similar two-stop paths outvote a single, faster run to the finish.
    let mut fastest = vec![f64::INFINITY; counts.len()];
    for c in &choices {
        let k = c.path.len();
        fastest[k] = fastest[k].min(c.score);
    }
    let fewest = choices.iter().map(|c| c.path.len()).min()?;
    let mut normal = vec![0.; counts.len()];
    for c in &mut choices {
        let k = c.path.len();
        c.score = (-(c.score - fastest[k]) / temperature).exp();
        normal[k] += c.score;
    }
    let spare = if fewest == 0 {
        left - distance
    } else {
        capacity - distance
    };
    let reserve =
        ((f64::from(spare) + limit - f64::from(fresh)) / f64::from(stint.max(1))).clamp(-0.2, 0.2);
    let mut bias = if cross.is_some() {
        0.
    } else if fewest == 0 {
        2.2 + reserve * 8.
    } else {
        0.7 + reserve * 14.
    };
    if cross.is_none() && e.done == 0 && fewest == 1 && need_change {
        // A very narrow one-stop window requires almost both sets' entire
        // usable life. A second stop gives the field a tyre margin.
        let window = choices.iter().filter(|p| p.path.len() == 1).count();
        let room = window as f64 / f64::from(end);
        bias -= ((0.12 - room) * 24.).clamp(0., 2.);
    }
    if let Some(previous) = e
        .previous
        .filter(|_| cross.is_none() && fewest == 0 && e.done == 1)
    {
        // After a short first leg, carrying the next set all the way is
        // less plausible, particularly near the end of its usable life.
        let imbalance = f64::from(stint - i32::from(previous)) / f64::from(end);
        bias -= ((imbalance - 0.15) * 10.).clamp(0., 3.) * (1. - reserve.max(0.) * 4.);
    }
    // The neutral laps saved rubber, but a planned second service may
    // survive the restart. Compare the distance *at the change* to an
    // observed fresh spare. Blend that policy with the current cost model
    // only while both complete paths remain feasible. A larger live
    // reserve or driving past the balanced stop weakens this hypothesis.
    if let Some((at, life)) = neutral_start.filter(|&(at, life)| {
        fewest == 0
            && fastest.get(1).is_some_and(|s| s.is_finite())
            && cross.is_none()
            && race.surface == 0
            && car.tyre.suits(0)
            && e.done > 0
            && e.previous.is_none()
            && at > 0
            && at < lap
            && (age - (lap - at - 1)).abs() <= 1
            && car.remaining.is_some()
            && life > 0
            && end - at > life
            && car.stock.iter().any(|s| s.0 == car.tyre && s.2 == life)
    }) {
        let deficit = f64::from(end - at - life);
        let planned = target(1);
        let late = (f64::from(age + 1) - planned).max(0.) / (planned * 0.16).max(1.5);
        // Allow a lap of rounding at the timing line. This is a policy
        // assumption, not an observed intention or a longer physical life.
        trend.neutral_plan_weight =
            deficit / (deficit + f64::from(spare.max(0)) + 1.) * (-late * late).exp();
    }
    let mut total = 0.;
    for c in &mut choices {
        let k = c.path.len();
        let loss = ((fastest[k] - best) / (temperature * 2.)).min(2.5);
        // A narrow window favours one extra service. It is not evidence for
        // an unbounded number of stops.
        let extra = k - fewest;
        let penalty = if extra == 0 {
            0.
        } else {
            bias + 2. * (extra - 1) as f64
        };
        c.score = c.score / normal[k] * (-loss - penalty).exp();
        total += c.score;
        counts[k] += c.score;
    }
    if trend.neutral_plan_weight > 0. {
        let extra = total * trend.neutral_plan_weight / counts[1];
        for c in &mut choices {
            c.score *= 1. - trend.neutral_plan_weight + if c.path.len() == 1 { extra } else { 0. };
        }
        for x in &mut counts {
            *x *= 1. - trend.neutral_plan_weight;
        }
        counts[1] += total * trend.neutral_plan_weight;
    }
    for c in &choices {
        if let Some((at, _)) = c.path.first() {
            mass[*at as usize] += c.score;
        }
    }
    for v in mass.iter_mut().chain(counts.iter_mut()) {
        *v /= total;
    }
    let mode = (0..counts.len()).max_by(|&a, &b| counts[a].total_cmp(&counts[b]))?;
    let quantile = |q: f64, group: Option<usize>| {
        let mut left = q * total * group.map_or(1., |k| counts[k]);
        choices
            .iter()
            .filter(|c| group.is_none_or(|k| c.path.len() == k))
            .find(|c| {
                left -= c.score;
                left <= 0.
            })
            .map_or_else(Vec::new, |c| c.path.clone())
    };
    let mut paths = [0.1, 0.3, 0.5, 0.7, 0.9].map(|q| quantile(q, None));
    paths[2] = quantile(0.5, Some(mode));
    let central = paths[2].first().map(|s| s.0);
    // Keep the most supported complete legal path for each first stop.
    // No timing shifts beyond the driver's original central 80% support.
    let mut responses = Vec::new();
    if !car.past_pit_line && !car.stock.is_empty() {
        let mut before = 0.;
        for group in
            choices.chunk_by(|a, b| a.path.first().map(|s| s.0) == b.path.first().map(|s| s.0))
        {
            let Some(best) = group.iter().max_by(|a, b| a.score.total_cmp(&b.score)) else {
                continue;
            };
            let Some(&(at, _)) = best.path.first() else {
                if counts[0] >= 0.10
                    && !race.neutral
                    && car.remaining.is_some_and(|n| n >= distance)
                    && (lap..=end).all(|n| car.tyre.suits(race.conditions(n)))
                {
                    responses.push(vec![]);
                }
                continue;
            };
            let through = before + mass[at as usize];
            if through > 0.10
                && before < 0.90
                && best.score > 0.
                && race.fitted_shortfall(car, at) == 0
                && (lap..=at).all(|n| car.tyre.suits(race.conditions(n)))
                && best.path.iter().enumerate().all(|(i, (start, tyre))| {
                    let until = best.path.get(i + 1).map_or(end, |s| s.0);
                    (start + 1..=until).all(|n| tyre.suits(race.conditions(n)))
                })
            {
                responses.push(best.path.clone());
            }
            before = through;
        }
    }
    Some(Prediction {
        paths,
        responses,
        outcomes: choices
            .into_iter()
            .filter(|c| c.score > 0.)
            .map(|c| (c.path, c.score / total))
            .collect(),
        lap,
        completed: usize::from(e.done),
        mass,
        counts,
        mode,
        central,
        samples: e.peers.len(),
        prior_cohorts: e.patterns.len(),
        trend,
    })
}
