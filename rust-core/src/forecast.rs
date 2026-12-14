//! Race projections in milliseconds. Stop numbers denote the in-lap, with the
//! service at its end. Timing gaps are measured at the current race snapshot.
use pyo3::{exceptions::PyValueError, prelude::*, types::PyDict};
pub(crate) mod attack;
mod candidates;
mod late_stint;
pub(crate) mod rivals;
mod tactics;

const REJOIN_TRAFFIC_MS: i64 = 3000;

#[derive(Clone, Copy, PartialEq, Eq, Hash)]
enum Tyre {
    Soft,
    Medium,
    Hard,
    Inter,
    Wet,
}
use Tyre::*;
impl Tyre {
    fn parse(code: &str) -> PyResult<Self> {
        match code {
            "S" => Ok(Soft),
            "M" => Ok(Medium),
            "H" => Ok(Hard),
            "I" => Ok(Inter),
            "W" => Ok(Wet),
            _ => Err(PyValueError::new_err("unknown tyre")),
        }
    }
    fn surface(self) -> u8 {
        match self {
            Inter => 1,
            Wet => 2,
            _ => 0,
        }
    }
    fn suits(self, surface: u8) -> bool {
        match surface {
            0 => !matches!(self, Inter | Wet),
            1 => self == Inter,
            _ => self == Wet,
        }
    }
    fn code(self) -> &'static str {
        match self {
            Soft => "S",
            Medium => "M",
            Hard => "H",
            Inter => "I",
            Wet => "W",
        }
    }
    fn life(self) -> i32 {
        match self {
            Soft => 13,
            Medium => 19,
            Hard => 26,
            Inter => 22,
            Wet => 25,
        }
    }
    fn wear(self) -> i64 {
        match self {
            Soft => 145,
            Medium => 90,
            Hard => 55,
            Inter => 95,
            Wet => 80,
        }
    }
    fn penalty(self, surface: u8) -> i64 {
        match (surface, self) {
            (0, Soft) => -450,
            (0, Medium) => 0,
            (0, Hard) => 400,
            (0, Inter) => 3500,
            (0, Wet) => 6500,
            (1, Inter) => 2000,
            (1, Wet) => 3600,
            (1, _) => 6400,
            (_, Wet) => 4700,
            (_, Inter) => 7600,
            _ => 12000,
        }
    }
}

#[derive(Clone)]
struct Car {
    code: String,
    clean_laps: Vec<(u8, u32)>,
    gap: i64,
    tyre: Tyre,
    age: i32,
    base: i64,
    current_offset: i64,
    wear: i64,
    spread: i64,
    remaining: Option<i32>,
    stock: Vec<(Tyre, i64, i32)>,
    penalty: i64,
    serve_penalty: bool,
    pitting: bool,
    fitted_in_pit: bool,
    past_pit_line: bool,
    player: bool,
    accrued_pit_ms: Option<u32>,
    compound_wear: Vec<(Tyre, i64)>,
    must_change: bool,
    prediction: Option<rivals::Prediction>,
}
// All callers provide non-empty, bounded lap or residual samples.
fn median_ms(values: &mut [i64]) -> i64 {
    values.sort_unstable();
    (values[(values.len() - 1) / 2] + values[values.len() / 2]) / 2
}

impl Car {
    // Use the fitted set for the player's ordinary pace forecast. Two
    // successive differences share a lap. A single fast opening lap or a
    // gap in the valid laps must not make every remaining lap expensive.
    fn fitted_pace_slope(&self) -> Option<i64> {
        let laps = &self.clean_laps[self.clean_laps.len().saturating_sub(5)..];
        if laps.len() < 3 || laps.windows(2).any(|w| w[0].0 >= w[1].0) {
            return None;
        }
        // Median of all within-set pair slopes, in ms per *tyre* lap.
        // An excluded lap still ages the tyre. The pair count is not an
        // independent sample count. The prior still has three votes.
        let mut slopes = [0_i64; 10];
        let mut count = 0;
        for (i, &(age, ms)) in laps.iter().enumerate() {
            for &(other_age, other_ms) in &laps[..i] {
                slopes[count] = (i64::from(ms) - i64::from(other_ms)) / i64::from(age - other_age);
                count += 1;
            }
        }
        let pairs = &mut slopes[..count];
        let center = median_ms(pairs);
        for value in pairs.iter_mut() {
            *value = (*value - center).abs();
        }
        // Only project the change beyond the ordinary scatter of the
        // observed slopes, symmetrically for quicker and slower stints.
        let mad = median_ms(pairs);
        let prior = self.tyre.wear();
        let trend = prior.clamp(center - mad, center + mad);
        let n = laps.len() as i64 - 1;
        Some(((trend * n + 3 * prior) / (n + 3)).clamp(25, 350))
    }

    // A second price for optional extra services. On the fitted tyre the
    // centre case may follow two large changes for the entire distance.
    // Test the saving against a quieter, repeatable ageing rate as well.
    // Confirm it from adjacent laps on this set, not a prior driver or stint.
    fn service_reference(&self) -> Self {
        let mut reference = self.clone();
        reference.stock.clear();
        let prior = self.tyre.wear();
        if self.wear <= prior {
            return reference;
        }
        let mut deltas: Vec<_> = self
            .clean_laps
            .windows(2)
            .filter(|p| p[0].0.checked_add(1) == Some(p[1].0))
            .map(|p| i64::from(p[1].1) - i64::from(p[0].1))
            .collect();
        let supported = if deltas.len() >= 3 {
            // Use a lower centre minus the typical absolute deviation.
            // This is a sensitivity scenario, not a statistical bound.
            let lower = (deltas.len() - 1) / 2;
            deltas.sort_unstable();
            let centre = deltas[lower];
            for value in &mut deltas {
                *value = (*value - centre).abs();
            }
            deltas.sort_unstable();
            (centre - deltas[deltas.len() / 2]).max(prior)
        } else {
            prior
        };
        reference.wear = self.wear.min(supported);
        // Pace today is measured. Only the benefit of replacing the set
        // and its future age slope should change in this sensitivity case.
        reference.base += (self.wear - reference.wear) * i64::from(self.age);
        reference
    }

    // Finish the ongoing lap at the live split estimate, but do not project
    // one traffic delay or one burst of ERS onto every lap after it.
    fn settle_pace(&mut self, reference: i64) {
        let recent = &self.clean_laps[self.clean_laps.len().saturating_sub(5)..];
        if self.pitting
            || recent.len() < 3
            || i32::from(recent[recent.len() - 1].0) + 1 != self.age
            || recent
                .windows(2)
                .any(|pair| pair[0].0.checked_add(1) != Some(pair[1].0))
        {
            return;
        }
        // A sustained slow-down is evidence for the late-stint model.
        let last = &recent[recent.len() - 3..];
        if last[0].1 < last[1].1 && last[1].1 < last[2].1 && reference >= i64::from(last[2].1) {
            return;
        }
        let mut times = [0i64; 5];
        let times = &mut times[..recent.len()];
        for (ms, (_, value)) in times.iter_mut().zip(recent) {
            *ms = i64::from(*value);
        }
        let pace = median_ms(times);
        for ms in times.iter_mut() {
            *ms = (*ms - pace).abs();
        }
        let bound = (3 * median_ms(times)).max(500);
        let delta = reference - pace;
        // Preserve ordinary variation. Only the portion outside the recent
        // range is local to this lap. Price future tyre ageing separately.
        self.current_offset = delta - delta.clamp(-bound, bound);
        self.base -= self.current_offset;
    }
    fn replacement(&self, surface: u8, default: Tyre, laps: i32) -> Tyre {
        self.stock
            .iter()
            .min_by_key(|(tyre, delta, life)| {
                let suitable = match surface {
                    0 => !matches!(tyre, Inter | Wet),
                    1 => *tyre == Inter,
                    _ => *tyre == Wet,
                };
                (
                    !suitable,
                    self.must_change && *tyre == self.tyre && !matches!(tyre, Inter | Wet),
                    (laps - life).max(0),
                    *delta,
                )
            })
            .map_or(default, |s| s.0)
    }
    fn new_lap(&self, tyre: Tyre, surface: u8) -> i64 {
        self.stock.iter().find(|s| s.0 == tyre).map_or_else(
            || self.lap_time(tyre, 0, surface),
            |s| self.lap_time(self.tyre, self.age, surface) + s.1,
        )
    }
    fn lap_time(&self, tyre: Tyre, age: i32, surface: u8) -> i64 {
        self.base + tyre.penalty(surface) + self.degradation(tyre) * i64::from(age)
    }
    fn degradation(&self, tyre: Tyre) -> i64 {
        if tyre == self.tyre {
            self.wear
        } else {
            self.compound_wear
                .iter()
                .find(|v| v.0 == tyre)
                .map_or(tyre.wear(), |v| v.1)
        }
    }
}

pub(crate) fn pit_loss_ms(ms: u32, neutral: bool) -> u32 {
    if neutral {
        (u64::from(ms) * 6 / 10) as u32
    } else {
        ms
    }
}

