use super::*;

// A projected catch is within one second. A projected on-track pass requires
// a further second of clear-air advantage, with at most one pass per lap.
pub(super) const PASS_MS: i64 = 1000;

pub(super) struct LateCall {
    pub tyre: Tyre,
    pub box_now: bool,
    rival: String,
    catch: Option<i32>,
    exit: usize,
    stay_finish: usize,
    box_finish: usize,
    passes: usize,
    slope: i64,
}

impl LateCall {
    pub fn wire<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let row = PyDict::new(py);
        row.set_item("action", if self.box_now { "box" } else { "stay" })?;
        row.set_item("tyre", self.tyre.code())?;
        row.set_item("rival", &self.rival)?;
        row.set_item("catchLaps", self.catch)?;
        row.set_item("rejoin", self.exit)?;
        row.set_item("stayFinish", self.stay_finish)?;
        row.set_item("boxFinish", self.box_finish)?;
        row.set_item("passes", self.passes)?;
        row.set_item("paceFadeMs", self.slope)?;
        Ok(row)
    }
}

struct Path {
    finish: usize,
    exit: usize,
    passes: usize,
    catch: Option<i32>,
}

struct Battle<'a> {
    race: &'a Race,
    cars: &'a [Car],
    player: usize,
    follower: usize,
    schedules: &'a [Vec<(i32, Tyre)>],
    fraction: f64,
    slope: i64,
    last: i64,
    loss: i64,
}

impl Battle<'_> {
    fn project(&self, box_tyre: Option<Tyre>) -> Path {
        let race = self.race;
        let me = &self.cars[self.player];
        let mut mine = me.gap;
        let stops = box_tyre.map(|t| [(race.lap, t)]);
        let mut rival_times: Vec<_> = self.cars.iter().map(|c| c.gap).collect();
        let mut ahead = vec![false; self.cars.len()];
        let mut attempts = vec![0; self.cars.len()];
        for (i, _) in self
            .cars
            .iter()
            .enumerate()
            .filter(|(i, _)| *i != self.player)
        {
            ahead[i] = (rival_times[i], i) < (mine, self.player);
        }
        let mut exit = 1 + ahead.iter().filter(|a| **a).count();
        let mut passes = 0;
        let mut catch =
            (box_tyre.is_none() && self.cars[self.follower].gap - me.gap <= 1000).then_some(0);
        let mut remaining = self.fraction;
        let mut elapsed_laps = 0.0;
        for n in race.lap..=race.end {
            let age = n - race.lap;
            let own_stop = stops.is_some() && age == 0;
            if let Some(ref schedule) = stops.filter(|_| age > 0) {
                mine += race.duration(me, n, schedule) - race.duration(me, n - 1, schedule);
            } else {
                let faded = self.last + self.slope * i64::from((age + 1).min(3));
                mine += (faded as f64 * remaining).round() as i64;
            }
            if own_stop {
                mine += self.loss + if me.serve_penalty { me.penalty } else { 0 };
            }
            elapsed_laps += remaining;
            let mut can_pass = !(race.neutral && age == 0);
            let mut order = Vec::new();
            for (i, c) in self
                .cars
                .iter()
                .enumerate()
                .filter(|(i, _)| *i != self.player)
            {
                let stops = &self.schedules[i];
                let residual = c.fitted_in_pit && n == race.lap;
                let stopped = residual || stops.iter().any(|s| s.0 == n);
                rival_times[i] += race.duration(c, n, stops) - race.duration(c, n - 1, stops);
                if c.serve_penalty
                    && (residual || (!c.fitted_in_pit && stops.first().is_some_and(|s| s.0 == n)))
                {
                    rival_times[i] += c.penalty;
                }
                if i == self.follower
                    && box_tyre.is_none()
                    && catch.is_none()
                    && rival_times[i] - mine <= 1000
                {
                    catch = Some(elapsed_laps.ceil() as i32);
                }
                if stopped || own_stop {
                    attempts[i] = 0;
                    ahead[i] = (rival_times[i], i) < (mine, self.player);
                } else if ahead[i] {
                    order.push(i);
                } else if !race.neutral || age > 0 {
                    ahead[i] =
                        attack::encounter(rival_times[i], mine, race, true, &mut attempts[i]).1;
                }
            }
            if own_stop {
                exit = 1 + ahead.iter().filter(|a| **a).count();
            }
            // Encounter the rearmost car first. Carry time lost in its wake
            // forward, including on the lap immediately after a pit stop.
            order.sort_unstable_by_key(|&i| std::cmp::Reverse((rival_times[i], i)));
            for i in order {
                let (next, passed) =
                    attack::encounter(mine, rival_times[i], race, can_pass, &mut attempts[i]);
                mine = next;
                if passed {
                    ahead[i] = false;
                    passes += 1;
                    can_pass = false;
                } else {
                    break;
                }
            }
            remaining = 1.0;
        }
        let own_penalty = if box_tyre.is_some() && me.serve_penalty {
            0
        } else {
            me.penalty
        };
        let finish = 1 + self
            .cars
            .iter()
            .enumerate()
            .filter(|(i, c)| {
                if *i == self.player {
                    return false;
                }
                let penalty =
                    if c.serve_penalty && (c.fitted_in_pit || !self.schedules[*i].is_empty()) {
                        0
                    } else {
                        c.penalty
                    };
                if penalty == own_penalty {
                    ahead[*i]
                } else {
                    rival_times[*i] + penalty < mine + own_penalty
                }
            })
            .count();
        Path {
            finish,
            exit,
            passes,
            catch,
        }
    }
}

