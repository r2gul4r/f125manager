//! Pre-entry exposure to losing places in the lane. No future exit labels.
use super::*;

// Extra time before work (can overlap a shared-box queue), then additional
// time occupying the box (work or a release hold). All units milliseconds.
pub(crate) type Excess = (u32, u32);

pub(crate) fn validate(samples: &[Excess]) -> PyResult<()> {
    if samples.len() > 24 || samples.iter().any(|(a, b)| a.saturating_add(*b) > 65_535) {
        return Err(PyValueError::new_err("Invalid service delay observations"));
    }
    Ok(())
}

#[derive(Default)]
struct Outcome {
    finish: Distribution,
    lost: Distribution,
}

// Median rank, expected lost positions, P(loss >= 1), P(loss >= 2) in ppm.
type Summary = (u8, f64, u32, u32);
type Price = (Summary, (u8, u8), Vec<f64>);
type Risk = (Vec<Summary>, Option<Price>);

impl Outcome {
    fn summary(&self) -> Summary {
        let p = &self.lost.rank;
        let ppm = |v: f64| (v.clamp(0., 1.) * 1_000_000.).round() as u32;
        (
            self.finish.quantile(0.5),
            p.iter().enumerate().map(|(i, v)| i as f64 * v).sum(),
            ppm(1. - p[0]),
            ppm(1. - p[0] - p[1]),
        )
    }

    fn add(&mut self, other: &Self, weight: f64) {
        for i in 0..24 {
            self.finish.rank[i] += weight * other.finish.rank[i];
            self.lost.rank[i] += weight * other.lost.rank[i];
        }
    }
}

/// One paired observation per comparable car. The three constant shocks
/// are sensitivity probes only and never receive any probability mass.
#[pyfunction]
pub(crate) fn exit_delay_risk(
    cars: Vec<Car>,
    player: u8,
    loss: u32,
    included: u32,
    samples: Vec<Excess>,
) -> PyResult<Risk> {
    validate(&samples)?;
    let base = Field::new(&cars, player, loss, included)?;
    if cars[base.player].phase != 0 {
        return Err(PyValueError::new_err(
            "Delay risk requires a pre-entry anchor",
        ));
    }
    let run = |(before, occupied): Excess| {
        let mut changed = cars.clone();
        let me = &mut changed[base.player];
        me.before += before;
        me.after += occupied;
        // Re-evaluate BOTH drivers' queue lengths. A teammate arriving
        // second cannot drive through a player whose release is delayed.
        let field = Field {
            cars: &changed,
            ..base
        };
        Outcome {
            finish: field.distribution(),
            lost: field.count(Some(&base)),
        }
    };
    let normal = run((0, 0));
    let mut probes = vec![normal.summary()];
    probes.extend([1000, 2000, 4000].map(|ms| run((0, ms)).summary()));
    if samples.is_empty() {
        return Ok((probes, None));
    }
    let weight = 1. / samples.len() as f64;
    let mut mix = Outcome::default();
    for s in samples {
        if s == (0, 0) {
            mix.add(&normal, weight);
        } else {
            mix.add(&run(s), weight);
        }
    }
    let interval = (mix.finish.quantile(0.1), mix.finish.quantile(0.9));
    Ok((
        probes,
        Some((
            mix.summary(),
            interval,
            mix.finish.rank[..cars.len()].to_vec(),
        )),
    ))
}
