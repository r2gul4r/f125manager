use super::*;

// Positive margins put the player ahead after both cars have stopped.
#[derive(FromPyObject)]
#[pyo3(from_item_all)]
pub struct Inputs {
    position: usize,
    pub(super) ahead: Option<String>,
    pub(super) behind: Option<String>,
    pub(super) recent: Vec<String>,
    pub(super) warmup: Vec<(String, i64)>,
    sectors: Vec<(String, i64)>,
    teammate: Option<String>,
    serviced_rivals: Vec<String>,
}

// Only compare like sectors after subtracting each driver's own baseline.
// A single car or a rain code alone doesn't establish a crossover.
impl Inputs {
    pub(super) fn crossover(&self, fitted: Tyre, surface: u8) -> (usize, usize, Option<i64>) {
        let group = |target| {
            let mut deltas: Vec<_> = self
                .sectors
                .iter()
                .filter(|(code, _)| Tyre::parse(code).is_ok_and(|t| t.suits(target)))
                .map(|s| s.1.clamp(-30_000, 30_000))
                .collect();
            deltas.sort_unstable();
            let n = deltas.len();
            let median = (n >= 2).then(|| (deltas[n / 2] + deltas[(n - 1) / 2]) / 2);
            (n, median)
        };
        let (a, current) = group(fitted.surface());
        let (b, target) = group(surface);
        (a, b, current.zip(target).map(|(c, t)| c - t))
    }
}

pub(super) struct Decision {
    pub kind: &'static str,
    target: String,
    pub pick: (i32, Tyre),
    alternate: (i32, Tyre),
    text: String,
    pub strong: bool,
    comparisons: Vec<(i32, i64, i64)>,
}

impl Decision {
    pub fn wire<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let row = PyDict::new(py);
        row.set_item("kind", self.kind)?;
        row.set_item("target", &self.target)?;
        row.set_item("at", self.pick.0)?;
        row.set_item("alternative", (self.alternate.0, self.alternate.1.code()))?;
        row.set_item("tyre", self.pick.1.code())?;
        row.set_item("speech", &self.text)?;
        row.set_item("strong", self.strong)?;
        row.set_item("comparisons", &self.comparisons)?;
        Ok(row)
    }
}

struct Options<'a> {
    race: &'a Race,
    cars: &'a [Car],
    player: usize,
    schedules: &'a [Vec<(i32, Tyre)>],
    serviced: bool,
}

impl Options<'_> {
    fn stops(&self, at: i32, tyre: Tyre) -> Option<Vec<(i32, Tyre)>> {
        let me = &self.cars[self.player];
        let (plan, missing) = self.race.stint_stops(me, &[(at, tyre)], |_, _, _, _| {});
        (missing == 0
            && me.stock.iter().any(|s| s.0 == tyre)
            && (self.serviced || self.race.surface > 0 || plan.iter().any(|s| s.1 != me.tyre))
            && self.race.fitted_shortfall(me, at) == 0)
            .then_some(plan)
    }
    fn both(&self, tyre: Tyre) -> Option<(i64, i64)> {
        let race = self.race;
        let me = &self.cars[self.player];
        let cost = |at| {
            self.stops(at, tyre)
                .map(|s| race.duration(me, race.end, &s))
        };
        Some((cost(race.lap)?, cost(race.lap + 1)?))
    }
    fn margin(
        &self,
        other: usize,
        rival_stops: &[(i32, Tyre)],
        at: i32,
        tyre: Tyre,
        boundary: i32,
    ) -> i64 {
        let race = self.race;
        let me = &self.cars[self.player];
        let rival = &self.cars[other];
        let stops = race.stint_stops(me, &[(at, tyre)], |_, _, _, _| {}).0;
        let exit = race.at_exit(me, &stops, at);
        let mut elapsed = race.at_exit(me, &stops, boundary);
        if boundary > at {
            // A slower car ahead on exit can consume the fresh-tyre advantage.
            // A car that pits during this interval clears the player's path.
            let delay = self
                .cars
                .iter()
                .enumerate()
                .filter(|(i, _)| *i != other && *i != self.player)
                .filter_map(|(i, c)| {
                    let schedule = &self.schedules[i];
                    let gap = exit - race.at_exit(c, schedule, at);
                    if !(0..=REJOIN_TRAFFIC_MS).contains(&gap)
                        || schedule.iter().any(|s| s.0 > at && s.0 <= boundary)
                    {
                        return None;
                    }
                    Some((race.at_exit(c, schedule, boundary) - elapsed).max(0))
                })
                .max()
                .unwrap_or(0);
            elapsed += delay.min(race.pass_ms);
        }
        race.at_exit(rival, rival_stops, boundary) - elapsed
    }
}

