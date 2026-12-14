//! A draw describes the field, not the player's decision. Reuse the same
//! paths, ordinary pace, service samples and pass opportunities for every
//! schedule on this snapshot. No recorded future or case-count voting.
use super::*;
use std::collections::HashMap;

const DRAWS: usize = 256;
type Schedule = Vec<(i32, Tyre)>;
pub(crate) type Front = (u8, u8, u8, u8); // first and last affected lap, wet surface, percent

// Stable, independently permuted strata. Every marginal samples its entire
// CDF once, even when a rival is added, removed or changes race position.
// The seed never depends on the plan, result, wall clock or recording ID.
fn strata(code: &str, dimension: u64) -> Vec<f64> {
    let mut state = code.bytes().fold(dimension, |s, b| {
        (s ^ u64::from(b)).wrapping_mul(0x100000001b3)
    });
    let mut values: Vec<_> = (0..DRAWS)
        .map(|i| (i as f64 + 0.5) / DRAWS as f64)
        .collect();
    for i in (1..DRAWS).rev() {
        state = state.wrapping_add(0x9e3779b97f4a7c15);
        let mut x = state;
        x = (x ^ (x >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
        x = (x ^ (x >> 27)).wrapping_mul(0x94d049bb133111eb);
        x ^= x >> 31;
        values.swap(i, (x % (i as u64 + 1)) as usize);
    }
    values
}

struct Pace {
    correction: i64,
    mad: i64,
    observed: bool,
}

impl Pace {
    fn estimate(c: &Car, race: &Race) -> Self {
        // One-off delays have already moved the car's live gap. Price the
        // current lap using the live estimate, the rest around typical laps
        // on this set, de-trended by the measured compound slope.
        let mut residuals: Vec<_> = c
            .clean_laps
            .iter()
            .rev()
            .take(5)
            .map(|&(age, ms)| i64::from(ms) - c.lap_time(c.tyre, i32::from(age), race.surface))
            .collect();
        if residuals.len() < 3 || c.pitting || !c.tyre.suits(race.surface) {
            return Self {
                correction: 0,
                mad: 0,
                observed: false,
            };
        }
        let latest = residuals[0];
        let center = median_ms(&mut residuals);
        for v in &mut residuals {
            *v = (*v - center).abs();
        }
        // Preserve reproducible late-stint fade. A solitary slow lap
        // surrounded by normal ones cannot set the pace of every future lap.
        let mad = median_ms(&mut residuals).max(250);
        let fade = (latest - center).abs() <= 3 * mad
            && matches!(c.clean_laps.as_slice(), [..,a,b,d,e]
            if a.0.checked_add(3) == Some(e.0) && a.0<b.0 && b.0<d.0 && d.0<e.0 &&
            a.1<b.1 && b.1<d.1 && d.1<e.1 && i32::from(e.0)+1 == c.age);
        Self {
            correction: if fade { 0 } else { center },
            mad,
            observed: true,
        }
    }

    // One centred residual per driver and calendar lap, sampled from the
    // middle 90% of a logistic with scale set by the measured MAD. Replicate
    // the same innovation across plans while the fitted compound matches.
    // Different compounds have different residuals, not a second source
    // of variance on top of the measured one.
    fn laps(&self, code: &str, race: &Race, fallback: i64, compound: usize) -> Vec<i64> {
        let scale = if self.observed { self.mad } else { fallback } as f64 / 3f64.ln();
        let mut draws = Vec::with_capacity((race.end - race.lap + 1) as usize * DRAWS);
        for n in race.lap..=race.end {
            let (center, spread) = if n == race.lap {
                (0, scale * race.fraction.sqrt())
            } else {
                (self.correction, scale)
            };
            for u in strata(code, 32 + 8 * n as u64 + compound as u64) {
                let p = 0.05 + 0.90 * u;
                draws.push(center + (spread * (p / (1. - p)).ln()).round() as i64);
            }
        }
        draws
    }
}

struct PlayerPace([Vec<i64>; 5]);
impl PlayerPace {
    fn elapsed(&self, race: &Race, me: &Car, stops: &[(i32, Tyre)]) -> Vec<i64> {
        let mut elapsed = vec![0; self.0[0].len()];
        let mut tyre = me.tyre;
        let mut next = stops.iter().peekable();
        let mut running = [0; DRAWS];
        for (lap, times) in (race.lap..=race.end).zip(elapsed.as_chunks_mut::<DRAWS>().0) {
            // The in-lap still uses the old set unless the timing line was
            // crossed in the lane before service.
            let stop = next.next_if(|s| s.0 == lap).map(|s| s.1);
            if me.pitting && me.past_pit_line && !me.fitted_in_pit && lap == race.lap {
                tyre = stop.unwrap_or(tyre);
            }
            let start = (lap - race.lap) as usize * DRAWS;
            let draws = &self.0[tyre as usize][start..start + DRAWS];
            for s in 0..DRAWS {
                running[s] += draws[s];
            }
            times.copy_from_slice(&running);
            tyre = stop.unwrap_or(tyre);
        }
        elapsed
    }
}

// The forecast percentage is used for one coherent rain front. Subsequent
// reports of that same shower are not independent coin flips. Never alter
// the measured current lap or infer a probability for a safety car.
fn weather(race: &Race, front: Option<Front>) -> PyResult<Vec<(Race, f64)>> {
    let Some((start, end, wet, pct)) = front else {
        return Ok(vec![(race.clone(), 1.)]);
    };
    if i32::from(start) <= race.lap
        || end < start
        || i32::from(end) > race.end
        || !matches!(wet, 1 | 2)
        || pct > 100
    {
        return Err(PyValueError::new_err("invalid rain front"));
    }
    let mut cases = Vec::new();
    for (surface, share) in [(wet, pct), (0, 100 - pct)] {
        if share == 0 {
            continue;
        }
        let mut variant = race.clone();
        variant.outlook.retain(|&(n, _)| n < start || n > end);
        variant.outlook.push((start, surface));
        if i32::from(end) < race.end && !variant.outlook.iter().any(|&(n, _)| n == end + 1) {
            variant
                .outlook
                .push((end + 1, race.conditions(i32::from(end) + 1)));
        }
        variant.outlook.sort_unstable_by_key(|s| s.0);
        cases.push((variant, f64::from(share) / 100.));
    }
    Ok(cases)
}

// One block of [draw][lap][driver] clocks for a single weather path.
struct Block {
    race: Race,
    changed_surface: bool,
    clocks: Vec<(i64, bool)>,
    weight: f64,
}

pub(in crate::forecast) struct Model {
    blocks: Vec<Block>,
    bounds: Vec<Vec<i64>>,
    weights: Vec<f64>,
    pace: PlayerPace,
    retention: Vec<Vec<f64>>,
    service: Vec<Vec<(u32, u32)>>,
    queue: u32,
    summary: (usize, usize, i64, i64, usize),
    cache: HashMap<Schedule, Price>,
}

struct Price {
    times: Vec<i64>,
    rank: f64,
    time: f64,
    delay: f64,
    traffic: f64,
}

fn path_indices(c: &Car) -> Vec<usize> {
    let Some(p) = c.prediction.as_ref().filter(|p| !p.outcomes.is_empty()) else {
        return vec![0; DRAWS];
    };
    let mut cumulative = 0.;
    let cdf: Vec<_> = p
        .outcomes
        .iter()
        .map(|(_, w)| {
            cumulative += w;
            cumulative
        })
        .collect();
    strata(&c.code, 2)
        .into_iter()
        .map(|u| cdf.partition_point(|&v| v < u).min(cdf.len() - 1))
        .collect()
}

fn validate_schedule(field: &Field<'_>, stops: &[(i32, Tyre)]) -> PyResult<()> {
    if stops
        .iter()
        .any(|s| !(field.race.lap..field.race.end).contains(&s.0))
        || stops.windows(2).any(|s| s[0].0 >= s[1].0)
    {
        return Err(PyValueError::new_err("invalid stop sequence"));
    }
    Ok(())
}

impl Model {
    pub(in crate::forecast) fn new(
        field: &Field<'_>,
        delays: Option<&DelayInputs>,
        front: Option<Front>,
        predict_rival: impl Fn(&Race, &Car) -> Option<rivals::Prediction>,
    ) -> PyResult<Self> {
        let me = &field.cars[field.player];
        let count = field.cars.len();
        let race = field.race;
        let len = (race.end - race.lap + 1) as usize;
        let paces: Vec<_> = field.cars.iter().map(|c| Pace::estimate(c, race)).collect();
        let mut measured: Vec<_> = paces.iter().filter(|p| p.observed).map(|p| p.mad).collect();
        let fallback = if measured.is_empty() {
            600
        } else {
            median_ms(&mut measured)
        };
        let mut blocks = Vec::new();
        let mut weights = Vec::new();
        let mut bounds = Vec::new();
        for (variant, probability) in weather(race, front)? {
            let weight = probability / DRAWS as f64;
            blocks.push(Block {
                changed_surface: (race.lap + 1..=race.end)
                    .any(|lap| variant.conditions(lap) != race.conditions(lap)),
                race: variant,
                clocks: vec![(0, false); DRAWS * len * count],
                weight,
            });
            weights.extend(std::iter::repeat_n(weight, DRAWS));
            bounds.extend((0..DRAWS).map(|_| Vec::with_capacity(count - 1)));
        }
        let mut retention = Vec::new();
        for (i, c) in field.cars.iter().enumerate() {
            retention.push(strata(&c.code, 3));
            if i == field.player {
                continue;
            }
            // Each rival has one sampled tyre path per draw, common to
            // every candidate. Accumulate the same per-lap noise process.
            let mut offsets = paces[i].laps(&c.code, race, fallback, 5);
            for j in DRAWS..offsets.len() {
                offsets[j] += offsets[j - DRAWS];
            }
            for (b, block) in blocks.iter_mut().enumerate() {
                // A missed shower must not leave the field on intermediates.
                // Use the same driver quantile for both conditional CDFs.
                // Unknown drivers keep the normal unobserved fallback.
                let mut alternate;
                let fallback;
                let (driver, default) = if block.changed_surface {
                    alternate = c.clone();
                    alternate.prediction = None;
                    alternate.prediction = predict_rival(&block.race, &alternate);
                    fallback = if alternate.prediction.is_none() {
                        let at = block.race.rival_stop(&alternate, 0);
                        block.race.fallback_stops(&alternate, at)
                    } else {
                        Vec::new()
                    };
                    (&alternate, &fallback)
                } else {
                    (c, &field.schedules[i])
                };
                let chosen = path_indices(driver);
                let mut cache = HashMap::new();
                for (s, &index) in chosen.iter().enumerate() {
                    let (timeline, finish) = cache.entry(index).or_insert_with(|| {
                        let path = driver
                            .prediction
                            .as_ref()
                            .and_then(|p| p.outcomes.get(index))
                            .map_or(default, |v| &v.0);
                        let timeline: Vec<_> = (race.lap..=race.end)
                            .map(|n| {
                                (
                                    block.race.at_exit(c, path, n),
                                    path.iter().any(|s| s.0 == n),
                                )
                            })
                            .collect();
                        let finish = c.gap + c.penalty + block.race.duration(c, race.end, path)
                            - me.gap
                            - i64::from(i < field.player);
                        (timeline, finish)
                    });
                    for (n, &(ms, pit)) in timeline.iter().enumerate() {
                        let j = s * len + n;
                        block.clocks[j * count + i] = (ms + offsets[n * DRAWS + s], pit);
                    }
                    bounds[b * DRAWS + s].push(*finish + offsets[(len - 1) * DRAWS + s]);
                }
            }
        }
        for row in &mut bounds {
            row.sort_unstable();
        }
        let mut service = Vec::new();
        let queue = delays.map_or(0, |d| d.0);
        if let Some((_, observed)) = delays.filter(|d| !d.1.is_empty()) {
            for n in 0..8 {
                service.push(
                    strata(&me.code, 4 + n)
                        .into_iter()
                        .map(|u| observed[(u * observed.len() as f64) as usize])
                        .collect(),
                );
            }
        }
        let mine = &paces[field.player];
        let summary = (
            field.cars.iter().filter(|c| c.prediction.is_some()).count(),
            measured.len(),
            mine.correction,
            if mine.observed { mine.mad } else { fallback },
            delays.map_or(0, |d| d.1.len()),
        );
        Ok(Self {
            blocks,
            bounds,
            weights,
            pace: PlayerPace(std::array::from_fn(|i| {
                mine.laps(&me.code, race, fallback, i)
            })),
            retention,
            service,
            queue,
            summary,
            cache: HashMap::new(),
        })
    }

    fn price(&self, field: Traffic<'_>, stops: &[(i32, Tyre)]) -> Price {
        let me = &field.cars[field.player];
        let count = field.cars.len();
        let mut price = Price {
            times: Vec::with_capacity(self.weights.len()),
            rank: 0.,
            time: 0.,
            delay: 0.,
            traffic: 0.,
        };
        let pace = self.pace.elapsed(field.race, me, stops);
        let mut scratch = TrafficScratch::default();
        for block in &self.blocks {
            let race = &block.race;
            let len = (race.end - race.lap + 1) as usize;
            let nominal = race.duration(me, race.end, stops) + me.penalty;
            let own: Vec<_> = (race.lap..=race.end)
                .map(|n| race.at_exit(me, stops, n))
                .collect();
            let mut service = vec![0_i64; len];
            for s in 0..DRAWS {
                let idx = |n| s * len + (n - race.lap) as usize;
                let mut delay = 0;
                if !self.service.is_empty() || self.queue > 0 {
                    service.fill(0);
                    for (j, &(n, _)) in stops.iter().enumerate() {
                        // A confirmed occupied box only affects the current
                        // lap. Do not transplant neutral/dry samples across
                        // a restart or a change in surface.
                        if (n == race.lap || !race.neutral) && race.conditions(n) == race.surface {
                            let (before, occupied) = self.service.get(j).map_or((0, 0), |v| v[s]);
                            let wait = if n == race.lap { self.queue } else { 0 };
                            delay += i64::from(wait.max(before)) + i64::from(occupied);
                        }
                        let start = (n - race.lap) as usize;
                        let end = stops.get(j + 1).map_or(len, |p| (p.0 - race.lap) as usize);
                        service[start..end].fill(delay);
                    }
                }
                let congestion = field.resolve_clocks::<false>(
                    &mut scratch,
                    stops,
                    race.end,
                    0,
                    |n, after| {
                        let lap = (n - race.lap) as usize;
                        own[lap] + pace[lap * DRAWS + s] + service[lap - usize::from(!after)]
                    },
                    |i, n| block.clocks[idx(n) * count + i].0,
                    |i, n| block.clocks[idx(n) * count + i].1,
                    |i, attempts| {
                        if self.retention[i][s] < race.hold_rate.powi(attempts) {
                            1.
                        } else {
                            0.
                        }
                    },
                );
                let elapsed = nominal + pace[(len - 1) * DRAWS + s] + congestion.loss + delay;
                let rank = rank(&self.bounds[price.times.len()], elapsed);
                price.rank += block.weight * f64::from(rank);
                price.time += block.weight * elapsed as f64;
                price.delay += block.weight * delay as f64;
                price.traffic += block.weight * congestion.loss as f64;
                price.times.push(elapsed);
            }
        }
        price
    }

    // Only big searches pay for helper threads. Every schedule is independent:
    // keep the same draw order, clocks and floating-point reductions. All
    // Python work and cache mutation stay on the caller, scoped to this frame.
    pub(in crate::forecast) fn prepare(
        &mut self,
        field: &Field<'_>,
        paths: &[Schedule],
    ) -> PyResult<()> {
        if paths.len().saturating_mul(self.weights.len()) < 256 * DRAWS {
            return Ok(());
        }
        let workers = std::thread::available_parallelism().map_or(1, |n| (n.get() / 2).clamp(1, 3));
        if workers == 1 {
            return Ok(());
        }
        for path in paths {
            validate_schedule(field, path)?;
        }
        let field = field.traffic_context();
        let batch = |start| {
            paths
                .iter()
                .skip(start)
                .step_by(workers)
                .filter(|s| !self.cache.contains_key(*s))
                .map(|s| (s.clone(), self.price(field, s)))
                .collect::<Vec<_>>()
        };
        let prepared = std::thread::scope(|scope| -> PyResult<_> {
            // If an OS thread cannot start, publish() prices its cache misses
            // on the caller. Never drop a candidate or change the sample size.
            let handles: Vec<_> = (1..workers)
                .filter_map(|start| {
                    std::thread::Builder::new()
                        .spawn_scoped(scope, move || batch(start))
                        .ok()
                })
                .collect();
            let mut prices = batch(0);
            for handle in handles {
                prices.extend(
                    handle
                        .join()
                        .map_err(|_| PyValueError::new_err("rank calculation failed"))?,
                );
            }
            Ok(prices)
        })?;
        self.cache.extend(prepared);
        Ok(())
    }

    pub(in crate::forecast) fn publish(
        &mut self,
        field: &Field<'_>,
        row: &Bound<'_, PyDict>,
        stops: &[(i32, Tyre)],
        accepted: bool,
    ) -> PyResult<()> {
        validate_schedule(field, stops)?;
        if !self.cache.contains_key(stops) {
            let price = self.price(field.traffic_context(), stops);
            self.cache.insert(stops.to_vec(), price);
        }
        let price = &self.cache[stops];
        let result = PyDict::new(row.py());
        result.set_item("rank", price.rank)?;
        result.set_item("timeMs", price.time.round() as i64)?;
        result.set_item("delayMs", price.delay.round() as i64)?;
        result.set_item("trafficMs", price.traffic.round() as i64)?;
        row.set_item(
            if accepted {
                "acceptedExpectation"
            } else {
                "expectation"
            },
            result,
        )?;
        row.set_item(
            if accepted {
                "_holdTimes"
            } else {
                "_finishTimes"
            },
            &price.times,
        )
    }

    pub(in crate::forecast) fn wire(
        self,
        row: &Bound<'_, PyDict>,
        front: Option<Front>,
    ) -> PyResult<()> {
        let model = PyDict::new(row.py());
        let (drivers, observed, offset, mad, services) = self.summary;
        model.set_item("draws", self.weights.len())?;
        model.set_item("pairedDraws", DRAWS)?;
        model.set_item("rivalDistributions", drivers)?;
        model.set_item("measuredPaces", observed)?;
        model.set_item("paceCorrectionMs", offset)?;
        model.set_item("paceMadMs", mad)?;
        model.set_item("serviceSamples", services)?;
        model.set_item("rainWindow", front)?;
        row.set_item("rankModel", model)?;
        row.set_item("_rankCases", (self.weights, self.bounds))
    }
}

fn rank(bounds: &[i64], ms: i64) -> i32 {
    1 + bounds.partition_point(|&t| t < ms) as i32
}

type Cases = (Vec<f64>, Vec<Vec<i64>>);
type Trial = (Vec<i64>, Option<u32>);

#[derive(Default)]
struct Comparison {
    hold: f64,
    attack: f64,
    cleared: f64,
    up: f64,
    down: f64,
    gain: f64,
    loss: f64,
    time: f64,
    resolution: f64,
}

fn paired(cases: &Cases, before: &[i64], after: &[i64], margin: u32, draws: usize) -> Comparison {
    let mut result = Comparison::default();
    let mut effects = vec![0.; draws];
    for (i, (((&weight, limits), &a), &b)) in cases
        .0
        .iter()
        .zip(&cases.1)
        .zip(before)
        .zip(after)
        .enumerate()
    {
        let left = rank(limits, a);
        let right = rank(limits, b);
        let swing = left - right;
        result.hold += weight * f64::from(left);
        result.attack += weight * f64::from(right);
        let effect = weight * f64::from(left - rank(limits, b.saturating_add(i64::from(margin))));
        result.cleared += effect;
        if draws > 0 {
            effects[i % draws] += effect * draws as f64;
        }
        result.time += weight * (a as f64 - b as f64);
        if swing > 0 {
            result.up += weight;
            result.gain += weight * f64::from(swing);
        } else if swing < 0 {
            result.down += weight;
            result.loss -= weight * f64::from(swing);
        }
    }
    // Use a one-standard-error scale as a numerical resolution check,
    // not a confidence interval or a count of independent races. Weather
    // branches share draws and must be recombined before computing spread.
    // For an explicit probability table there is no sampling step.
    if draws > 1 {
        let sse = effects
            .iter()
            .map(|v| (v - result.cleared).powi(2))
            .sum::<f64>();
        result.resolution = (sse / (draws as f64 * (draws - 1) as f64)).sqrt();
    }
    result
}

/// Every plan faces the same draw and the same tie break. A timing
/// margin is a separate robustness test, never another probability.
#[pyfunction(signature=(cases,hold,options,draws=None))]
pub(crate) fn score_rank_options<'py>(
    py: Python<'py>,
    cases: Cases,
    hold: Vec<i64>,
    options: Vec<Trial>,
    draws: Option<usize>,
) -> PyResult<Vec<Bound<'py, PyDict>>> {
    let n = cases.0.len();
    if n == 0
        || draws.is_some_and(|d| d < 2 || d > n || !n.is_multiple_of(d))
        || n != cases.1.len()
        || n != hold.len()
        || cases.0.iter().any(|p| !p.is_finite() || *p < 0.)
        || (cases.0.iter().sum::<f64>() - 1.).abs() > 1e-8
        || cases
            .1
            .iter()
            .any(|b| b.len() != cases.1[0].len() || b.len() > 23 || !b.is_sorted())
        || options.iter().any(|o| o.0.len() != n)
    {
        return Err(PyValueError::new_err("invalid paired finish distribution"));
    }
    options
        .iter()
        .map(|(times, margin)| {
            let v = paired(
                &cases,
                &hold,
                times,
                margin.unwrap_or(0),
                draws.unwrap_or(0),
            );
            let row = PyDict::new(py);
            let prob = |p: f64| p.clamp(0., 1.);
            row.set_item("holdRank", v.hold)?;
            row.set_item("attackRank", v.attack)?;
            row.set_item("gain", v.gain - v.loss)?;
            row.set_item("gainAfterError", margin.map(|_| v.cleared))?;
            row.set_item("samplingResolution", v.resolution)?;
            row.set_item("gainProbability", prob(v.up))?;
            row.set_item("sameProbability", prob(1. - v.up - v.down))?;
            row.set_item("lossProbability", prob(v.down))?;
            row.set_item("placesWon", v.gain)?;
            row.set_item("placesLost", v.loss)?;
            row.set_item("timeGainMs", v.time.round() as i64)?;
            Ok(row)
        })
        .collect()
}
