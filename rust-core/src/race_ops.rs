use pyo3::prelude::*;

#[derive(FromPyObject)]
#[pyo3(from_item_all)]
pub struct RaceState {
    flag: String,
    grid: bool,
    position: u8,
    left: u8,
    fuel: Option<f64>,
    energy: Option<f64>,
    ahead: Option<u32>,
    behind: Option<u32>,
    pit_ms: u32,
    penalties: (u8, u8, u8),
    wing: Option<(u8, i64, i64)>, // Damage %, observed slowdown, extra repair ms
    restart_tyre: Option<String>,
    teammate_tyre: Option<String>,
    restart: bool,
}

/// Advisory driving and race-control calls never modify a tyre schedule.
#[pyfunction]
pub fn race_operations(state: RaceState) -> Vec<(&'static str, String)> {
    let mut notes = Vec::new();
    if state.flag == "RED" {
        let tyre = state.restart_tyre.map_or(String::new(), |t| {
            format!(" Prepare {t} for the observed conditions if a change is permitted.")
        });
        notes.push((
            "red_flag",
            format!("Race suspended. Recheck track conditions before the restart.{tyre}"),
        ));
        return notes;
    }
    if state.grid {
        if let Some(t) = state.teammate_tyre {
            notes.push(("split_start",format!("Teammate starts on {t}. An alternate start compound splits the team's pit windows.")));
        }
        return notes;
    }
    let (seconds, drive, stop) = state.penalties;
    if drive > 0 || stop > 0 {
        notes.push((
            "serve_penalty",
            format!(
                "{} pending. Use a separate penalty visit when permitted.",
                if drive > 0 {
                    "Drive-through"
                } else {
                    "Stop-go"
                }
            ),
        ));
        return notes;
    }
    if seconds > 0
        && state
            .behind
            .is_some_and(|ms| ms <= u32::from(seconds) * 1000)
    {
        notes.push((
            "penalty_gap",
            format!(
                "Build more than {seconds} seconds to the car behind to cover our time penalty."
            ),
        ));
    }
    if state.fuel.is_some_and(|v| v < -0.15) {
        notes.push((
            "save_fuel",
            format!(
                "Fuel projection is {:.1} laps short. Lift and coast before the braking zones.",
                -state.fuel.unwrap()
            ),
        ));
    }
    if let Some((damage, slowdown, extra)) = state.wing {
        if damage > 0 && extra > 0 && slowdown > 0 && i64::from(state.left) * slowdown > extra {
            notes.push(("wing_service",format!("Front wing damage {damage}%. At the next planned stop a repair adds {:.1}s. Recent pace loss is {:.1}s per lap; damage may explain part of it.",extra as f64/1000.,slowdown as f64/1000.)));
        }
    }
    if state.flag != "TRACK CLEAR" {
        return notes;
    }
    if state.restart {
        notes.push((
            "restart",
            "Green after neutralisation. Rebuild tyre temperature and watch the car behind.".into(),
        ));
    }
    if state.energy.is_some_and(|mj| mj >= 2.) && state.ahead.is_some_and(|ms| ms <= 1000) {
        notes.push(("deploy_attack","Within a second of the car ahead with energy in reserve. Deploy on the passing straight.".into()));
    } else if state.energy.is_some_and(|mj| mj >= 2.) && state.behind.is_some_and(|ms| ms <= 1000) {
        notes.push((
            "deploy_defend",
            "Car behind within a second. Use available energy to defend on exit.".into(),
        ));
    } else if state.energy.is_some_and(|mj| mj < 0.5) && state.behind.is_some_and(|ms| ms > 2000) {
        notes.push((
            "recover_energy",
            "Low battery with a gap behind. Recover energy before the next attack.".into(),
        ));
    }
    if state.position == 1 && state.behind.is_some_and(|ms| ms > state.pit_ms + 1000) {
        notes.push(("free_stop","The measured gap to second covers the estimated pit loss. A stop could retain the lead.".into()));
    }
    notes
}
