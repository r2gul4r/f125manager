//! Pit-exit order on a common game clock. The race's normal net loss already
//! includes one normal operation. Replace that component, never add it twice.
//! Cars sharing a box are enumerated jointly, so the same queue cannot move
//! both cars independently. No post-visit labels are inputs to this model.
use pyo3::{exceptions::PyValueError, prelude::*};

pub(crate) mod delay;

#[derive(FromPyObject, Clone, Copy, Debug)]
#[pyo3(from_item_all)]
pub(crate) struct Car {
    slot: u8,
    order: u8,             // retained on-track order for exact ties
    mate: Option<u8>,      // reciprocal, only for an unambiguous pair
    gap: i32,              // signed on-track gap to the player (ms)
    eta: i32,              // signed arrival relative to player pit entry (ms)
    race_eta: Option<i32>, // entry gap for a stop on a different scoring lap
    pit: u8,               // this lap, percent
    work: u32,             // total service (observed floor if still running)
    before: u32,           // outside service, including any queue already seen
    after: u32,            // outside service, after the timer
    penalty: u32,          // only the part not already in a measured hold
    phase: u8,             // 0 forecast, 1 in lane, 2 working, 3 released, 4 exited
    movement: i32,         // change vs normal moving time, excluding service and holds
}

impl Car {
    fn probability(self) -> f64 {
        f64::from(self.pit) / 100.
    }

    fn stationary(self) -> i32 {
        (self.work + self.penalty + self.before + self.after) as i32
    }

    fn extra_wait(self, mate: Option<Self>) -> i32 {
        let Some(first) = mate else { return 0 };
        if self.phase >= 2 || first.phase == 4 {
            return 0;
        }
        // Both travel the same route to the same box. Their common transit
        // cancels. Only time beyond an existing pre-work hold is additional.
        if first.phase >= 2 || (first.eta, first.order) < (self.eta, self.order) {
            (first.eta + first.stationary() - self.eta - self.before as i32).max(0)
        } else {
            0
        }
    }
}

struct Field<'a> {
    cars: &'a [Car],
    player: usize,
    pairs: [Option<usize>; 24],
    transit: i32,
}

impl<'a> Field<'a> {
    fn new(cars: &'a [Car], slot: u8, loss: u32, included: u32) -> PyResult<Self> {
        let invalid = || PyValueError::new_err("Invalid pit timing or driver field");
        if cars.is_empty()
            || cars.len() > 24
            || slot >= 24
            || loss == 0
            || loss > 120000
            || included == 0
            || included > loss
        {
            return Err(invalid());
        }
        let mut indices = [None; 24];
        let mut orders = 0u32;
        for (i, c) in cars.iter().enumerate() {
            if c.slot >= 24
                || !(1..=24).contains(&c.order)
                || orders & (1 << c.order) != 0
                || indices[c.slot as usize].replace(i).is_some()
                || c.gap.unsigned_abs() > 3_600_000
                || c.eta.unsigned_abs() > 3_600_000
                || c.race_eta
                    .is_some_and(|gap| c.phase == 0 || gap.unsigned_abs() > 3_600_000)
                || c.movement.unsigned_abs() > 120_000
                || c.pit > 100
                || c.phase > 4
                || (c.phase != 0 && c.pit != 100)
                || c.work > 120_000
                || c.before > 120_000
                || c.after > 120_000
                || c.penalty > 255_000
            {
                return Err(invalid());
            }
            orders |= 1 << c.order;
        }
        let player = indices[slot as usize].ok_or_else(invalid)?;
        if cars[player].pit != 100
            || cars[player].eta != 0
            || cars[player].race_eta.is_some()
            || cars[player].gap != 0
            || cars[player].phase == 4
        {
            return Err(invalid());
        }
        let mut pairs = [None; 24];
        for (i, c) in cars.iter().enumerate() {
            if let Some(mate) = c.mate {
                let j = indices
                    .get(mate as usize)
                    .copied()
                    .flatten()
                    .ok_or_else(invalid)?;
                if i == j || cars[j].mate != Some(c.slot) {
                    return Err(invalid());
                }
                pairs[i] = Some(j);
            }
        }
        Ok(Self {
            cars,
            player,
            pairs,
            transit: (loss - included) as i32,
        })
    }

