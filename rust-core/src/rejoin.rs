//! Immediate pit exit counterfactuals. The ordinary rank and all race decisions
//! remain independent of the shadow projection.
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

/// Lap packet frame, player slot, lap, safety, loss, slots whose stop changes the order.
pub(crate) type Exposure = (u32, u8, u8, u8, u32, u32);

/// The classic projection has already counted this rival ahead of us. A stop
/// only matters if it can reverse that order. Do not give back places already
/// accounted for by a lane timer or the observed in-lap state.
pub(crate) fn reversible(
    me: &[u8; 57],
    rival: &[u8; 57],
    gap: u32,
    finish: u32,
    loss: u32,
) -> bool {
    if rival[32] <= me[32]
        || rival[33] != me[33]
        || rival[34] != 0
        || rival[44] == 2
        || rival[46] != 0
    {
        return false;
    }
    // Assume both cars pay the same current green/neutral loss. A time
    // penalty only counts when the game says it is served at this stop.
    let penalty = if rival[51] == 1 {
        u32::from(rival[38]) * 1000
    } else {
        0
    };
    // Ties keep the original running order, so the following car stays behind.
    gap.saturating_add(loss).saturating_add(penalty) >= finish
}

type Projection = (u8, f64, (u8, u8), Vec<f64>);

/// Exact distribution under independent per-driver stop probabilities. The
/// last vector is indexed by places regained vs the simultaneous no-stop
/// baseline. An uncovered slot always keeps its original order.
#[pyfunction]
pub(crate) fn rejoin_projection(
    baseline: u8,
    candidates: u32,
    prices: Vec<(u8, u8)>,
) -> PyResult<Projection> {
    if !(1..=24).contains(&baseline)
        || candidates >= (1 << 24)
        || candidates.count_ones() >= u32::from(baseline)
    {
        return Err(PyValueError::new_err("inconsistent rejoin field"));
    }
    let mut available = candidates;
    let mut mass = vec![1.0];
    for (slot, pct) in prices {
        if slot >= 24 || available & (1 << slot) == 0 || pct > 100 {
            return Err(PyValueError::new_err("invalid or repeated rejoin price"));
        }
        available &= !(1 << slot);
        let p = f64::from(pct) / 100.;
        mass.push(0.);
        for i in (1..mass.len()).rev() {
            mass[i] = mass[i] * (1. - p) + mass[i - 1] * p;
        }
        mass[0] *= 1. - p;
    }
    let mean = f64::from(baseline)
        - mass
            .iter()
            .enumerate()
            .map(|(i, m)| i as f64 * m)
            .sum::<f64>();
    let quantile = |q: f64| {
        let mut cumulative = 0.;
        for (i, m) in mass.iter().enumerate() {
            cumulative += m;
            // At an exact tie keep the less optimistic number of gains.
            if cumulative + 1e-12 >= q {
                return baseline - i as u8;
            }
        }
        1
    };
    Ok((quantile(0.5), mean, (quantile(0.9), quantile(0.1)), mass))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn independent_stop_probabilities_and_conservative_ties() {
        let (rank, mean, range, mass) =
            rejoin_projection(5, 0b111, vec![(0, 25), (1, 50)]).unwrap();
        assert_eq!((rank, mean, range), (4, 4.25, (3, 5)));
        assert_eq!(mass, [0.375, 0.5, 0.125]);
        assert_eq!(rejoin_projection(5, 1, vec![(0, 50)]).unwrap().0, 5);
        assert_eq!(rejoin_projection(5, 1, vec![]).unwrap().0, 5);
        assert_eq!(rejoin_projection(1, 0, vec![]).unwrap().0, 1);
        let maximal =
            rejoin_projection(24, (1 << 24) - 2, (1..24).map(|slot| (slot, 100)).collect())
                .unwrap();
        assert_eq!(maximal.0, 1);
        assert_eq!(maximal.3[23], 1.);
    }

    #[test]
    fn same_lap_behind_only_and_unpaid_loss_only() {
        let mut me = [0; 57];
        me[32] = 3;
        me[33] = 11;
        let mut r = me;
        r[32] = 4;
        assert!(reversible(&me, &r, 2000, 22000, 20000));
        assert!(!reversible(&me, &r, 2000, 27000, 20000));
        r[38] = 5;
        assert!(!reversible(&me, &r, 2000, 27000, 20000));
        r[51] = 1;
        assert!(reversible(&me, &r, 2000, 27000, 20000));
        for (field, value) in [
            (32, 2),
            (33, 10),
            (33, 12),
            (34, 1),
            (34, 2),
            (44, 2),
            (46, 1),
        ] {
            let mut other = r;
            other[field] = value;
            assert!(!reversible(&me, &other, 3000, 22000, 20000));
        }
    }
}