pub(super) fn compare(
    race: &Race,
    cars: &[Car],
    player: usize,
    schedules: &[Vec<(i32, Tyre)>],
    context: Option<(f64, String)>,
    loss: i64,
) -> Option<LateCall> {
    let (fraction, code) = context?;
    let me = &cars[player];
    let left = race.end - race.lap + 1;
    if !(2..=6).contains(&left)
        || !(0.0..=1.0).contains(&fraction)
        || race.surface != 0
        || !(race.lap..=race.end).all(|n| race.conditions(n) == 0)
    {
        return None;
    }
    let follower = cars
        .iter()
        .position(|c| c.code == code && !c.pitting && c.gap >= me.gap)?;
    let [.., (a, t1), (b, t2), (c, t3)] = me.clean_laps.as_slice() else {
        return None;
    };
    if i32::from(*c) + 1 != me.age
        || u16::from(*b) != u16::from(*a) + 1
        || u16::from(*c) != u16::from(*b) + 1
    {
        return None;
    }
    let d1 = i64::from(*t2) - i64::from(*t1);
    let d2 = i64::from(*t3) - i64::from(*t2);
    let slope = if d1 > 0 && d2 > 0 && (d1 + d2) / 2 >= 250 {
        ((d1 + d2) / 2).min(1500)
    } else {
        // A tyre can lose pace and then plateau. Require two slow laps
        // against both preceding clean laps instead of projecting one outlier.
        let [.., (prev_age, prev), _, _, _] = me.clean_laps.as_slice() else {
            return None;
        };
        if u16::from(*prev_age) + 1 != u16::from(*a)
            || i64::from((*t2).min(*t3)) - i64::from((*prev).max(*t1)) < 750
        {
            return None;
        }
        0
    };
    let battle = Battle {
        race,
        cars,
        player,
        follower,
        schedules,
        fraction,
        slope,
        last: i64::from(*t3),
        loss,
    };
    let stay = battle.project(None);
    let (boxed, tyre) = [Soft, Medium, Hard]
        .into_iter()
        .filter(|t| {
            me.stock
                .iter()
                .find(|s| s.0 == *t)
                .is_some_and(|s| s.2 >= left - 1)
        })
        .map(|t| (battle.project(Some(t)), t))
        .min_by_key(|(p, t)| (p.finish, me.new_lap(*t, race.surface)))?;
    Some(LateCall {
        tyre,
        box_now: boxed.finish < stay.finish
            || (boxed.finish == stay.finish && me.remaining.is_some_and(|l| l < left)),
        rival: code,
        catch: stay.catch,
        exit: boxed.exit,
        stay_finish: stay.finish,
        box_finish: boxed.finish,
        passes: boxed.passes,
        slope,
    })
}