    fn wait(&self, i: usize) -> i32 {
        self.cars[i].extra_wait(self.pairs[i].map(|j| self.cars[j]))
    }

    fn ahead(&self, i: usize, pit: bool, mate_stops: bool, my_exit: i32) -> usize {
        let other = self.cars[i];
        // Only a car on the same scoring lap is known to be ahead by
        // leaving first. The physical clocks still govern a shared box.
        if other.phase == 4 && other.race_eta.is_none() {
            return 1;
        }
        let at = if pit {
            other.race_eta.unwrap_or(other.eta)
                + other.stationary()
                + self.transit
                + other.movement
                + if mate_stops { self.wait(i) } else { 0 }
        } else {
            other.gap
        };
        usize::from((at, other.order) < (my_exit, self.cars[self.player].order))
    }

    fn distribution(&self) -> Distribution {
        self.count(None)
    }

    // Count cars crossing our release time due to the delay. Each rival
    // pair makes the same choices in both worlds. Subtracting two rank
    // quantiles would lose that link.
    fn count(&self, free_box: Option<&Self>) -> Distribution {
        let mut result = Distribution::default();
        let me = self.cars[self.player];
        let mate = self.pairs[self.player];
        // Condition on the player's teammate first. Their choice affects our
        // release time and therefore every other comparison simultaneously.
        let mate_p = mate.map_or(0., |j| self.cars[j].probability());
        let clear_exit = me.eta + me.stationary() + self.transit + me.movement;
        let shared_exit = clear_exit + self.wait(self.player);
        let baseline = free_box.map(|f| {
            let c = f.cars[f.player];
            c.eta + c.stationary() + f.transit + c.movement
        });
        for (stops, weight) in choices(mate_p) {
            if weight == 0. {
                continue;
            }
            let exit = if stops { shared_exit } else { clear_exit };
            let count = |i, enters, teammate| {
                let now = self.ahead(i, enters, teammate, exit);
                if let (Some(f), Some(at)) = (free_box, baseline) {
                    now.saturating_sub(f.ahead(i, enters, teammate, at))
                } else {
                    now
                }
            };
            let mut mass = [0.; 24];
            let mut last = 0;
            if let Some(j) = mate {
                last = count(j, stops, true);
                result.behind[j] += weight * (1 - last) as f64;
                result.if_stopping[j] = (1 - self.ahead(j, true, true, shared_exit)) as f64;
            }
            mass[last] = 1.;
            for (i, car) in self.cars.iter().enumerate() {
                let pair = self.pairs[i];
                if i == self.player || Some(i) == mate || pair.is_some_and(|j| j < i) {
                    continue;
                }
                let p = car.probability();
                let q = pair.map_or(0., |j| self.cars[j].probability());
                let mut group = [0.; 3];
                for (a, pa) in choices(p) {
                    for (b, pb) in choices(q) {
                        let left = count(i, a, b);
                        let right = pair.map_or(0, |j| count(j, b, a));
                        group[left + right] += pa * pb;
                        let chance = weight * pa * pb;
                        result.behind[i] += chance * (1 - left) as f64;
                        if a {
                            result.if_stopping[i] += weight * pb * (1 - left) as f64;
                        }
                        if let Some(j) = pair {
                            result.behind[j] += chance * (1 - right) as f64;
                            if b {
                                result.if_stopping[j] += weight * pa * (1 - right) as f64;
                            }
                        }
                    }
                }
                last += 1 + usize::from(pair.is_some());
                for k in (0..=last).rev() {
                    mass[k] = group[0] * mass[k]
                        + if k >= 1 { group[1] * mass[k - 1] } else { 0. }
                        + if k >= 2 { group[2] * mass[k - 2] } else { 0. };
                }
            }
            for (target, partial) in result.rank.iter_mut().zip(mass) {
                *target += weight * partial;
            }
        }
        result
    }
}