fn margin_text(ms: i64) -> String {
    if ms.abs() < 50 {
        "level".into()
    } else {
        format!(
            "{:.1}s {}",
            ms.abs() as f64 / 1000.,
            if ms > 0 { "ahead" } else { "behind" }
        )
    }
}

#[allow(clippy::too_many_arguments)]
pub(super) fn evaluate(
    race: &Race,
    cars: &[Car],
    player: usize,
    schedules: &[Vec<(i32, Tyre)>],
    input: &Inputs,
    serviced: bool,
    base: (i32, Tyre),
    ranks: &[(usize, [i64; 5])],
) -> Option<Decision> {
    let me = &cars[player];
    let lap = race.lap;
    if lap >= race.end || me.stock.is_empty() {
        return None;
    }
    let options = Options {
        race,
        cars,
        player,
        schedules,
        serviced,
    };
    let fastest = |at: i32, surface: u8| {
        [Soft, Medium, Hard, Inter, Wet]
            .into_iter()
            .filter(|t| t.suits(surface))
            .filter_map(|t| {
                options
                    .stops(at, t)
                    .map(|s| (race.duration(me, race.end, &s), t))
            })
            .min_by_key(|s| s.0)
            .map(|s| s.1)
    };
    let simple = |kind, target: String, pick, alternate, text, strong| Decision {
        kind,
        target,
        pick,
        alternate,
        text,
        strong,
        comparisons: vec![],
    };
    let mut wet = race.surface;
    let (_, _, advantage) = input.crossover(me.tyre, wet);
    let confirmed = advantage.is_some_and(|ms| ms > 500);
    let fitted_faster = advantage.is_some_and(|ms| ms < -500);
    let slicks_in_heavy_rain = wet == 2 && me.tyre.suits(0) && !race.neutral;
    if !me.tyre.suits(wet) {
        if !slicks_in_heavy_rain
            && fitted_faster
            && lap + 1 < race.end
            && me.remaining.is_none_or(|l| l > 0)
        {
            if let Some(next) = fastest(lap + 1, race.conditions(lap + 2)) {
                return Some(simple("weather_pace_hold",String::new(),(lap+1,next),base,
                    "Stay out one lap. Relative sector times still favour the fitted compound group; reassess the crossover next sector.".into(),true));
            }
        }
        let short = (lap + 1..=(lap + 2).min(race.end)).any(|n| me.tyre.suits(race.conditions(n)));
        let tyre = fastest(lap, wet).or_else(|| short.then_some(race.replacement(lap, Hard)))?;
        let wait =
            short && !confirmed && !slicks_in_heavy_rain && me.remaining.is_none_or(|l| l > 0);
        let pick = if wait {
            let next = (lap + 1..=(lap + 2).min(race.end - 1))
                .find(|n| me.tyre.suits(race.conditions(*n)));
            if serviced
                && me.remaining.is_some_and(|life| life > race.end - lap)
                && (lap + 1..=race.end).all(|n| me.tyre.suits(race.conditions(n)))
            {
                (race.end, me.tyre)
            } else {
                next.and_then(|at| fastest(at, race.conditions(at + 1)).map(|t| (at, t)))?
            }
        } else {
            (lap, tyre)
        };
        let wait = wait && pick.0 > lap;
        if !wait && options.stops(lap, tyre).is_none() {
            return None;
        }
        let text = if wait {
            "Stay out. The forecast returns to our tyre within two laps; reassess next sector."
                .into()
        } else if !confirmed && !slicks_in_heavy_rain {
            "Weather change. Check the relative pace before committing to a stop.".into()
        } else {
            format!(
                "Box for {}. The reported weather favours a change. {}",
                tyre.code(),
                if confirmed {
                    "Sector times on the replacement support the switch."
                } else {
                    "Field crossover pace is unconfirmed."
                }
            )
        };
        return Some(simple(
            if wait {
                "weather_bridge"
            } else {
                "weather_change"
            },
            String::new(),
            pick,
            (lap, tyre),
            text,
            !wait && (confirmed || slicks_in_heavy_rain),
        ));
    }
    if let Some(at) = (lap..=(lap + 2).min(race.end - 1)).find(|n| race.conditions(*n + 1) != wet) {
        wet = race.conditions(at + 1);
        if let Some(tyre) = fastest(at, wet) {
            let timing = if at == lap {
                "Box this lap".to_string()
            } else {
                format!("Stay out until the end of lap {at}")
            };
            return Some(simple(
                "weather_bridge",
                String::new(),
                (at, tyre),
                base,
                format!(
                    "{timing} for {}. Forecast crossover around lap {}. Reassess the sectors.",
                    tyre.code(),
                    at + 1
                ),
                false,
            ));
        }
    }
    let reference = if base.0 == race.end {
        vec![]
    } else {
        race.stint_stops(me, &[base], |_, _, _, _| {}).0
    };
    let base_cost = race.duration(me, race.end, &reference);
    let rank = |time: i64| {
        ranks
            .iter()
            .filter(|(_, r)| r[2] < me.gap + me.penalty + time)
            .count()
    };
    let tyre = fastest(lap, race.surface)?;
    let cost = |at, t| {
        options
            .stops(at, t)
            .map(|s| race.duration(me, race.end, &s))
    };
    let now = cost(lap, tyre)?;
    if let Some(mate) = input
        .teammate
        .as_ref()
        .and_then(|s| cars.iter().find(|c| &c.code == s && c.pitting))
    {
        if me.gap >= mate.gap && me.gap - mate.gap < 3000 && base.0 <= lap + 1 {
            if let Some(next) = fastest(lap + 1, race.surface) {
                return Some(simple("avoid_double_stack",mate.code.clone(),(lap+1,next),(lap,tyre),
                    format!("Hold one lap. {} is in the pits and the gap is under three seconds; avoid queuing.",mate.code),true));
            }
        }
    }
    if race.neutral
        && race.loss(lap) < i64::from(race.pit_ms)
        && (base.0 == lap || now <= base_cost)
    {
        return Some(simple("neutral_stop",String::new(),(lap,tyre),base,format!("Box for {} under neutralisation. Estimated pit loss {:.1}s versus {:.1}s under green.",
            tyre.code(),race.loss(lap) as f64/1000.,race.pit_ms as f64/1000.),true));
    }
    if race.neutral || race.surface != 0 || lap < 2 || lap + 1 >= race.end {
        return None;
    }
    let mut targets = Vec::new();
    let mut fallback = None;
    if input.position > 1 {
        if let Some(a) = &input.ahead {
            targets.push((a.as_str(), false));
        }
        for name in &input.recent {
            if Some(name) != input.ahead.as_ref() && Some(name) != input.behind.as_ref() {
                targets.push((name.as_str(), false));
            }
        }
    }
    if let Some(b) = &input.behind {
        targets.push((b.as_str(), true));
    }
    for (name, cover) in targets {
        let Some(i) = cars.iter().position(|c| c.code == name) else {
            continue;
        };
        let rival = &cars[i];
        let recent = input.recent.iter().any(|s| s == name);
        let stopped = recent || rival.pitting;
        if cover && !stopped {
            continue;
        }
        let spent = if rival.pitting {
            i64::from(rival.accrued_pit_ms.unwrap_or(0))
        } else if recent {
            race.stop_cost(rival, lap)
        } else {
            0
        };
        let effective_gap = rival.gap - me.gap - spent;
        let cover = cover && (!stopped || effective_gap >= 0);
        if effective_gap.abs() > 6000 {
            continue;
        }
        if !cover && recent && effective_gap > 0 {
            continue;
        }
        let predicted = race.rival_stop(rival, 0);
        if !stopped && predicted > lap + 5 && base.0 > lap + 2 {
            continue;
        }
        let Some((tyre, (now, wait))) = [Soft, Medium, Hard]
            .into_iter()
            .filter_map(|t| options.both(t).map(|c| (t, c)))
            .min_by_key(|(_, c)| c.0 + c.1)
        else {
            continue;
        };
        let can_finish = input.serviced_rivals.iter().any(|c| c == name)
            && race.rival_stop(rival, 4) >= race.end;
        if !stopped && can_finish && predicted >= race.end {
            continue;
        }
        let center = if stopped {
            lap
        } else {
            predicted.clamp(lap + 1, race.end - 1)
        };
        let mut responses = if stopped {
            vec![center]
        } else {
            vec![lap + 1, center, (center + 1).min(race.end - 1)]
        };
        responses.sort_unstable();
        responses.dedup();
        let mut cases = vec![];
        for at in responses {
            let replacement = rival.replacement(
                race.conditions(at + 1),
                race.replacement(at, Hard),
                race.end - at,
            );
            let schedule = if rival.fitted_in_pit || (recent && !rival.pitting) {
                vec![]
            } else {
                race.stint_stops(rival, &[(at, replacement)], |_, _, _, _| {})
                    .0
            };
            let boundary = at.max(lap + 1);
            cases.push((
                at,
                options.margin(i, &schedule, lap, tyre, boundary),
                options.margin(i, &schedule, lap + 1, tyre, boundary),
            ));
        }
        if can_finish && !stopped {
            // Zero is the no-further-stop scenario. Price it at the flag.
            cases.push((
                0,
                options.margin(i, &[], lap, tyre, race.end),
                options.margin(i, &[], lap + 1, tyre, race.end),
            ));
        }
        let &(_, a, b) = cases.iter().find(|c| c.0 == center)?;
        let box_now = a > b;
        let chosen = if box_now { now } else { wait };
        let advantage = if box_now { a } else { b };
        let robust = cases.iter().all(|&(_, x, y)| {
            if box_now {
                x > y && x > 0
            } else {
                y > x && y > 0
            }
        });
        // A distant scheduled stop is not an imminent undercut. When both
        // options already clear the rival, protect the accepted strategy.
        let window_open = stopped || center <= lap + 3;
        let changes_order = cases.iter().any(|&(_, x, y)| {
            if box_now {
                y <= 0 && x > 0
            } else {
                x <= 0 && y > 0
            }
        });
        let wins = window_open
            && changes_order
            && advantage >= 300
            && (a - b).abs() >= 300
            && robust
            && rank(chosen) <= rank(base_cost)
            && chosen <= base_cost + 2000;
        let kind = if !wins {
            "hold_track_position"
        } else if cover && box_now {
            "cover"
        } else if box_now && !stopped {
            "undercut"
        } else if !box_now && stopped {
            "overcut"
        } else if box_now {
            "cover"
        } else {
            "extend"
        };
        let pick = if !wins {
            base
        } else {
            (lap + i32::from(!box_now), tyre)
        };
        let instruction = if !wins {
            "Keep the base plan."
        } else if box_now {
            "Box this lap."
        } else {
            "Extend one lap."
        };
        let timing = if recent && !rival.pitting {
            "already stopped".into()
        } else {
            format!("projected to stop on lap {center}")
        };
        let mut call=simple(kind,name.into(),pick,(lap+i32::from(box_now),tyre),
            format!("{instruction} {} {timing}. Projected gap after both stops: box now {}, wait one lap {}.",rival.code,margin_text(a),margin_text(b)),wins);
        call.comparisons = cases;
        if wins {
            return Some(call);
        }
        // Still report the comparison when neither attack earns track position.
        if fallback.is_none() {
            fallback = Some(call);
        }
    }
    fallback
}