#[derive(Clone)]
struct Race {
    lap: i32,
    end: i32,
    surface: u8,
    rain_starting: bool,
    pit_ms: u32,
    field_pit_ms: u32,
    neutral: bool,
    neutral_loss: Option<u32>,
    current_loss: Option<u32>,
    fraction: f64,
    pass_ms: i64,
    hold_rate: f64,
    warmup: Vec<(Tyre, i64)>,
    outlook: Vec<(u8, u8)>,
    stock: Vec<(Tyre, i64, i32)>,
}
impl Race {
    fn fitted_shortfall(&self, car: &Car, stop: i32) -> i32 {
        car.remaining
            .map_or(0, |left| (stop - self.lap + 1 - left.max(1)).max(0))
    }
    fn conditions(&self, lap: i32) -> u8 {
        if let Some((_, surface)) = self
            .outlook
            .iter()
            .rev()
            .find(|(at, _)| i32::from(*at) <= lap)
        {
            return *surface;
        }
        if self.rain_starting && lap >= self.lap + 2 {
            1
        } else {
            self.surface
        }
    }
    fn replacement(&self, lap: i32, dry: Tyre) -> Tyre {
        match self.conditions(lap + 1) {
            1 => Inter,
            2 => Wet,
            _ => dry,
        }
    }
    fn loss(&self, lap: i32) -> i64 {
        if lap == self.lap {
            if let Some(ms) = self.current_loss {
                return i64::from(ms);
            }
        }
        if self.neutral && lap == self.lap {
            if let Some(ms) = self.neutral_loss {
                return i64::from(ms);
            }
        }
        i64::from(pit_loss_ms(self.pit_ms, self.neutral && lap == self.lap))
    }
    fn stop_cost(&self, car: &Car, lap: i32) -> i64 {
        let loss = if car.player {
            self.loss(lap)
        } else if self.neutral && lap == self.lap {
            i64::from(
                self.neutral_loss
                    .unwrap_or_else(|| pit_loss_ms(self.field_pit_ms, true)),
            )
        } else {
            i64::from(self.field_pit_ms)
        };
        if car.pitting && lap == self.lap {
            (loss - i64::from(car.accrued_pit_ms.unwrap_or(0))).max(0)
        } else {
            loss
        }
    }
    // Extend a live candidate when the next stint exceeds the game's set life.
    // Consume each physical set once and reserve sets for the driver's later stops.
    fn stint_stops(
        &self,
        car: &Car,
        stops: &[(i32, Tyre)],
        mut report: impl FnMut(i32, i32, Tyre, &'static str),
    ) -> (Vec<(i32, Tyre)>, i32) {
        if car.stock.is_empty() {
            return (stops.to_vec(), 0);
        }
        let mut plan = Vec::new();
        let mut used = Vec::new();
        let mut missing = 0;
        for (index, &(mut at, mut tyre)) in stops.iter().enumerate() {
            let end = stops.get(index + 1).map_or(self.end, |s| s.0);
            loop {
                plan.push((at, tyre));
                let Some((id, (_, _, life))) = car
                    .stock
                    .iter()
                    .enumerate()
                    .find(|(id, s)| s.0 == tyre && !used.contains(id))
                else {
                    report(at + 1, end, tyre, "stock");
                    missing += end - at;
                    break;
                };
                used.push(id);
                let crossover = self.outlook.iter().find(|(n, surface)| {
                    i32::from(*n) > at + 1
                        && i32::from(*n) <= end
                        && *surface != self.conditions(at + 1)
                        && !tyre.suits(*surface)
                });
                // I and W overlap. A short forecast-only change late in a
                // wet stint should not force a whole extra stop. Compare a
                // conservative upper bound on the switch benefit (including
                // a full tyre-age reset) with the service time. Dry/wet
                // transitions and sets that run out still need a new stint.
                if let Some((next, _)) = crossover {
                    let first = i32::from(*next);
                    if matches!(tyre, Inter | Wet)
                        && end - at <= *life
                        && (first..=end).all(|n| self.conditions(n) > 0)
                    {
                        let gain: i64 = (first..=end)
                            .map(|n| {
                                let weather = self.conditions(n);
                                let best = if weather == 1 { Inter } else { Wet };
                                (tyre.penalty(weather) - best.penalty(weather)).max(0)
                                    + i64::from(n - at - 1) * car.degradation(tyre)
                            })
                            .sum();
                        if gain < self.loss(first - 1) {
                            break;
                        }
                    }
                }
                let next_lap = crossover.map_or(at + life, |s| (at + life).min(i32::from(s.0) - 1));
                let expired = next_lap == at + life;
                if next_lap >= end {
                    break;
                }
                at = next_lap;
                let surface = self.conditions(at + 1);
                let Some(next) = car
                    .stock
                    .iter()
                    .enumerate()
                    .filter(|(id, s)| {
                        !used.contains(id)
                            && car
                                .stock
                                .iter()
                                .enumerate()
                                .filter(|(n, set)| set.0 == s.0 && !used.contains(n))
                                .count()
                                > stops[index + 1..].iter().filter(|r| r.1 == s.0).count()
                            && match surface {
                                0 => !matches!(s.0, Inter | Wet),
                                1 => s.0 == Inter,
                                _ => s.0 == Wet,
                            }
                    })
                    .min_by_key(|(_, s)| ((end - at - s.2).max(0), s.1))
                else {
                    report(at + 1, end, tyre, if expired { "life" } else { "weather" });
                    missing += end - at;
                    break;
                };
                tyre = next.1 .0;
            }
        }
        (plan, missing)
    }
    // Elapsed driving and service from the snapshot through the end of a lap.
    fn duration(&self, car: &Car, through: i32, stops: &[(i32, Tyre)]) -> i64 {
        self.duration_costs(car, through, stops).iter().sum()
    }
    // Additive costs from the same laps priced by the forecast. The radio
    // can explain the largest saving without inferring a cause from wear %.
    fn duration_costs(&self, car: &Car, through: i32, stops: &[(i32, Tyre)]) -> [i64; 4] {
        // Only extrapolate sustained acceleration on consecutive, clean laps.
        // An isolated slide is already paid in actual remaining rubber.
        let fade = match car.clean_laps.as_slice() {
            [.., a, b, c, d]
                if a.0.checked_add(3) == Some(d.0)
                    && a.0 < b.0
                    && b.0 < c.0
                    && c.0 < d.0
                    && a.1 < b.1
                    && b.1 < c.1
                    && c.1 < d.1
                    && i32::from(d.0) + 1 == car.age =>
            {
                let early = i64::from(b.1 - a.1);
                let late = i64::from((d.1 - c.1).min(c.1 - b.1));
                (late - early.max(car.wear)).clamp(0, car.spread)
            }
            _ => 0,
        };
        let mut tyre = car.tyre;
        let mut age = car.age;
        let (mut pits, mut ageing, mut pace, mut warm) = (0, 0, 0, 0);
        let mut used_original = true;
        let mut adjustment = 0;
        let mut used = Vec::new();
        let mut mount = |new| {
            car.stock
                .iter()
                .enumerate()
                .find(|(i, (t, _, _))| *t == new && !used.contains(i))
                .map_or(0, |(i, (_, delta, _))| {
                    used.push(i);
                    car.lap_time(car.tyre, car.age, self.surface) + delta
                        - car.lap_time(new, 0, self.surface)
                })
        };
        let warmup = |tyre| self.warmup.iter().find(|s| s.0 == tyre).map_or(0, |s| s.1);
        for lap in self.lap..=through {
            let stop = stops.iter().find(|s| s.0 == lap).map(|s| s.1);
            let in_lane = car.pitting && lap == self.lap;
            if in_lane && car.fitted_in_pit {
                pits += self.stop_cost(car, lap);
                if car.past_pit_line {
                    warm += (warmup(tyre) as f64 * self.fraction).round() as i64;
                } else if lap < through {
                    warm += warmup(tyre);
                }
            } else if let Some(new) = stop.filter(|_| in_lane && car.past_pit_line) {
                // The timing line was inside the lane, before the box. The
                // remaining on-track distance is already part of the out-lap.
                pits += self.stop_cost(car, lap);
                tyre = new;
                used_original = false;
                age = 0;
                adjustment = mount(new);
                warm += (warmup(new) as f64 * self.fraction).round() as i64;
            }
            let extra = if used_original && self.conditions(lap) == self.surface {
                i64::from((lap - self.lap).min(3)) * fade
            } else {
                0
            };
            let worn = car.degradation(tyre) * i64::from(age) + extra;
            let fresh = car.lap_time(tyre, 0, self.conditions(lap)) + adjustment;
            let scale = |ms: i64| {
                if lap == self.lap {
                    (ms as f64 * self.fraction).round() as i64
                } else {
                    ms
                }
            };
            ageing += scale(worn);
            let live = if lap == self.lap && used_original {
                car.current_offset
            } else {
                0
            };
            pace += scale(fresh + worn + live) - scale(worn);
            age += 1;
            if let Some(new) = stop.filter(|_| !(in_lane && car.past_pit_line)) {
                tyre = new;
                used_original = false;
                age = 0;
                pits += self.stop_cost(car, lap);
                if lap < through {
                    warm += warmup(new);
                }
                adjustment = mount(new);
            }
        }
        [pits, ageing, pace, warm]
    }
    fn rival_replacement(&self, car: &Car, at: i32) -> Tyre {
        let dry = if car.tyre == Hard { Medium } else { Hard };
        car.replacement(
            self.conditions(at + 1),
            self.replacement(at, dry),
            self.end - at,
        )
    }

    fn fallback_stops(&self, car: &Car, at: i32) -> Vec<(i32, Tyre)> {
        if at >= self.end {
            return Vec::new();
        }
        let next = self.rival_replacement(car, at);
        self.stint_stops(car, &[(at, next)], |_, _, _, _| {}).0
    }

    // Five equally weighted tyre-life scenarios. A stop past the penultimate lap is omitted.
    fn rival_stop(&self, car: &Car, shift: i32) -> i32 {
        if let Some(p) = &car.prediction {
            return p.paths[((shift + 4) / 2).clamp(0, 4) as usize]
                .first()
                .map_or(self.end + 1, |s| s.0);
        }
        if car.pitting && !car.fitted_in_pit {
            return self.lap;
        }
        let wear_ratio = car.tyre.wear() as f64 / car.wear as f64;
        let life = car.remaining.map_or_else(
            || (f64::from(car.tyre.life()) * wear_ratio).round() as i32,
            |left| car.age + left,
        );
        let earliest = self.lap + i32::from(car.fitted_in_pit);
        for lap in earliest..self.end {
            let surface = self.conditions(lap + 1);
            let unsuitable = match surface {
                0 => matches!(car.tyre, Inter | Wet),
                1 => car.tyre != Inter,
                _ => car.tyre != Wet,
            };
            if (unsuitable && lap - self.lap >= shift.max(0))
                || car.age + lap - self.lap + 1 >= life + shift
            {
                return lap;
            }
        }
        if car.must_change {
            (self.end - 1 + shift.min(0)).max(earliest)
        } else {
            self.end + 1
        }
    }
}

// Compare both cars at the instant the later first stop finishes. Include a
// served penalty once. Both cars drive to the same end-of-in-lap boundary.
impl Race {
    fn at_exit(&self, car: &Car, stops: &[(i32, Tyre)], boundary: i32) -> i64 {
        let mut elapsed = car.gap + self.duration(car, boundary, stops);
        if car.serve_penalty
            && ((car.fitted_in_pit && self.lap <= boundary)
                || stops.first().is_some_and(|(lap, _)| *lap <= boundary))
        {
            elapsed += car.penalty;
        }
        elapsed
    }