fn choices(p: f64) -> [(bool, f64); 2] {
    [(false, 1. - p), (true, p)]
}

#[derive(Default)]
struct Distribution {
    rank: [f64; 24], // index 0 = P1, including outcomes worse than classic box-now
    behind: [f64; 24],
    if_stopping: [f64; 24],
}

impl Distribution {
    fn quantile(&self, p: f64) -> u8 {
        let mut cdf = 0.;
        // Exact ties retain the less optimistic rank.
        for (index, prob) in self.rank.iter().enumerate() {
            cdf += prob;
            if cdf > p + 1e-12 {
                return index as u8 + 1;
            }
        }
        24
    }
}

// Slot, additional queue if both enter, probability of finishing behind the
// player, probability of doing so given pit entry. Probabilities in ppm.
type Detail = (u8, i32, u32, u32);
type Projection = (u8, f64, (u8, u8), Vec<f64>, Vec<Detail>, u8);

#[pyfunction]
pub(crate) fn exit_projection(
    mut cars: Vec<Car>,
    player: u8,
    loss: u32,
    included: u32,
) -> PyResult<Projection> {
    let field = Field::new(&cars, player, loss, included)?;
    let d = field.distribution();
    let ppm = |p: f64| (p.clamp(0., 1.) * 1_000_000.).round() as u32;
    let info = cars
        .iter()
        .enumerate()
        .map(|(i, c)| {
            (
                c.slot,
                field.wait(i),
                ppm(d.behind[i]),
                ppm(d.if_stopping[i]),
            )
        })
        .collect();
    let mean = d
        .rank
        .iter()
        .enumerate()
        .map(|(i, p)| (i + 1) as f64 * p)
        .sum();
    // Counterfactual sensitivity only. No extra second is charged in the forecast.
    let idx = field.player;
    let extra = if cars[idx].phase < 3 && cars[idx].work <= 119_000 {
        cars[idx].work += 1000;
        Field::new(&cars, player, loss, included)?
            .distribution()
            .quantile(0.5)
    } else {
        d.quantile(0.5)
    };
    Ok((
        d.quantile(0.5),
        mean,
        (d.quantile(0.1), d.quantile(0.9)),
        d.rank[..cars.len()].to_vec(),
        info,
        extra,
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn car(slot: u8, gap: i32, pit: u8, mate: Option<u8>) -> Car {
        Car {
            slot,
            order: slot + 1,
            mate,
            gap,
            eta: gap,
            race_eta: None,
            pit,
            work: 2500,
            before: 0,
            after: 500,
            penalty: 0,
            phase: 0,
            movement: 0,
        }
    }

    #[test]
    fn earlier_lap_exit_cannot_gain_a_lap_but_can_still_block_the_box() {
        let me = car(0, 0, 100, Some(1));
        let mut rival = car(1, 85000, 100, Some(0));
        rival.eta = -400;
        rival.phase = 2;
        rival.race_eta = Some(85000);
        let p = exit_projection(vec![me, rival], 0, 20_000, 3000).unwrap();
        assert_eq!((p.0, p.4[0].1), (1, 2600));
        rival.phase = 4;
        let p = exit_projection(vec![me, rival], 0, 20_000, 3000).unwrap();
        assert_eq!((p.0, p.4[0].1), (1, 0));
        rival.race_eta = None;
        assert_eq!(
            exit_projection(vec![me, rival], 0, 20_000, 3000).unwrap().0,
            2
        );
    }

    #[test]
    fn box_loss_includes_one_operation_and_the_order_can_worsen() {
        let me = car(0, 0, 100, None);
        let mut other = car(1, 20_100, 0, None);
        let p = exit_projection(vec![me, other], 0, 20_000, 3000).unwrap();
        assert_eq!((p.0, p.5), (1, 2));
        other.eta = 400;
        other.pit = 100;
        other.work = 1900;
        assert_eq!(
            exit_projection(vec![me, other], 0, 20_000, 3000).unwrap().0,
            2
        );
        other.after += 201;
        assert_eq!(
            exit_projection(vec![me, other], 0, 20_000, 3000).unwrap().0,
            1
        );
    }

    #[test]
    fn shared_queue_is_conditioned_on_a_single_pit_decision() {
        let mut me = car(0, 0, 100, Some(1));
        let mate = car(1, -1200, 40, Some(0));
        let car_a = car(2, 20_500, 0, None);
        let car_b = car(3, 21_500, 0, None);
        let p = exit_projection(vec![me, mate, car_a, car_b], 0, 20_000, 3000).unwrap();
        assert_eq!(p.4[0].1, 1800);
        assert_eq!(p.3, vec![0., 0.6, 0., 0.4]);
        me.before = 1100;
        assert_eq!(me.extra_wait(Some(mate)), 700);
        me.phase = 2;
        assert_eq!(me.extra_wait(Some(mate)), 0);
    }

    #[test]
    fn probes_do_not_create_probability_or_double_count_a_teammate_queue() {
        let grid = vec![
            car(0, 0, 100, Some(1)),
            car(1, -1200, 40, Some(0)),
            car(2, 20_500, 0, None),
            car(3, 21_500, 0, None),
        ];
        let (probes, empty) =
            delay::exit_delay_risk(grid.clone(), 0, 20_000, 3000, vec![]).unwrap();
        assert!(empty.is_none());
        assert_eq!(
            (probes[0].0, probes[0].2, probes[0].3),
            (2, 400_000, 400_000)
        );
        assert_eq!(probes[2], (4, 2., 1_000_000, 1_000_000));
        let (_, sample) = delay::exit_delay_risk(grid, 0, 20_000, 3000, vec![(0, 0); 4]).unwrap();
        let (stats, band, mass) = sample.unwrap();
        assert_eq!(stats, probes[0]);
        assert_eq!(band, (2, 4));
        assert_eq!(mass, vec![0., 0.6, 0., 0.4]);
    }

    #[test]
    fn extra_time_before_work_can_overlap_a_wait_but_a_slow_release_cannot() {
        let grid = vec![
            car(0, 0, 100, Some(1)),
            car(1, -1500, 100, Some(0)),
            car(2, 22_000, 0, None),
        ];
        let (_, sample) =
            delay::exit_delay_risk(grid, 0, 20_000, 3000, vec![(1200, 0), (0, 1200)]).unwrap();
        let (stats, _, mass) = sample.unwrap();
        assert_eq!(mass, vec![0., 0.5, 0.5]);
        // The existing exit model breaks an exact median tie conservatively.
        assert_eq!(stats, (3, 0.5, 500_000, 0));
    }

    #[test]
    fn joined_rival_choices_and_limits() {
        let me = car(0, 0, 100, None);
        let first = car(1, -2000, 50, Some(2));
        let second = car(2, -1000, 50, Some(1));
        let p = exit_projection(vec![me, first, second], 0, 20_000, 3000).unwrap();
        assert_eq!(p.3, vec![0., 0.25, 0.75]);
        assert_eq!(p.4[2], (2, 2000, 250000, 500000));
        let mut grid: Vec<_> = (0..24)
            .map(|s| car(s, 1000 * i32::from(s), 50, None))
            .collect();
        grid[0] = me;
        let d = exit_projection(grid, 0, 20_000, 3000).unwrap();
        assert_eq!(d.3.len(), 24);
        assert!((d.3.iter().sum::<f64>() - 1.).abs() < 1e-10);
    }
}