    fn cut_risk(
        &self,
        me: &Car,
        stops: &[(i32, Tyre)],
        rivals: &[&Car],
        shifts: &[i32],
    ) -> [usize; 3] {
        let mine = stops[0].0;
        let mut counts = [0; 3];
        for &shift in shifts {
            let mut beaten = [false; 2];
            for rival in rivals {
                let theirs = self.rival_stop(rival, shift);
                if theirs == mine || theirs >= self.end {
                    continue;
                }
                let first = mine.min(theirs);
                let last = mine.max(theirs);
                if self.at_exit(me, &[], first) >= self.at_exit(rival, &[], first) {
                    continue;
                }
                let dry = if rival.tyre == Hard { Medium } else { Hard };
                let schedule = |at| {
                    [(
                        at,
                        rival.replacement(
                            self.conditions(at + 1),
                            self.replacement(at, dry),
                            self.end - at,
                        ),
                    )]
                };
                let my_exit = self.at_exit(me, stops, last);
                if self.at_exit(rival, &schedule(theirs), last) < my_exit
                    && my_exit <= self.at_exit(rival, &schedule(mine), last)
                {
                    beaten[usize::from(theirs > mine)] = true;
                }
            }
            counts[0] += usize::from(beaten[0]);
            counts[1] += usize::from(beaten[1]);
            counts[2] += 1;
        }
        counts
    }
}

// Samples are (tyre age at the start of a clean lap on this set, dry lap time in ms).
type Entry = (String, u32, String, u8, u32, Vec<(u8, u32)>);
fn prepare(entry: Entry) -> PyResult<Car> {
    let (code, gap, compound, age, reference, samples) = entry;
    let tyre = Tyre::parse(&compound)?;
    if reference == 0 || samples.iter().any(|(_, ms)| *ms == 0) {
        return Err(PyValueError::new_err("missing reference pace"));
    }
    let mut wear = tyre.wear();
    if let (Some(&(first_age, first)), Some(&(last_age, last))) = (samples.first(), samples.last())
    {
        if last_age > first_age {
            // Shrink the noisy observed slope toward the compound prior for short stints.
            let span = i64::from(last_age - first_age);
            wear = ((i64::from(last) - i64::from(first) + 3 * wear) / (span + 3)).clamp(25, 350);
        }
    }
    let bases: Vec<i64> = samples
        .iter()
        .map(|(age, ms)| i64::from(*ms) - tyre.penalty(0) - i64::from(*age) * wear)
        .collect();
    let base = if bases.is_empty() {
        i64::from(reference)
    } else {
        bases.iter().sum::<i64>() / bases.len() as i64
    };
    let spread = bases
        .iter()
        .map(|ms| (ms - base).abs())
        .max()
        .unwrap_or(600)
        .max(if samples.len() < 2 { 600 } else { 250 });
    Ok(Car {
        code,
        clean_laps: samples,
        gap: i64::from(gap),
        tyre,
        age: i32::from(age),
        base,
        current_offset: 0,
        wear,
        spread,
        remaining: None,
        stock: vec![],
        penalty: 0,
        serve_penalty: false,
        pitting: false,
        fitted_in_pit: false,
        past_pit_line: false,
        player: false,
        accrued_pit_ms: None,
        compound_wear: vec![],
        must_change: false,
        prediction: None,
    })
}

/// Nominal usable laps, pace degradation (ms/lap) and surface pace offset (ms).
#[pyfunction]
pub fn tyre_model(compound: &str, surface: u8) -> PyResult<(i32, i64, i64)> {
    let tyre = Tyre::parse(compound)?;
    if surface > 2 {
        return Err(PyValueError::new_err("invalid surface"));
    }
    Ok((tyre.life(), tyre.wear(), tyre.penalty(surface)))
}

/// Translate an observed lap to the fresh-medium dry reference.
#[pyfunction]
pub fn reference_pace(ms: u32, compound: &str, age: u8, surface: u8) -> PyResult<u32> {
    let tyre = Tyre::parse(compound)?;
    if surface > 2 || ms == 0 {
        return Err(PyValueError::new_err("invalid reference lap"));
    }
    Ok(
        (i64::from(ms) - tyre.penalty(surface) - tyre.wear() * i64::from(age))
            .clamp(1, i64::from(u32::MAX)) as u32,
    )
}

// Per-lap surface outlook, available physical sets (delta ms, remaining laps),
// fitted-set remaining laps by car, and the game's optional player stop window.
type LiveInputs = (
    Vec<(u8, u8)>,
    Vec<(String, i16, u8)>,
    Vec<(String, u8)>,
    Option<(u8, u8)>,
);
type CarInputs = (
    String,
    Vec<(String, i16, u8)>,
    u8,
    bool,
    bool,
    Option<u32>,
    Vec<(String, i32, u8)>,
);
fn parse_stock(sets: &[(String, i16, u8)]) -> PyResult<Vec<(Tyre, i64, i32)>> {
    sets.iter()
        .filter(|s| s.2 > 0)
        .map(|(code, delta, life)| Ok((Tyre::parse(code)?, i64::from(*delta), i32::from(*life))))
        .collect()
}
type ServiceLosses = [(u32, usize); 2];
type DelayInputs = (u32, Vec<crate::exit_order::delay::Excess>);
#[pyfunction(signature=(entries, player, distance, conditions, pit_loss_ms, scheduled, telemetry=None, observations=None, proposal=None, quick_losses=None, serviced=false, advisor_choices=None, late_context=None, strategy_inputs=None, accepted_stops=None, audit_horizons=None, lap_fraction=None, mandatory_changes=None, ongoing_pits=None, private_tyres=None, directions=false, passing_cost_ms=None, rival_inputs=None, rival_measurements=None,explore=false,pass_outcomes=None,*,entry_only=false,delay_inputs=None,neutral_starts=None,rain_front=None))]
#[allow(clippy::too_many_arguments)]
pub fn race_forecast<'py>(
    py: Python<'py>,
    entries: Vec<Entry>,
    player: usize,
    distance: (u8, u8),
    conditions: (u8, bool, bool),
    pit_loss_ms: u32,
    scheduled: Vec<(u8, String)>,
    telemetry: Option<LiveInputs>,
    observations: Option<(Vec<CarInputs>, Option<u32>)>,
    proposal: Option<(u8, String)>,
    quick_losses: Option<[Option<ServiceLosses>; 2]>,
    serviced: bool,
    advisor_choices: Option<Vec<Option<(u8, String)>>>,
    late_context: Option<(f64, String)>,
    strategy_inputs: Option<tactics::Inputs>,
    accepted_stops: Option<Vec<(u8, String)>>,
    audit_horizons: Option<Vec<u8>>,
    lap_fraction: Option<f64>,
    mandatory_changes: Option<Vec<String>>,
    ongoing_pits: Option<Vec<(String, bool, bool)>>,
    private_tyres: Option<Vec<String>>,
    directions: bool,
    passing_cost_ms: Option<u32>,
    rival_inputs: Option<Vec<rivals::Evidence>>,
    rival_measurements: Option<Vec<rivals::Measurements>>,
    explore: bool,
    pass_outcomes: Option<(u32, u32)>,
    entry_only: bool,
    delay_inputs: Option<DelayInputs>,
    neutral_starts: Option<Vec<(String, u8, u8)>>,
    rain_front: Option<attack::expectation::Front>,
) -> PyResult<Bound<'py, PyDict>> {
    if explore && entries.len() > 24 {
        return Err(PyValueError::new_err("too many cars in race forecast"));
    }
    if let Some((wait, samples)) = &delay_inputs {
        crate::exit_order::delay::validate(samples)?;
        if *wait > 65_535 || (1..4).contains(&samples.len()) {
            return Err(PyValueError::new_err("Invalid delay cohort or queue"));
        }
    }
    let live = telemetry.is_some();
    let (outlook, stock, lives, _game_window) = telemetry.unwrap_or_default();
    let (observed, neutral_loss) = observations.unwrap_or_default();
    let mut cars: Vec<_> = entries
        .into_iter()
        .enumerate()
        .map(|(slot, entry)| {
            let reference = entry.4;
            let mut car = prepare(entry)?;
            let live_player = live && directions && slot == player;
            // One change between two laps is not sustained degradation.
            // Actual current pace, wear and usable life remain untouched.
            if live_player && car.clean_laps.len() < 3 {
                car.wear = car.tyre.wear();
            }
            if live {
                car.must_change = mandatory_changes
                    .as_ref()
                    .is_some_and(|codes| codes.contains(&car.code));
                car.remaining = lives
                    .iter()
                    .find(|(code, _)| *code == car.code)
                    .map(|(_, life)| i32::from(*life));
                if let Some((_, sets, seconds, serve, pitting, accrued, slopes)) =
                    observed.iter().find(|c| c.0 == car.code)
                {
                    for (code, slope, n) in slopes {
                        if live_player && *n < 2 {
                            continue;
                        }
                        let tyre = Tyre::parse(code)?;
                        let count = i64::from(*n);
                        let rate = ((i64::from(*slope) * count + 3 * tyre.wear()) / (count + 3))
                            .clamp(25, 350);
                        car.compound_wear.push((tyre, rate));
                        if tyre == car.tyre && *n > 0 {
                            car.wear = rate;
                        }
                    }
                    car.accrued_pit_ms = *accrued;
                    car.stock = parse_stock(sets)?;
                    car.penalty = i64::from(*seconds) * 1000;
                    car.serve_penalty = *serve;
                    car.pitting = *pitting;
                    if let Some((_, changed, past_line)) = ongoing_pits
                        .as_deref()
                        .unwrap_or_default()
                        .iter()
                        .find(|s| s.0 == car.code)
                    {
                        car.fitted_in_pit = *pitting && *changed;
                        car.past_pit_line = *pitting && *past_line;
                    }
                }
                if live_player && car.tyre.suits(conditions.0) && !car.pitting {
                    car.wear = car.fitted_pace_slope().unwrap_or(car.wear);
                }
                car.base = i64::from(reference)
                    - car.tyre.penalty(conditions.0)
                    - car.wear * i64::from(car.age);
                if conditions == (0, false, false) && car.tyre.suits(0) {
                    car.settle_pace(i64::from(reference));
                }
            }
            Ok(car)
        })
        .collect::<PyResult<_>>()?;
    let me = cars
        .get_mut(player)
        .ok_or_else(|| PyValueError::new_err("missing player"))?;
    let (lap, end) = (i32::from(distance.0.max(1)), i32::from(distance.1));
    let fraction = lap_fraction
        .or_else(|| {
            late_context
                .as_ref()
                .map(|x| x.0)
                .filter(|f| (0.0..=1.0).contains(f))
        })
        .unwrap_or(1.);
    if lap >= end || conditions.0 > 2 || pit_loss_ms == 0 || !(0.0..=1.0).contains(&fraction) {
        return Err(PyValueError::new_err("invalid race context"));
    }
    me.stock = parse_stock(&stock)?;
    me.player = true;
    // Game set deltas describe the current conditions. Across tyre families
    // a stale dry delta could cancel the entire rain penalty. Use a
    // surface-relative model, shrunk toward clean measured sector gaps.
    if let Some(ctx) = strategy_inputs.as_ref() {
        for car in &mut cars {
            if car.tyre.suits(conditions.0) {
                continue;
            }
            let (_, _, gain) = ctx.crossover(car.tyre, conditions.0);
            let fitted = car.tyre.penalty(conditions.0) + car.wear * i64::from(car.age);
            for (new, delta, _) in &mut car.stock {
                if new.suits(conditions.0) {
                    let prior = new.penalty(conditions.0) - fitted;
                    // This is S1, not a full lap. Don't extrapolate a single
                    // split to all sectors or price an unlimited time gain.
                    let estimate = if *delta != 0 {
                        (*delta).clamp(-12_000, 12_000)
                    } else {
                        prior
                    };
                    *delta = gain.map_or(estimate, |ms| (estimate - ms.clamp(-8000, 8000)) / 2);
                }
            }
        }
    }
    let me = &cars[player];
    let race = Race {
        lap,
        end,
        surface: conditions.0,
        rain_starting: conditions.1,
        neutral: conditions.2,
        neutral_loss,
        field_pit_ms: pit_loss_ms,
        // Start with one pass in four encounters, then learn from the
        // field on the current circuit and in the current session.
        hold_rate: pass_outcomes.map_or(0.75, |(passed, held)| {
            (3.0 + f64::from(held)) / (4.0 + f64::from(held) + f64::from(passed))
        }),
        pass_ms: passing_cost_ms.map_or(late_stint::PASS_MS, |v| {
            i64::from(v).clamp(1, i64::from(pit_loss_ms))
        }),
        pit_ms: quick_losses
            .and_then(|p| p[1])
            .map_or(pit_loss_ms, |p| p[0].0),
        current_loss: quick_losses.and_then(|p| p[0]).map(|p| p[0].0),
        outlook,
        stock: me.stock.clone(),
        warmup: strategy_inputs.as_ref().map_or_else(Vec::new, |ctx| {
            ctx.warmup
                .iter()
                .filter_map(|(t, ms)| Tyre::parse(t).ok().map(|tyre| (tyre, (*ms).clamp(0, 3000))))
                .collect()
        }),
        fraction,
    };
    // The evidence is fixed at this snapshot. A different weather path
    // can legitimately change each rival's feasible plans and their mass.
    let predict_rival = |race: &Race, field: &[Car], car: &Car| {
        if car.player
            || private_tyres
                .as_ref()
                .is_some_and(|v| v.contains(&car.code))
        {
            return None;
        }
        let evidence = rival_inputs
            .as_deref()?
            .iter()
            .find(|e| e.code == car.code)?;
        let measured = rival_measurements
            .as_deref()
            .unwrap_or_default()
            .iter()
            .find(|r| r.code == car.code);
        let service = neutral_starts
            .as_deref()
            .unwrap_or_default()
            .iter()
            .find(|s| s.0 == car.code)
            .map(|s| (i32::from(s.1), i32::from(s.2)));
        rivals::predict(race, field, car, evidence, measured, service)
    };
    if rival_inputs.is_some() {
        for i in 0..cars.len() {
            cars[i].prediction = predict_rival(&race, &cars, &cars[i]);
        }
    }
    // Observer-only pass for verified changes during a suspension. The caller
    // supplies just those rivals. Never evaluate or return a player plan here.
    if entry_only {
        let rows = PyDict::new(py);
        for car in &cars {
            if let Some(p) = &car.prediction {
                let row = PyDict::new(py);
                p.wire(&row)?;
                rows.set_item(&car.code, row)?;
            }
        }
        let result = PyDict::new(py);
        result.set_item("rivals", rows)?;
        return Ok(result);
    }
    let me = &cars[player];
    let later: Vec<_> = scheduled
        .iter()
        .filter(|(at, _)| i32::from(*at) >= lap)
        .skip(1)
        .map(|(at, t)| Ok((i32::from(*at), Tyre::parse(t)?)))
        .collect::<PyResult<_>>()?;
    let with_later = |at, tyre| {
        std::iter::once((at, tyre))
            .chain(later.iter().copied().filter(|(l, _)| *l > at))
            .collect::<Vec<_>>()
    };
    let shifts = [-4, -2, 0, 2, 4];
    let mut rival_finishes = Vec::new();
    let mut rival_stops = vec![Vec::new(); cars.len()];
    let mut rival_cycles = Vec::new();
    let rivals = PyDict::new(py);
    for (i, car) in cars.iter().enumerate().filter(|(i, _)| *i != player) {
        let windows = shifts.map(|shift| race.rival_stop(car, shift));
        let finishes = std::array::from_fn(|i| {
            let at = windows[i];
            if let Some(p) = &car.prediction {
                return car.gap + car.penalty + race.duration(car, end, &p.paths[i]);
            }
            let stops = race.fallback_stops(car, at);
            car.gap + car.penalty + race.duration(car, end, &stops)
        });
        if let Some(p) = &car.prediction {
            rival_stops[i] = p.paths[2].clone();
        } else {
            rival_stops[i] = race.fallback_stops(car, windows[2]);
        }
        rival_finishes.push((i, finishes));
        let cycle_loss: i64 = rival_stops[i]
            .iter()
            .map(|(at, _)| race.stop_cost(car, *at))
            .sum();
        rival_cycles.push(
            car.gap
                + cycle_loss
                + if car.fitted_in_pit {
                    race.stop_cost(car, lap)
                } else {
                    0
                }
                + if (!rival_stops[i].is_empty() || car.fitted_in_pit) && car.serve_penalty {
                    car.penalty
                } else {
                    0
                },
        );
        let row = PyDict::new(py);
        row.set_item(
            "probability",
            [1, 3, 5].map(|n| {
                20 * windows
                    .iter()
                    .filter(|at| **at < end && **at < lap + n)
                    .count()
            }),
        )?;
        let possible: Vec<_> = windows.into_iter().filter(|at| *at < end).collect();
        row.set_item("window", possible.first().zip(possible.last()))?;
        row.set_item(
            "projectedStops",
            rival_stops[i]
                .iter()
                .map(|(at, t)| (*at, t.code()))
                .collect::<Vec<_>>(),
        )?;
        let new = race.rival_replacement(car, lap);
        let my_new = me.replacement(
            race.surface,
            race.replacement(lap, if me.tyre == Hard { Medium } else { Hard }),
            end - lap + 1,
        );
        row.set_item(
            "undercutMs",
            car.lap_time(car.tyre, car.age, race.surface) - me.new_lap(my_new, race.surface),
        )?;
        row.set_item(
            "overcutMs",
            car.new_lap(new, race.surface) - me.lap_time(me.tyre, me.age, race.surface),
        )?;
        if let Some(p) = &car.prediction {
            p.wire(&row)?;
        }
        rivals.set_item(&car.code, row)?;
    }
    let mut rejoins = Vec::new();
    let mut service_rejoins = Vec::new();
    let mut tyre_exits = Vec::new();
    let mut challengers: Vec<_> = cars
        .iter()
        .enumerate()
        .filter(|(i, car)| (car.gap, *i) > (me.gap, player))
        .collect();
    challengers.sort_by_key(|(i, car)| (car.gap, *i));
    let challengers: Vec<_> = challengers
        .into_iter()
        .take(2)
        .map(|(_, car)| car)
        .collect();
    let rival_at_exit = |i: usize, at| {
        let rival = &cars[i];
        if at == lap && !rival.pitting {
            race.at_exit(rival, &[], at)
        } else {
            race.at_exit(rival, &rival_stops[i], at)
        }
    };
    let mut timelines = vec![Vec::new(); cars.len()];
    let mut nearest = Vec::new();
    for at in lap..end {
        let mut times: Vec<_> = cars
            .iter()
            .enumerate()
            .map(|(i, car)| {
                let time = if i == player {
                    car.gap
                        + race.duration(car, at, &[])
                        + race.loss(at)
                        + if me.serve_penalty { me.penalty } else { 0 }
                } else {
                    rival_at_exit(i, at)
                };
                (time, i)
            })
            .collect();
        for &(elapsed, i) in &times {
            let path_time = if i != player
                && at == lap
                && !cars[i].pitting
                && rival_stops[i].first().is_some_and(|s| s.0 == at)
            {
                race.at_exit(&cars[i], &rival_stops[i], at)
            } else {
                elapsed
            };
            timelines[i].push(path_time);
        }
        times.sort_unstable();
        let position = times.iter().position(|(_, i)| *i == player).unwrap();
        if let Some(pair) = &quick_losses {
            let losses = pair[usize::from(at != lap)];
            service_rejoins.push(losses.map(|services| {
                services.map(|(ms, count)| {
                    // Keep the same rivals, penalty and tie break as the baseline exit.
                    let exit = times[position].0 - race.loss(at) + i64::from(ms);
                    let rank = 1 + times
                        .iter()
                        .filter(|&&(time, i)| i != player && (time, i) < (exit, player))
                        .count();
                    (rank, ms, count)
                })
            }));
        }
        let base_loss = race.loss(at) + if me.serve_penalty { me.penalty } else { 0 };
        let entry = times[position].0 - base_loss;
        let entry_rank = 1 + times
            .iter()
            .filter(|&&(t, i)| i != player && (t, i) < (entry, player))
            .count();
        let exit_row = |times: &[(i64, usize)], position: usize, loss: i64| -> PyResult<_> {
            let ahead = position.checked_sub(1).map(|i| times[i]);
            let behind = times.get(position + 1);
            let row = PyDict::new(py);
            row.set_item("position", position + 1)?;
            row.set_item("before", ahead.map(|(_, i)| &cars[i].code))?;
            row.set_item("after", behind.map(|(_, i)| &cars[*i].code))?;
            row.set_item("aheadGapMs", ahead.map(|(t, _)| times[position].0 - t))?;
            row.set_item("behindGapMs", behind.map(|(t, _)| t - times[position].0))?;
            row.set_item(
                "trafficAhead",
                times[..position]
                    .iter()
                    .rev()
                    .take_while(|(t, _)| times[position].0 - t <= REJOIN_TRAFFIC_MS)
                    .map(|(t, i)| (&cars[*i].code, times[position].0 - t))
                    .collect::<Vec<_>>(),
            )?;
            row.set_item("lossMs", loss)?;
            Ok(row)
        };
        let row = exit_row(&times, position, base_loss)?;
        rejoins.push(row);
        let tyre_loss = quick_losses
            .and_then(|pair| pair[usize::from(at != lap)])
            .map_or(base_loss, |services| {
                base_loss - race.loss(at) + i64::from(services[0].0)
            });
        times[position].0 = entry + tyre_loss;
        times.sort_unstable();
        let tyre_rank = times.iter().position(|(_, i)| *i == player).unwrap();
        let ahead = tyre_rank.checked_sub(1).map(|i| times[i]);
        nearest.push(ahead.map_or(i64::MAX, |(time, _)| times[tyre_rank].0 - time));
        let tyre_exit = exit_row(&times, tyre_rank, tyre_loss)?;
        tyre_exit.set_item("entryPosition", entry_rank)?;
        if at == lap {
            // Also price a simultaneous crossover. The current tyre is public;
            // the rival's upcoming pit decision remains a scenario.
            let mine = times[tyre_rank];
            let crossed = times[..tyre_rank]
                .iter()
                .filter(|&&(time, i)| {
                    let c = &cars[i];
                    !c.pitting
                        && !c.tyre.suits(race.surface)
                        && !c.tyre.suits(race.conditions(lap + 1))
                        && !private_tyres
                            .as_ref()
                            .is_some_and(|codes| codes.contains(&c.code))
                        && (
                            time + race.stop_cost(c, lap)
                                + if c.serve_penalty { c.penalty } else { 0 },
                            i,
                        ) > mine
                })
                .count();
            if crossed > 0 {
                tyre_exit.set_item("crossoverPosition", tyre_rank + 1 - crossed)?;
            }
        }
        if at - lap <= 3 {
            let center = times[tyre_rank].0;
            if at > lap {
                let pace: Vec<_> = times
                    .iter()
                    .skip(tyre_rank.saturating_sub(1))
                    .take(if tyre_rank == 0 { 2 } else { 3 })
                    .map(|&(_, i)| i)
                    .filter(|&i| !cars[i].pitting && !rival_stops[i].iter().any(|(n, _)| *n == lap))
                    .map(|i| {
                        (
                            &cars[i].code,
                            cars[i].lap_time(cars[i].tyre, cars[i].age, race.conditions(lap)),
                        )
                    })
                    .collect();
                tyre_exit.set_item("lapPaceMs", pace)?;
            }
            tyre_exit.set_item("penaltyMs", if me.serve_penalty { me.penalty } else { 0 })?;
            tyre_exit.set_item(
                "rivalMargins",
                times
                    .iter()
                    .filter(|(_, i)| *i != player)
                    .map(|(time, i)| (&cars[*i].code, time - center))
                    .collect::<Vec<_>>(),
            )?;
        }
        tyre_exits.push(tyre_exit);
    }
    // Reserve room on either side of the balanced stop when possible.
    // On a wet surface compare an immediate stop with two delayed alternatives.
    let hard = if me.tyre == Hard { Medium } else { Hard };
    let first = if end - lap >= 3 { lap + 1 } else { lap };
    let last = if end - lap >= 3 { end - 2 } else { end - 1 };
    let optimum = (first..=last)
        .min_by_key(|at| race.duration(me, end, &with_later(*at, race.replacement(*at, hard))))
        .unwrap();
    let mut balanced = if race.surface > 0 { lap + 1 } else { optimum };
    let set_score = |at: i32, tyre: Tyre| {
        let (stops, missing) = race.stint_stops(me, &with_later(at, tyre), |_, _, _, _| {});
        let excess = missing + race.fitted_shortfall(me, at);
        let illegal = me.must_change && stops.iter().all(|s| s.1 == me.tyre);
        (illegal, excess, race.duration(me, end, &stops))
    };
    let select = |at: i32, default: Tyre| {
        [Soft, Medium, Hard, Inter, Wet]
            .into_iter()
            .filter(|t| race.stock.iter().any(|s| s.0 == *t))
            .min_by_key(|tyre| {
                let surface = race.conditions(at + 1);
                let unsuitable = match surface {
                    0 => matches!(tyre, Inter | Wet),
                    1 => *tyre != Inter,
                    _ => *tyre != Wet,
                };
                (unsuitable, set_score(at, *tyre))
            })
            .unwrap_or(race.replacement(at, default))
    };
    if live {
        let limit = me
            .remaining
            .map_or(end - 1, |life| (lap + life.max(1) - 1).min(end - 1));
        let weather_stop = (lap..=limit).find(|n| {
            let surface = race.conditions(*n + 1);
            match surface {
                0 => matches!(me.tyre, Inter | Wet),
                1 => me.tyre != Inter,
                _ => me.tyre != Wet,
            }
        });
        let last_viable = weather_stop.unwrap_or(limit);
        balanced = (lap..=last_viable)
            .min_by_key(|at| set_score(*at, select(*at, hard)))
            .unwrap_or(lap);
    }
    let mut candidates = [
        (balanced, hard),
        ((balanced - 2).max(lap), hard),
        (balanced + 2, if me.tyre == Soft { Medium } else { Soft }),
    ];
    if live {
        let best = |range: std::ops::Range<i32>, fallback| {
            range
                .min_by_key(|at| set_score(*at, select(*at, hard)))
                .unwrap_or(fallback)
        };
        candidates[1].0 = best(lap..balanced, balanced);
        candidates[2].0 = best(balanced + 1..end, balanced);
    }
    let mut plans = Vec::new();
    let mut choices: Vec<_> = ["A", "B", "C"]
        .into_iter()
        .zip(candidates)
        .map(|(id, (at, dry))| {
            let at = at.min(end - 1);
            (id, at, select(at, dry))
        })
        .collect();
    let stay_out = serviced
        && me.remaining.is_some_and(|life| life > end - lap)
        && (lap..=end).all(|n| match race.conditions(n) {
            0 => matches!(me.tyre, Soft | Medium | Hard),
            1 => me.tyre == Inter,
            _ => me.tyre == Wet,
        });
    if stay_out && race.duration(me, end, &[]) <= set_score(choices[0].1, choices[0].2).2 {
        choices[0] = ("A", end, me.tyre);
    }
    // Optimising each first-stop lap for time can fill all three slots with
    // multi-stops. Keep a feasible one-stop in the live comparison as well.
    if live && !serviced && later.is_empty() && !me.stock.is_empty() {
        let covers_finish = |at: i32, tyre: Tyre| {
            (tyre != me.tyre || matches!(tyre, Inter | Wet))
                && race.fitted_shortfall(me, at) == 0
                && me
                    .stock
                    .iter()
                    .find(|set| set.0 == tyre)
                    .is_some_and(|set| set.2 >= end - at)
                && (lap..=at).all(|n| me.tyre.suits(race.conditions(n)))
                && (at + 1..=end).all(|n| tyre.suits(race.conditions(n)))
        };
        if !choices.iter().any(|&(_, at, tyre)| covers_finish(at, tyre)) {
            let one_stop = (lap..end)
                .flat_map(|at| [Soft, Medium, Hard, Inter, Wet].map(|tyre| (at, tyre)))
                .filter(|&(at, tyre)| covers_finish(at, tyre))
                .min_by_key(|&(at, tyre)| race.duration(me, end, &[(at, tyre)]));
            if let Some((at, tyre)) = one_stop {
                choices[2] = ("C", at, tyre);
            }
        }
    }
    let late = if live && serviced && later.is_empty() {
        late_stint::compare(
            &race,
            &cars,
            player,
            &rival_stops,
            late_context,
            quick_losses
                .and_then(|pair| pair[0])
                .map_or(race.loss(lap), |services| i64::from(services[0].0)),
        )
    } else {
        None
    };
    let tactic = strategy_inputs
        .as_ref()
        .filter(|_| live && ((later.is_empty() && late.is_none()) || !me.tyre.suits(race.surface)))
        .and_then(|input| {
            tactics::evaluate(
                &race,
                &cars,
                player,
                &rival_stops,
                input,
                serviced,
                (choices[0].1, choices[0].2),
                &rival_finishes,
            )
        });
    if let Some(call) = &tactic {
        if call.strong || call.kind == "weather_bridge" {
            let original = (choices[0].1, choices[0].2);
            if original != call.pick && !choices.iter().any(|&(_, n, t)| (n, t) == call.pick) {
                choices[1] = ("B", call.pick.0, call.pick.1);
            }
        }
    }
    if let Some(call) = &late {
        choices[0] = ("A", end, me.tyre);
        choices[1] = ("B", lap, call.tyre);
    }
    if accepted_stops.is_some() && advisor_choices.is_none() && live && !me.stock.is_empty() {
        for (id, at) in [("Box", lap), ("Extend", lap + 1)] {
            if at < end {
                let tyre = select(at, hard);
                if !choices.iter().any(|&(_, n, t)| n == at && t == tyre) {
                    choices.push((id, at, tyre));
                }
            }
        }
        if stay_out && !choices.iter().any(|s| s.1 == end) {
            choices.push(("Stay", end, me.tyre));
        }
    }
    if let Some(overrides) = advisor_choices {
        if overrides.len() != 3 {
            return Err(PyValueError::new_err("Expected three Codex plans"));
        }
        for (choice, pick) in choices.iter_mut().zip(overrides) {
            match pick {
                None if stay_out || late.is_some() => {
                    choice.1 = end;
                    choice.2 = me.tyre;
                }
                Some((n, code)) => {
                    let tyre = Tyre::parse(&code)?;
                    if !(lap..end).contains(&i32::from(n))
                        || (!me.stock.is_empty() && !me.stock.iter().any(|s| s.0 == tyre))
                    {
                        return Err(PyValueError::new_err("Unavailable Codex stop"));
                    }
                    choice.1 = i32::from(n);
                    choice.2 = tyre;
                }
                None => return Err(PyValueError::new_err("Stay out is unavailable")),
            }
        }
    }
    let mut alternate_schedule = None;
    let mut direction_open = [true; 3];
    let mut target_window = None;
    if live && directions {
        let ctx = strategy_inputs.as_ref();
        let target = ctx
            .and_then(|input| input.ahead.as_ref().or(input.behind.as_ref()))
            .and_then(|name| cars.iter().find(|c| &c.code == name))
            .filter(|c| {
                !private_tyres
                    .as_ref()
                    .is_some_and(|names| names.contains(&c.code))
            });
        if let Some(c) = target {
            let already_in = ctx.is_some_and(|input| input.recent.contains(&c.code));
            let at = if already_in {
                lap
            } else {
                race.rival_stop(c, 0)
            };
            if at < end {
                target_window = Some((c.code.as_str(), at));
            }
        }
        let pivot = target_window.map_or(balanced, |(_, n)| n);
        let pick = |range: std::ops::Range<i32>| {
            range
                .map(|at| (at, select(at, hard)))
                .min_by_key(|&(at, tyre)| set_score(at, tyre))
        };
        let extend = pick((pivot + 1).max(lap)..end);
        let early = pick(lap..pivot.min(end));
        direction_open[0] = extend.is_some() || stay_out;
        direction_open[1] = early.is_some();
        let (a, ta) = extend.unwrap_or((balanced, select(balanced, hard)));
        let (b, tb) = early.unwrap_or((balanced, select(balanced, hard)));
        choices[0] = if stay_out
            && (extend.is_none() || race.duration(me, end, &[]) <= set_score(a, ta).2)
        {
            ("A", end, me.tyre)
        } else {
            ("A", a, ta)
        };
        choices[1] = ("B", b, tb);
        // C uses a different stint structure. Price both sets, then let tyre life
        // and forecast weather extend the schedule using the same stock accounting.
        let first_stop = b.min(balanced);
        let alt = (first_stop + 1..end)
            .flat_map(|n| [Soft, Medium, Hard, Inter, Wet].map(|t| (n, t)))
            .filter(|&(n, t)| t.suits(race.conditions(n + 1)))
            .filter_map(|second| {
                let tyre = select(first_stop, hard);
                let seed = vec![(first_stop, tyre), second];
                let mut valid = true;
                let (stops, missing) = race.stint_stops(me, &seed, |_, _, _, _| valid = false);
                (valid && missing == 0 && (!me.must_change || stops.iter().any(|s| s.1 != me.tyre)))
                    .then(|| (race.duration(me, end, &stops), seed))
            })
            .min_by_key(|(ms, _)| *ms);
        if let Some((_, seed)) = alt {
            choices[2] = ("C", seed[0].0, seed[0].1);
            alternate_schedule = Some(seed);
        } else {
            direction_open[2] = false;
        }
        if let Some(call) = tactic
            .as_ref()
            .filter(|c| c.strong || c.kind == "weather_bridge")
        {
            let slot = match call.kind {
                "undercut" | "cover" => 1,
                "overcut" | "extend" => 0,
                _ => 2,
            };
            choices[slot] = (["A", "B", "C"][slot], call.pick.0, call.pick.1);
            direction_open[slot] = true;
            if slot == 2 {
                alternate_schedule = None;
            }
        }
        if let Some(call) = &late {
            choices[2] = if call.box_now {
                ("C", lap, call.tyre)
            } else {
                ("C", end, me.tyre)
            };
            direction_open[2] = true;
            alternate_schedule = None;
        }
    }
    if let Some((at, code)) = proposal {
        let tyre = Tyre::parse(&code)?;
        let at = i32::from(at);
        if !(lap..end).contains(&at)
            || (!me.stock.is_empty() && !me.stock.iter().any(|s| s.0 == tyre))
        {
            return Err(PyValueError::new_err("Unavailable Codex stop"));
        }
        choices.push(("Codex", at, tyre));
    }
    let result = PyDict::new(py);
    result.set_item("passingCostMs", race.pass_ms)?;
    result.set_item("followingRetention", race.hold_rate)?;
    if directions {
        result.set_item("directionTarget", target_window)?;
    }
    for (i, car) in cars.iter().enumerate() {
        timelines[i].push(race.at_exit(car, &rival_stops[i], end));
    }
    let field = attack::Field {
        timelines: &timelines,
        race: &race,
        cars: &cars,
        player,
        schedules: &rival_stops,
        finishes: &rival_finishes,
        moves: attack::CounterMoves::default(),
    };
    let comparing = accepted_stops.is_some();
    // The distribution is needed on decision ticks only. Viewer traffic
    // and ordinary live updates must not repeat the candidate search.
    let mut expectations = if explore && directions && live {
        Some(attack::expectation::Model::new(
            &field,
            delay_inputs.as_ref(),
            rain_front,
            |variant, car| predict_rival(variant, &cars, car),
        )?)
    } else {
        None
    };
    if let Some((queue, samples)) = &delay_inputs {
        result.set_item("delayContext", (*queue, samples.len()))?;
    }
    // Price optional services without set deltas or unsupported steep wear.
    // All actual inventory checks use the original car.
    let reference = me.service_reference();
    let reference_time = |path: &[(i32, Tyre)]| race.duration(&reference, end, path) + me.penalty;
    if directions && live && !me.tyre.suits(race.surface) && !me.stock.is_empty() {
        // Price now, one-lap delay and the unbroken run against the
        // same field, including a possible second change in the outlook.
        let evidence = PyDict::new(py);
        let (current, target, delta) = strategy_inputs
            .as_ref()
            .map_or((0, 0, None), |ctx| ctx.crossover(me.tyre, race.surface));
        evidence.set_item("currentSamples", current)?;
        evidence.set_item("targetSamples", target)?;
        evidence.set_item("sectorGainMs", delta)?;
        evidence.set_item("surface", race.surface)?;
        evidence.set_item(
            "returnsSoon",
            (lap + 1..=(lap + 2).min(end)).any(|n| me.tyre.suits(race.conditions(n))),
        )?;
        evidence.set_item(
            "slickEmergency",
            me.tyre.suits(0) && race.surface == 2 && !race.neutral,
        )?;
        result.set_item("weatherEvidence", evidence)?;
        for at in lap..=(lap + 1).min(end - 1) {
            for tyre in [Soft, Medium, Hard, Inter, Wet] {
                if tyre.suits(race.conditions(at + 1)) && me.stock.iter().any(|s| s.0 == tyre) {
                    choices.push(("Weather", at, tyre));
                }
            }
        }
        choices.push(("Weather", end, me.tyre));
    }
    // Price both sides of the neutralised pit window on the same field snapshot.
    // Keep these alternatives outside the driver's three displayed plans.
    if directions && live && comparing && race.neutral {
        for at in lap..=(lap + 1).min(end - 1) {
            for tyre in [Soft, Medium, Hard, Inter, Wet] {
                if tyre.suits(race.conditions(at + 1)) && me.stock.iter().any(|s| s.0 == tyre) {
                    choices.push(("Neutral", at, tyre));
                }
            }
        }
    }
    // Price the fewest-stop baseline independently of the rival's pit window.
    // Prefer three laps' notice whenever a legal stint can reach that far.
    if directions && live && !me.stock.is_empty() {
        let mut best = None;
        for at in lap..=end {
            if race.fitted_shortfall(me, at) > 0
                || (lap + 1..=at).any(|n| !me.tyre.suits(race.conditions(n)))
            {
                continue;
            }
            for tyre in [Soft, Medium, Hard, Inter, Wet] {
                let mut valid = true;
                let stops = if at == end {
                    Vec::new()
                } else {
                    if !tyre.suits(race.conditions(at + 1)) {
                        continue;
                    }
                    race.stint_stops(me, &[(at, tyre)], |_, _, _, _| valid = false)
                        .0
                };
                if !valid || (me.must_change && stops.iter().all(|s| s.1 == me.tyre)) {
                    continue;
                }
                let score = (
                    at != end && at - lap < 3,
                    stops.len(),
                    race.duration(me, end, &stops) + field.traffic(&stops, end),
                );
                if best.as_ref().is_none_or(|(current, _, _)| score < *current) {
                    best = Some((score, at, if at == end { me.tyre } else { tyre }));
                }
                if at == end {
                    break;
                }
            }
        }
        if let Some((_, at, tyre)) = best {
            choices.push(("Base", at, tyre));
        }
    }
    let mut incumbent = Vec::new();
    if let Some(stops) = accepted_stops {
        let exact = stops
            .iter()
            .map(|(n, t)| Ok((i32::from(*n), Tyre::parse(t)?)))
            .collect::<PyResult<Vec<_>>>()?;
        if exact.iter().all(|s| (lap..end).contains(&s.0))
            && exact.windows(2).all(|w| w[0].0 < w[1].0)
        {
            incumbent.clone_from(&exact);
            let mut available = me.stock.clone();
            let mut issues = Vec::new();
            let mut surface_conflicts = Vec::new();
            let mut shortfall = 0;
            for (i, &(at, tyre)) in exact.iter().enumerate() {
                let until = exact.get(i + 1).map_or(end, |s| s.0);
                if let Some(idx) = available.iter().position(|s| s.0 == tyre) {
                    let (_, _, life) = available.remove(idx);
                    if until - at > life {
                        shortfall += until - at - life;
                        issues.push((at + life + 1, until, tyre.code(), "life"));
                    }
                } else {
                    issues.push((at + 1, until, tyre.code(), "stock"));
                }
                if let Some(n) = (at + 1..=until).find(|n| !tyre.suits(race.conditions(*n))) {
                    surface_conflicts.push((n, until, tyre.code()));
                }
            }
            let rule_met = !me.must_change || exact.iter().any(|s| s.1 != me.tyre);
            let next = exact.first().map_or(end, |s| s.0);
            result.set_item(
                "canStretchFittedSet",
                issues.is_empty()
                    && rule_met
                    && surface_conflicts.is_empty()
                    && (lap..=next).all(|n| me.tyre.suits(race.conditions(n))),
            )?;
            result.set_item("acceptedRuleMet", rule_met)?;
            result.set_item("acceptedAvailable", issues.is_empty() && rule_met)?;
            result.set_item("acceptedLifeShortfall", shortfall)?;
            result.set_item("acceptedSetIssues", &issues)?;
            result.set_item("acceptedSurfaceRisk", surface_conflicts)?;
            // An unavailable path has no executable finish time. Weather
            // uncertainty alone does not make a physical set unavailable.
            if issues.is_empty() && rule_met {
                let normal = field.encounters(&exact, end);
                if let Some(model) = expectations.as_mut() {
                    model.publish(&field, &result, &exact, true)?;
                }
                result.set_item(
                    "acceptedMs",
                    race.duration(me, end, &exact) + me.penalty + normal.loss,
                )?;
                if let Some(trials) = delay_inputs
                    .as_ref()
                    .and_then(|d| field.delayed_stops(&exact, &normal, d))
                {
                    result.set_item("acceptedDelays", trials)?;
                }
                result.set_item("rankBoundaries", field.boundaries())?;
                if explore {
                    let ms = race.duration(me, end, &exact) + me.penalty + normal.loss;
                    result.set_item("acceptedReactions", field.stress(&exact, ms, normal.loss))?;
                    result.set_item("acceptedReferenceMs", reference_time(&exact))?;
                }
            }
        } else {
            result.set_item("acceptedAvailable", false)?;
            result.set_item("canStretchFittedSet", false)?;
        }
    }
    let audit = PyDict::new(py);
    let mut neutral_options = Vec::new();
    let mut weather_options = Vec::new();
    let mut alternatives = Vec::new();
    let seeds =
        if explore && live && directions && !me.stock.is_empty() && me.tyre.suits(race.surface) {
            field.search(&incumbent)
        } else {
            vec![]
        };
    if let Some(model) = expectations.as_mut() {
        model.prepare(&field, &seeds)?;
    }
    let mut paths = seeds.iter();
    for path in &seeds {
        let &(n, t) = path.first().unwrap_or(&(end, me.tyre));
        choices.push(("Candidate", n, t));
    }
    for (id, at, tyre) in choices {
        let candidate = if id == "Candidate" {
            paths.next().cloned()
        } else {
            None
        };
        let mut issues = Vec::new();
        let staying = at == end;
        let current_excess = race.fitted_shortfall(me, at);
        if current_excess > 0 {
            issues.push((at + 1 - current_excess, at, me.tyre.code(), "life"));
        }
        let (stops, missing) = if let Some(stops) = candidate {
            (stops, 0)
        } else if staying {
            (Vec::new(), 0)
        } else {
            let seed = if matches!(id, "Base" | "Weather") {
                Some(vec![(at, tyre)])
            } else if id == "C" {
                alternate_schedule.clone()
            } else {
                None
            }
            .unwrap_or_else(|| with_later(at, tyre));
            race.stint_stops(me, &seed, |start, end, tyre, reason| {
                issues.push((start, end, tyre.code(), reason));
            })
        };
        let costs = race.duration_costs(me, end, &stops);
        let encounters = field.encounters(&stops, end);
        let traffic_cost = encounters.loss;
        let remaining = costs.iter().sum::<i64>() + me.penalty + traffic_cost;
        let bounds = field.boundaries();
        let ranks = attack::finish_ranks(&bounds, remaining);
        if let Some(horizons) = &audit_horizons {
            let horizons_out = PyDict::new(py);
            for &h in horizons
                .iter()
                .filter(|h| **h > 0 && lap + i32::from(**h) - 1 <= end)
            {
                let through = lap + i32::from(h) - 1;
                let mine =
                    race.at_exit(me, &stops, through) - me.gap + field.traffic(&stops, through);
                let stay = race.at_exit(me, &[], through) - me.gap;
                let gaps: Vec<_> = cars
                    .iter()
                    .enumerate()
                    .filter(|(i, _)| i.abs_diff(player) == 1)
                    .map(|(i, c)| {
                        let elapsed = race.at_exit(c, &rival_stops[i], through) - c.gap;
                        (&c.code, elapsed - mine, elapsed - stay)
                    })
                    .collect();
                horizons_out.set_item(h, gaps)?;
            }
            audit.set_item(id, horizons_out)?;
        }
        let lo = ranks.iter().min().unwrap();
        let hi = ranks.iter().max().unwrap();
        let traffic = !staying
            && (nearest[(at - lap) as usize] <= REJOIN_TRAFFIC_MS
                || stops.iter().skip(1).any(|&(next, _)| {
                    let exit = race.at_exit(me, &stops, next);
                    (0..cars.len()).filter(|&i| i != player).any(|i| {
                        let rival = rival_at_exit(i, next);
                        (rival, i) < (exit, player) && exit - rival <= REJOIN_TRAFFIC_MS
                    })
                }));
        let stop_cost = stops.iter().map(|(at, _)| race.loss(*at)).sum::<i64>()
            + if me.serve_penalty && !stops.is_empty() {
                me.penalty
            } else {
                0
            };
        let row = PyDict::new(py);
        row.set_item("id", id)?;
        if directions {
            if let Some(slot) = ["A", "B", "C"].iter().position(|&v| v == id) {
                row.set_item("directionAvailable", direction_open[slot])?;
            }
        }
        row.set_item("stop", (at, tyre.code()))?;
        row.set_item("lifeShortfall", current_excess + missing)?;
        row.set_item("tyreIssues", issues)?;
        if live {
            row.set_item(
                "stops",
                stops
                    .iter()
                    .map(|(n, t)| (*n, t.code()))
                    .collect::<Vec<_>>(),
            )?;
        }
        if comparing || directions {
            row.set_item("attackMs", remaining)?;
            row.set_item("responseRanksAtMs", bounds)?;
        }
        row.set_item("remainingMs", remaining)?;
        if let Some(model) = expectations.as_mut() {
            model.publish(&field, &row, &stops, false)?;
        }
        if explore {
            row.set_item("reactions", field.stress(&stops, remaining, traffic_cost))?;
        }
        if let Some(trials) = delay_inputs
            .as_ref()
            .and_then(|d| field.delayed_stops(&stops, &encounters, d))
        {
            row.set_item("serviceDelays", trials)?;
        }
        if explore {
            row.set_item("referenceMs", reference_time(&stops))?;
        }
        let breakdown = PyDict::new(py);
        for (key, value) in ["pit", "ageing", "pace", "warmup"].into_iter().zip(costs) {
            breakdown.set_item(key, value)?;
        }
        breakdown.set_item("traffic", traffic_cost)?;
        breakdown.set_item("penalty", me.penalty)?;
        row.set_item(
            "compoundRuleMet",
            !me.must_change || stops.iter().any(|s| s.1 != me.tyre),
        )?;
        row.set_item("timeCostsMs", breakdown)?;
        row.set_item("wearMs", me.degradation(tyre))?;
        row.set_item(
            "wearObserved",
            me.compound_wear.iter().any(|v| v.0 == tyre)
                || (tyre == me.tyre && me.wear != tyre.wear()),
        )?;
        row.set_item(
            "net",
            1 + rival_cycles
                .iter()
                .filter(|t| **t < me.gap + stop_cost)
                .count(),
        )?;
        row.set_item("finish", (*lo, *hi))?;
        row.set_item("scenarioRanks", ranks)?;
        row.set_item("traffic", traffic || traffic_cost > 0)?;
        let details = PyDict::new(py);
        details.set_item("positions", encounters.rejoin)?;
        details.set_item("delayedLaps", encounters.delayed)?;
        details.set_item("nearby", encounters.cars)?;
        details.set_item("passes", encounters.passes)?;
        details.set_item("delayMs", traffic_cost)?;
        row.set_item("rejoinTraffic", details)?;
        row.set_item(
            "risk",
            if hi - lo >= 5 {
                "High"
            } else if traffic || hi - lo >= 2 {
                "Medium"
            } else {
                "Low"
            },
        )?;
        let viable: Vec<_> = (lap..end)
            .filter(|other| {
                (other - at).abs() <= 2
                    && set_score(*other, tyre).2 <= costs.iter().sum::<i64>() + 1000
            })
            .collect();
        row.set_item(
            "window",
            (
                viable.first().copied().unwrap_or(at),
                viable.last().copied().unwrap_or(at),
            ),
        )?;
        if id == "Candidate" {
            row.set_item("id", format!("option-{}", alternatives.len()))?;
            row.set_item("directionAvailable", true)?;
            alternatives.push(row);
        } else if id == "Weather" {
            row.set_item("directionAvailable", true)?;
            weather_options.push(row);
        } else if id == "Neutral" {
            row.set_item("directionAvailable", true)?;
            neutral_options.push(row);
        } else if id == "Base" {
            row.set_item("directionAvailable", true)?;
            result.set_item("basePlan", row)?;
        } else {
            plans.push(row);
        }
    }
    if explore {
        result.set_item("searchOptions", alternatives)?;
    }
    if !weather_options.is_empty() {
        result.set_item("weatherOptions", weather_options)?;
    }
    if !neutral_options.is_empty() {
        result.set_item("neutralOptions", neutral_options)?;
    }
    if audit_horizons.is_some() {
        result.set_item("auditHorizons", audit)?;
    }
    if let Some(call) = tactic {
        result.set_item("tactic", call.wire(py)?)?;
    }
    if let Some(call) = late {
        result.set_item("lateStint", call.wire(py)?)?;
    }
    // The UI holds the published schedules for a lap. Price every possible
    // first stop so a held schedule can still use the newest rival observations.
    let cuts = PyDict::new(py);
    if !challengers.is_empty() {
        for tyre in [Soft, Medium, Hard, Inter, Wet] {
            if !me.stock.is_empty() && !me.stock.iter().any(|set| set.0 == tyre) {
                continue;
            }
            let outcomes = (lap..end)
                .map(|at| race.cut_risk(me, &[(at, tyre)], &challengers, &shifts))
                .collect::<Vec<_>>();
            cuts.set_item(tyre.code(), outcomes)?;
        }
    }
    result.set_item("cutScenarios", cuts)?;
    result.set_item(
        "cutRivals",
        challengers.iter().map(|c| &c.code).collect::<Vec<_>>(),
    )?;
    result.set_item("plans", plans)?;
    result.set_item("trafficWindowMs", REJOIN_TRAFFIC_MS)?;
    result.set_item("tyreExits", tyre_exits)?;
    result.set_item("rejoins", rejoins)?;
    result.set_item("serviceRejoins", service_rejoins)?;
    if directions || explore {
        result.set_item("reactionNow", field.actors(lap))?;
        if explore {
            result.set_item("reactionDrivers", field.evidence())?;
        }
    }
    result.set_item("rivals", rivals)?;
    if let Some(model) = expectations {
        model.wire(&result, rain_front)?;
    }
    Ok(result)
}

#[cfg(test)]
mod normal_pace_tests {
    use super::*;

    fn fitted(samples: &[(u8, u32)]) -> Option<i64> {
        prepare((
            "ME".to_owned(),
            0,
            "H".to_owned(),
            8,
            70_000,
            samples.to_vec(),
        ))
        .unwrap()
        .fitted_pace_slope()
    }

    #[test]
    fn linear_trend_uses_age_across_gaps_and_counts_laps_not_pairs() {
        let measured = fitted(&[(1, 70_300), (2, 70_600), (4, 71_200), (6, 71_800)]);
        assert_eq!(measured, Some((300 * 3 + 55 * 3) / 6));
        assert_eq!(fitted(&[(1, 70_000), (2, 71_000)]), None);
        assert_eq!(fitted(&[(1, 70_000), (2, 70_100), (2, 72_000)]), None);
    }

    #[test]
    fn isolated_lap_does_not_imply_continuing_degradation() {
        let steady = [
            (0, 70_000),
            (1, 70_055),
            (2, 70_110),
            (3, 70_165),
            (4, 70_220),
        ];
        for i in 0..steady.len() {
            let mut run = steady;
            run[i].1 += 6_000;
            assert_eq!(fitted(&run), Some(Hard.wear()));
        }
        assert_eq!(
            fitted(&[
                (1, 67_000),
                (2, 68_100),
                (3, 68_800),
                (5, 68_700),
                (6, 68_300)
            ]),
            Some(Hard.wear())
        );
    }
}
