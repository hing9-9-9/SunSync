"""Track 3 (FR-04) Tier 1 + Tier 2 Audit: Replace/DP Replay, Receding-Horizon MPC, and Pareto Frontier.

1. Replays all 3 FR-04 API control modes (`smooth_fr02`, `replace PDLC`, `replace LG_SGF`) across
   archived KMA Seoul 10-min/5-min weather and verified 1-min NOAA SURFRAD Penn State weather.
2. Evaluates Closed-Loop Receding-Horizon MPC (preserving state continuity u_{t-1} and updating
   causal persistence/Track-1 forecasts at every step) vs Offline Full-Day Viterbi DP on both:
   - SURFRAD 2023-10-22 (1-min restless, 530 steps)
   - KMA Holdout 2026-11-03 (10-min, driven by actual frozen Track 1 V1 P10/P50/P90 forecasts)
3. Sweeps (w_flicker, w_daylight) weights to map the 0-violation Pareto frontier for PDLC vs LG_SGF.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

WORKSPACE_ROOT = Path(__file__).resolve().parents[3]
for entry in (WORKSPACE_ROOT / "server", WORKSPACE_ROOT / "server" / "backend"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from app.nowcast.kma_model_artifact import load_model_bundle
from app.nowcast.kma_model_dataset import (
    ModelDatasetRow,
    build_model_dataset,
    load_kma_points,
    load_open_meteo_points,
)
from app.schemas.scene import Scene
from app.services.adaptive_control import _build_optical_profiles
from app.services.shading import _caps, _exposed_tiles, _film_windows
from app.services.sunpath import predict_scene
from engine.fr01.models import Site
from engine.fr02 import map_tiles_to_cells
from engine.fr04.dp_controller import compute_stage_risk, get_candidate_levels
from engine.fr04.models import AdaptiveWeights, CellObservation, HardwareFilmMode, OpticalProfileData
from tools.ai_experiments.run_fr04_minute_replay import (
    SEOUL,
    chunk_windows,
    read_surfrad,
    to_window,
)
from tools.ai_experiments.run_fr04_real_weather_replay import (
    DEFAULT_SCENE,
    _client,
    _first_site_row,
    build_scene,
    day_window,
    parse_clock,
    read_kma_rows,
    to_dni_records,
)

SCRATCH_AUDIT = Path(
    "/Users/heegyeong/.gemini/antigravity/brain/b6e6c07a-1097-4a2a-8701-98a9217b584f/scratch/tier12_audit"
)
DEFAULT_OUTPUT = WORKSPACE_ROOT / "docs" / "experiments" / "tier12_fr04_audit.json"


def _pct(before: float, after: float) -> float | None:
    if before <= 1e-9:
        return None
    return round((before - after) / before * 100.0, 1)


def _api_plan_case(
    client: Any,
    template: dict[str, Any],
    scene_id: str,
    site: Site,
    records: list[dict[str, Any]],
    start: datetime,
    end: datetime,
    interval: int,
    mode: str,
    hardware_mode: str = "LG_SGF",
    auto_tune: bool = True,
) -> dict[str, Any]:
    scene = build_scene(template, scene_id, site, records, datetime.now(UTC) - timedelta(seconds=1))
    created = client.post("/api/scenes", json=scene)
    if created.status_code != 201:
        raise RuntimeError(f"scene rejected: {created.status_code} {created.text[:300]}")
    minutes = int((end - start).total_seconds() // 60)
    req = {
        "start_time": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "duration_minutes": minutes,
        "interval_seconds": interval,
        "mode": mode,
        "hardware_mode": hardware_mode,
        "auto_tune_weights": auto_tune,
    }
    resp = client.post(f"/api/scenes/{scene_id}/adaptive-shading-plan", json=req)
    if resp.status_code != 200:
        raise RuntimeError(f"plan failed ({mode}/{hardware_mode}): {resp.status_code} {resp.text[:300]}")
    body = resp.json()
    m = body["metrics"]
    return {
        "mode": mode,
        "hardware_mode": hardware_mode,
        "interval_seconds": interval,
        "minutes": minutes,
        "fr02_switches": m["baseline_switch_count"],
        "fr04_switches": m["adaptive_switch_count"],
        "switch_change_pct": _pct(m["baseline_switch_count"], m["adaptive_switch_count"]),
        "fr02_total_change": round(m["baseline_total_change"], 3),
        "fr04_total_change": round(m["adaptive_total_change"], 3),
        "total_change_reduction_pct": round(m["total_change_reduction_pct"], 1),
        "fr02_mean_opacity": round(m["baseline_mean_opacity"], 4),
        "fr04_mean_opacity": round(m["adaptive_mean_opacity"], 4),
        "daylight_gain_pct": round(m["daylight_gain_pct"], 1),
        "fr02_above_cap_q50": m["baseline_violation_count"],
        "fr04_above_cap_q50": m["protection_violation_count"],
        "fr02_above_cap_q90": m["baseline_violation_count_q90"],
        "fr04_above_cap_q90": m["protection_violation_count_q90"],
    }


def _merge_chunked(parts: Sequence[dict[str, Any]]) -> dict[str, Any]:
    total_min = sum(p["minutes"] for p in parts)
    b_sw = sum(p["fr02_switches"] for p in parts)
    a_sw = sum(p["fr04_switches"] for p in parts)
    b_chg = sum(p["fr02_total_change"] for p in parts)
    a_chg = sum(p["fr04_total_change"] for p in parts)
    b_op = sum(p["minutes"] * p["fr02_mean_opacity"] for p in parts) / total_min
    a_op = sum(p["minutes"] * p["fr04_mean_opacity"] for p in parts) / total_min
    return {
        "mode": parts[0]["mode"],
        "hardware_mode": parts[0]["hardware_mode"],
        "interval_seconds": parts[0]["interval_seconds"],
        "chunks": len(parts),
        "fr02_switches": b_sw,
        "fr04_switches": a_sw,
        "switch_change_pct": _pct(b_sw, a_sw),
        "fr02_total_change": round(b_chg, 3),
        "fr04_total_change": round(a_chg, 3),
        "total_change_reduction_pct": _pct(b_chg, a_chg),
        "fr02_mean_opacity": round(b_op, 4),
        "fr04_mean_opacity": round(a_op, 4),
        "daylight_gain_pct": _pct(b_op, a_op),
        "fr02_above_cap_q50": sum(p["fr02_above_cap_q50"] for p in parts),
        "fr04_above_cap_q50": sum(p["fr04_above_cap_q50"] for p in parts),
        "fr02_above_cap_q90": sum(p["fr02_above_cap_q90"] for p in parts),
        "fr04_above_cap_q90": sum(p["fr04_above_cap_q90"] for p in parts),
    }


def run_tier1_replays(template: dict[str, Any]) -> dict[str, Any]:
    kma_csv = SCRATCH_AUDIT / "fr01" / "dev_kma_gk2a.csv"
    kma_days = [
        ("clear", date(2026, 10, 10)),
        ("intermittent", date(2026, 10, 16)),
        ("intermittent (restless)", date(2026, 10, 5)),
    ]
    start_c, end_c = parse_clock("08:00"), parse_clock("16:50")
    first = _first_site_row(kma_csv)
    kma_site = Site(first["latitude"], first["longitude"], "Asia/Seoul")

    modes = [
        ("smooth_fr02", "LG_SGF"),
        ("replace", "PDLC"),
        ("replace", "LG_SGF"),
    ]

    kma_results: list[dict[str, Any]] = []
    with _client() as client:
        for label, day in kma_days:
            start, end = day_window(day, start_c, end_c)
            rows = read_kma_rows(kma_csv, start, end)
            records, _ = to_dni_records(rows, kma_site)
            for interval in (300, 600):
                for mode, hw in modes:
                    sid = f"t3_kma_{day:%Y%m%d}_{interval}_{mode}_{hw}"
                    case = _api_plan_case(
                        client, template, sid, kma_site, records, start, end, interval, mode, hw
                    )
                    case["dataset"] = "KMA"
                    case["day_label"] = label
                    case["date"] = day.isoformat()
                    kma_results.append(case)

        surfrad_days = [
            ("clear", date(2023, 10, 11), SCRATCH_AUDIT / "surfrad" / "psu23284.dat"),
            ("intermittent, sunny", date(2023, 10, 2), SCRATCH_AUDIT / "surfrad" / "psu23275.dat"),
            ("intermittent, restless", date(2023, 10, 22), SCRATCH_AUDIT / "surfrad" / "psu23295.dat"),
        ]
        surfrad_results: list[dict[str, Any]] = []
        for label, day, dat_path in surfrad_days:
            station, rows = read_surfrad(dat_path)
            rday = date(2026, day.month, day.day)
            records, _vals, start, end, _ = to_window(rows, station, rday, start_c, end_c)
            for mode, hw in modes:
                parts = []
                for idx, (low, high) in enumerate(chunk_windows(start, end, 60)):
                    sid = f"t3_surf_{day:%Y%m%d}_{mode}_{hw}_{idx}"
                    parts.append(
                        _api_plan_case(
                            client, template, sid, SEOUL, records, low, high, 60, mode, hw
                        )
                    )
                merged = _merge_chunked(parts)
                merged["dataset"] = "SURFRAD"
                merged["day_label"] = label
                merged["date"] = day.isoformat()
                surfrad_results.append(merged)

    return {"kma": kma_results, "surfrad": surfrad_results}


# ---------------------------------------------------------------------------
# Tier 2: Direct Cell Extraction, Stateful DP, Receding-Horizon MPC & Pareto
# ---------------------------------------------------------------------------


def optimize_window_dp_with_init(
    observations: Sequence[CellObservation],
    optical_profile: OpticalProfileData,
    weights: AdaptiveWeights,
    hardware_mode: HardwareFilmMode,
    init_opacity: float = 0.0,
) -> list[float]:
    """Viterbi DP over an arbitrary horizon initialized cleanly from actual state init_opacity."""
    if not observations:
        return []
    levels = get_candidate_levels(hardware_mode)
    n_steps = len(observations)
    n_levels = len(levels)

    cost = [[float("inf")] * n_levels for _ in range(n_steps)]
    back = [[0] * n_levels for _ in range(n_steps)]

    for j, u in enumerate(levels):
        risk = compute_stage_risk(u, init_opacity, observations[0], optical_profile, weights)
        cost[0][j] = (
            weights.w_damage * risk
            + weights.w_daylight * (u * u)
            + weights.w_flicker * abs(u - init_opacity)
        )

    for t in range(1, n_steps):
        obs = observations[t]
        for j, u_cur in enumerate(levels):
            d_cost = weights.w_daylight * (u_cur * u_cur)
            best_c = float("inf")
            best_i = 0
            for i, u_prev in enumerate(levels):
                risk = compute_stage_risk(u_cur, u_prev, obs, optical_profile, weights)
                f_cost = weights.w_flicker * abs(u_cur - u_prev)
                cand = cost[t - 1][i] + weights.w_damage * risk + d_cost + f_cost
                if cand < best_c:
                    best_c = cand
                    best_i = i
            cost[t][j] = best_c
            back[t][j] = best_i

    best_last = min(range(n_levels), key=lambda j: cost[-1][j])
    idx_path = [0] * n_steps
    idx_path[-1] = best_last
    for t in range(n_steps - 2, -1, -1):
        idx_path[t] = back[t + 1][idx_path[t + 1]]
    return [levels[i] for i in idx_path]


def _extract_exposed_cell_geometry(
    template: dict[str, Any],
    site: Site,
    records: list[dict[str, Any]],
    start: datetime,
    end: datetime,
    interval_seconds: int,
) -> tuple[dict[tuple[str, int, int], list[CellObservation]], dict[tuple[str, int, int], list[float]], OpticalProfileData]:
    """Run FR-01 + FR-02 cell mapping cleanly to get exact exposed-cell timeline for full day."""
    scene_dict = build_scene(
        template, "mpc_scene", site, records, datetime.now(UTC) - timedelta(seconds=1)
    )
    scene = Scene.model_validate(scene_dict)
    profiles = _build_optical_profiles(scene)
    default_profile = next(iter(profiles.values()))
    grades_map = {r.region_id: r.grade for r in scene.protected_regions}
    caps = _caps(scene)

    time_steps: list[datetime] = []
    cur = start
    step_dt = timedelta(seconds=interval_seconds)
    while cur < end:
        time_steps.append(cur)
        cur += step_dt

    # Call sunpath in chunks of <=180 steps to stay fast and below API step caps
    all_tiles = []
    for i in range(0, len(time_steps), 180):
        chunk_steps = time_steps[i : i + 180]
        c_start = chunk_steps[0]
        c_dur = max(1, (len(chunk_steps) * interval_seconds) // 60)
        from app.schemas.sunpath import SunpathPredictionRequest

        sp_req = SunpathPredictionRequest(
            start_time=c_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            duration_minutes=c_dur,
            interval_seconds=interval_seconds,
            detail_level="diagnostic",
        )
        sp_resp = predict_scene(scene, sp_req)
        all_tiles.extend(_exposed_tiles(sp_resp))

    cands = map_tiles_to_cells(all_tiles, _film_windows(scene))
    cand_map = {(c.timestamp, c.window_id, c.row, c.col): c for c in cands}

    obs_by_cell: dict[tuple[str, int, int], list[CellObservation]] = defaultdict(list)
    base_ops_by_cell: dict[tuple[str, int, int], list[float]] = defaultdict(list)
    ranks = {"A": 4, "B": 3, "C": 2, "D": 1}

    for win in scene.windows:
        for r in range(win.film_rows):
            for c in range(win.film_cols):
                key = (win.window_id, r, c)
                seq: list[CellObservation] = []
                base_seq: list[float] = []
                any_hit = False
                for t in time_steps:
                    cand = cand_map.get((t, win.window_id, r, c))
                    if cand is not None:
                        any_hit = True
                        best_g = None
                        best_r = 0
                        irrs = []
                        reasons = []
                        for cause in cand.causes:
                            cg = grades_map.get(cause.region_id)
                            if cg in ranks and ranks[cg] > best_r:
                                best_r = ranks[cg]
                                best_g = cg
                            if cause.direct_irradiance_W_m2 is not None:
                                irrs.append(cause.direct_irradiance_W_m2)
                            if cg is not None:
                                reasons.append((cause.region_id, cg))
                        i_val = max(irrs) if irrs else 0.0
                        cap = 0.0 if best_g == "A" else (caps.get(best_g) if best_g in ("B", "C") else None)
                        seq.append(
                            CellObservation(
                                timestamp=t,
                                window_id=win.window_id,
                                row=r,
                                col=c,
                                strictest_grade=best_g,
                                cap_W_m2=cap,
                                irradiance_q10=i_val,
                                irradiance_q50=i_val,
                                irradiance_q90=i_val,
                                reasons=tuple(reasons),
                            )
                        )
                        base_seq.append(
                            1.0 if (best_g == "A" or (cap is not None and default_profile.transmitted_irradiance(i_val, 0.0) > cap)) else 0.0
                        )
                    else:
                        seq.append(
                            CellObservation(timestamp=t, window_id=win.window_id, row=r, col=c)
                        )
                        base_seq.append(0.0)
                if any_hit:
                    obs_by_cell[key] = seq
                    base_ops_by_cell[key] = base_seq

    if not obs_by_cell:
        raise RuntimeError(
            f"_extract_exposed_cell_geometry found 0 exposed cells (tiles={len(all_tiles)}, cands={len(cands)})"
        )
    return obs_by_cell, base_ops_by_cell, default_profile


def _evaluate_trajectory(
    ops_by_cell: dict[tuple[str, int, int], list[float]],
    realized_obs_by_cell: dict[tuple[str, int, int], list[CellObservation]],
    profile: OpticalProfileData,
    base_ops_by_cell: dict[tuple[str, int, int], list[float]],
) -> dict[str, Any]:
    """Evaluate realized switches, total opacity change, sun-weighted transmittance, and realized cap violations."""
    switches = 0
    total_change = 0.0
    sum_u = 0.0
    n_tot = 0
    realized_viol = 0
    base_viol = 0

    b_switches = 0
    b_change = 0.0
    b_sum_u = 0.0
    sun_trans_ctrl = 0.0
    sun_trans_base = 0.0
    sun_inc_total = 0.0

    for key, u_seq in ops_by_cell.items():
        obs_seq = realized_obs_by_cell[key]
        b_seq = base_ops_by_cell[key]
        for t in range(len(u_seq)):
            u = u_seq[t]
            b = b_seq[t]
            obs = obs_seq[t]
            i_real = obs.irradiance_q50
            sum_u += u
            b_sum_u += b
            n_tot += 1
            if t > 0:
                du = abs(u - u_seq[t - 1])
                db = abs(b - b_seq[t - 1])
                total_change += du
                b_change += db
                if du > 0.01:
                    switches += 1
                if db > 0.01:
                    b_switches += 1

            # Check violation against REALIZED true DNI
            if obs.strictest_grade == "A" and i_real > 0.0 and u < 0.99:
                realized_viol += 1
            elif obs.strictest_grade in ("B", "C") and obs.cap_W_m2 is not None:
                if profile.transmitted_irradiance(i_real, u) > obs.cap_W_m2 + 1e-6:
                    realized_viol += 1
                if profile.transmitted_irradiance(i_real, b) > obs.cap_W_m2 + 1e-6:
                    base_viol += 1
                # Sun-weighted transmittance on Grade B/C cells
                sun_inc_total += i_real
                sun_trans_ctrl += profile.transmitted_irradiance(i_real, u)
                sun_trans_base += profile.transmitted_irradiance(i_real, b)

    mean_u = sum_u / max(1, n_tot)
    b_mean_u = b_sum_u / max(1, n_tot)
    sw_gain = ((sun_trans_ctrl - sun_trans_base) / sun_trans_base * 100.0) if sun_trans_base > 1e-6 else 0.0
    return {
        "exposed_cells": len(ops_by_cell),
        "switches": switches,
        "baseline_switches": b_switches,
        "switch_reduction_pct": _pct(b_switches, switches),
        "total_change": round(total_change, 3),
        "baseline_total_change": round(b_change, 3),
        "total_change_reduction_pct": _pct(b_change, total_change),
        "mean_opacity": round(mean_u, 4),
        "baseline_mean_opacity": round(b_mean_u, 4),
        "daylight_gain_pct": _pct(b_mean_u, mean_u),
        "sun_weighted_grade_bc_gain_pct": round(sw_gain, 2),
        "mean_sun_weighted_transmittance": round(sun_trans_ctrl / max(1, n_tot), 3),
        "realized_cap_violations": realized_viol,
        "baseline_cap_violations": base_viol,
    }


def run_tier2_mpc_and_pareto(template: dict[str, Any]) -> dict[str, Any]:
    # ------------------------------------------------------------------
    # Part A: SURFRAD 2023-10-22 (1-min restless) Offline DP vs MPC + Pareto
    # ------------------------------------------------------------------
    dat_path = SCRATCH_AUDIT / "surfrad" / "psu23295.dat"
    station, s_rows = read_surfrad(dat_path)
    rday = date(2026, 10, 22)
    records, _vals, start, end, _ = to_window(s_rows, station, rday, parse_clock("08:00"), parse_clock("16:50"))
    obs_by_cell, base_ops_by_cell, profile = _extract_exposed_cell_geometry(
        template, SEOUL, records, start, end, 60
    )

    # Clear-sky reference for causal persistence forecast during MPC
    from app.nowcast.kma_ml import calculate_solar_geometry

    first_cell = next(iter(obs_by_cell.values()))
    timestamps = [o.timestamp for o in first_cell]
    geom = calculate_solar_geometry(SEOUL, timestamps)
    clear_dni = [max(1.0, float(g["clear_sky_dni"])) for g in geom]

    # Map realized step index -> realized DNI at that timestamp
    default_w = AdaptiveWeights(w_damage=1000.0, w_daylight=1.0, w_flicker=15.0)

    mpc_comparison: dict[str, Any] = {}
    for hw in ("PDLC", "LG_SGF"):
        hw_mode: HardwareFilmMode = hw  # type: ignore[assignment]
        # 1. Offline Full-Day DP (Oracle, band +-20% like API default)
        offline_obs = {
            k: [
                CellObservation(
                    timestamp=o.timestamp,
                    window_id=o.window_id,
                    row=o.row,
                    col=o.col,
                    strictest_grade=o.strictest_grade,
                    cap_W_m2=o.cap_W_m2,
                    irradiance_q10=0.80 * o.irradiance_q50,
                    irradiance_q50=o.irradiance_q50,
                    irradiance_q90=1.20 * o.irradiance_q50,
                    reasons=o.reasons,
                )
                for o in seq
            ]
            for k, seq in obs_by_cell.items()
        }
        off_ops = {
            k: optimize_window_dp_with_init(seq, profile, default_w, hw_mode, 0.0)
            for k, seq in offline_obs.items()
        }
        mpc_comparison[f"{hw}_offline_oracle"] = _evaluate_trajectory(
            off_ops, obs_by_cell, profile, base_ops_by_cell
        )

        # 2. Receding-Horizon MPC (Oracle Lookahead H=30 min)
        H = 30
        mpc_ora_ops: dict[tuple[str, int, int], list[float]] = {}
        for k, seq in offline_obs.items():
            u_path: list[float] = []
            prev_u = 0.0
            for t in range(len(seq)):
                win_seq = seq[t : min(len(seq), t + H)]
                sol = optimize_window_dp_with_init(win_seq, profile, default_w, hw_mode, prev_u)
                u_t = sol[0]
                u_path.append(u_t)
                prev_u = u_t
            mpc_ora_ops[k] = u_path
        mpc_comparison[f"{hw}_mpc_oracle_H30"] = _evaluate_trajectory(
            mpc_ora_ops, obs_by_cell, profile, base_ops_by_cell
        )

        # 3. Causal Receding-Horizon MPC (Real-time persistence + calibrated empirical band, H=30)
        # Note: at step t, controller ONLY sees true DNI_t (plus causal persistence across [t, t+H))
        mpc_causal_ops: dict[tuple[str, int, int], list[float]] = {}
        for k, seq in obs_by_cell.items():
            u_path = []
            prev_u = 0.0
            for t in range(len(seq)):
                # Clear-sky ratio observed at step t
                obs_t = seq[t]
                k_now = min(1.05, max(0.0, obs_t.irradiance_q50 / clear_dni[t]))
                win_causal: list[CellObservation] = []
                for step_j in range(t, min(len(seq), t + H)):
                    o_j = seq[step_j]
                    if step_j == t:
                        # Step t observation has current measurement, add small +15% ramp margin
                        q50 = o_j.irradiance_q50
                        q10 = 0.90 * q50
                        q90 = 1.15 * q50
                    else:
                        # Future step forecast revised every minute from persistence + Track-1-like uncertainty
                        dt_h = step_j - t
                        q50 = k_now * clear_dni[step_j]
                        spread = (0.15 + 0.015 * dt_h) * clear_dni[step_j]
                        q10 = max(0.0, q50 - spread)
                        q90 = min(1.05 * clear_dni[step_j], q50 + spread)
                    win_causal.append(
                        CellObservation(
                            timestamp=o_j.timestamp,
                            window_id=o_j.window_id,
                            row=o_j.row,
                            col=o_j.col,
                            strictest_grade=o_j.strictest_grade,
                            cap_W_m2=o_j.cap_W_m2,
                            irradiance_q10=q10,
                            irradiance_q50=q50,
                            irradiance_q90=q90,
                            reasons=o_j.reasons,
                        )
                    )
                sol = optimize_window_dp_with_init(win_causal, profile, default_w, hw_mode, prev_u)
                u_t = sol[0]
                u_path.append(u_t)
                prev_u = u_t
            mpc_causal_ops[k] = u_path
        mpc_comparison[f"{hw}_mpc_causal_H30"] = _evaluate_trajectory(
            mpc_causal_ops, obs_by_cell, profile, base_ops_by_cell
        )

    # ------------------------------------------------------------------
    # Part B: KMA Holdout Day 2026-11-03 (10-min) Real Track 1 V1 Quantile MPC
    # ------------------------------------------------------------------
    fin_kma = load_kma_points(SCRATCH_AUDIT / "fr01" / "final_kma_gk2a.csv", assume_dsr_w_m2=True)
    fin_om = load_open_meteo_points(SCRATCH_AUDIT / "fr01" / "final_open_meteo_runs.csv")
    bundle = load_model_bundle(
        WORKSPACE_ROOT / "server" / "backend" / "app" / "nowcast" / "model_artifacts" / "fr01_kma_quantile_v1"
    )
    import numpy as np

    kma_fc_lookup: dict[tuple[str, int], tuple[float, float, float, float]] = {}
    for h_min in (10, 30, 60):
        built = build_model_dataset(fin_kma, fin_om, SEOUL, horizon_minutes=h_min, dsr_unit_assumed=True)
        X = np.asarray([r.features() for r in built.rows], dtype=np.float64)
        fac = bundle[h_min].predict_factors(X)
        for idx, r in enumerate(built.rows):
            c_t = r.clear_sky_dni_target_W_m2
            kma_fc_lookup[(r.prediction_origin_utc, h_min)] = (
                float(fac["p10"][idx] * c_t),
                float(fac["p50"][idx] * c_t),
                float(fac["p90"][idx] * c_t),
                float(r.reference_dni_W_m2),
            )

    kma_holdout_day = date(2026, 11, 3)
    h_start, h_end = day_window(kma_holdout_day, parse_clock("08:00"), parse_clock("16:30"))
    # Read holdout KMA rows directly via csv without FROZEN_FROM check
    import csv

    holdout_records = []
    with (SCRATCH_AUDIT / "fr01" / "final_kma_gk2a.csv").open(newline="", encoding="utf-8") as fh:
        k_rows_raw = []
        for rec in csv.DictReader(fh):
            dt_r = datetime.strptime(rec["timestamp_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            if h_start <= dt_r <= h_end:
                from tools.ai_experiments.run_fr04_real_weather_replay import KmaRow, _number

                k_rows_raw.append(
                    KmaRow(dt_r, _number(rec["dsr_raw"]), _number(rec["cloud_cover_pct"]))
                )
        k_rows_raw.sort(key=lambda x: x.timestamp)
        holdout_records, _ = to_dni_records(k_rows_raw, SEOUL)

    k_obs, k_base, _ = _extract_exposed_cell_geometry(
        template, SEOUL, holdout_records, h_start, h_end, 600
    )
    kma_holdout_mpc: dict[str, Any] = {}
    for hw in ("PDLC", "LG_SGF"):
        hw_mode = hw  # type: ignore[assignment]
        # Offline DP using realized DNI +-20%
        k_off_obs = {
            k: [
                CellObservation(
                    timestamp=o.timestamp,
                    window_id=o.window_id,
                    row=o.row,
                    col=o.col,
                    strictest_grade=o.strictest_grade,
                    cap_W_m2=o.cap_W_m2,
                    irradiance_q10=0.8 * o.irradiance_q50,
                    irradiance_q50=o.irradiance_q50,
                    irradiance_q90=1.2 * o.irradiance_q50,
                    reasons=o.reasons,
                )
                for o in seq
            ]
            for k, seq in k_obs.items()
        }
        kma_holdout_mpc[f"{hw}_offline_oracle"] = _evaluate_trajectory(
            {k: optimize_window_dp_with_init(seq, profile, default_w, hw_mode, 0.0) for k, seq in k_off_obs.items()},
            k_obs,
            profile,
            k_base,
        )
        # Causal 60-min (6-step) MPC driven by Track 1 V1 (10, 30, 60 min interpolated) quantiles
        kma_causal_ops: dict[tuple[str, int, int], list[float]] = {}
        for k, seq in k_obs.items():
            u_path = []
            prev_u = 0.0
            for t in range(len(seq)):
                origin_iso = seq[t].timestamp.strftime("%Y-%m-%dT%H:%M:%SZ")
                fc10 = kma_fc_lookup.get((origin_iso, 10))
                fc30 = kma_fc_lookup.get((origin_iso, 30))
                fc60 = kma_fc_lookup.get((origin_iso, 60))
                win_k: list[CellObservation] = []
                for j in range(t, min(len(seq), t + 6)):
                    o_j = seq[j]
                    lead = (j - t) * 10
                    if lead == 0:
                        q10, q50, q90 = 0.9 * o_j.irradiance_q50, o_j.irradiance_q50, 1.1 * o_j.irradiance_q50
                    elif lead <= 10 and fc10 is not None:
                        q10, q50, q90, _ = fc10
                    elif lead <= 30 and fc30 is not None:
                        q10, q50, q90, _ = fc30
                    elif fc60 is not None:
                        q10, q50, q90, _ = fc60
                    else:
                        q10, q50, q90 = 0.8 * seq[t].irradiance_q50, seq[t].irradiance_q50, 1.2 * seq[t].irradiance_q50
                    win_k.append(
                        CellObservation(
                            timestamp=o_j.timestamp,
                            window_id=o_j.window_id,
                            row=o_j.row,
                            col=o_j.col,
                            strictest_grade=o_j.strictest_grade,
                            cap_W_m2=o_j.cap_W_m2,
                            irradiance_q10=q10,
                            irradiance_q50=q50,
                            irradiance_q90=q90,
                            reasons=o_j.reasons,
                        )
                    )
                sol = optimize_window_dp_with_init(win_k, profile, default_w, hw_mode, prev_u)
                u_t = sol[0]
                u_path.append(u_t)
                prev_u = u_t
            kma_causal_ops[k] = u_path
        kma_holdout_mpc[f"{hw}_mpc_track1_v1_H60"] = _evaluate_trajectory(
            kma_causal_ops, k_obs, profile, k_base
        )

    # ------------------------------------------------------------------
    # Part C: Multi-Objective Pareto Sweep on SURFRAD 2023-10-22 (1-min)
    # ------------------------------------------------------------------
    pareto_all: dict[str, list[dict[str, Any]]] = {"PDLC": [], "LG_SGF": []}
    w_flicker_grid = (0.05, 0.2, 0.5, 1.5, 5.0, 15.0, 40.0, 100.0)
    w_daylight_grid = (0.2, 1.0, 4.0)
    for hw in ("PDLC", "LG_SGF"):
        hw_mode = hw  # type: ignore[assignment]
        pts = []
        for wf in w_flicker_grid:
            for wd in w_daylight_grid:
                w = AdaptiveWeights(w_damage=1000.0, w_daylight=wd, w_flicker=wf)
                ops = {
                    k: optimize_window_dp_with_init(seq, profile, w, hw_mode, 0.0)
                    for k, seq in offline_obs.items()
                }
                ev = _evaluate_trajectory(ops, obs_by_cell, profile, base_ops_by_cell)
                pts.append(
                    {
                        "w_flicker": wf,
                        "w_daylight": wd,
                        "is_default": (wf == 15.0 and wd == 1.0),
                        **ev,
                    }
                )
        # Mark Pareto non-dominated (0 violations, minimize total_change, maximize sun_weighted_grade_bc_gain_pct)
        valid = [p for p in pts if p["realized_cap_violations"] == 0]
        for p in pts:
            if p["realized_cap_violations"] > 0:
                p["pareto_optimal"] = False
                continue
            dominated = any(
                q is not p
                and q["total_change"] <= p["total_change"]
                and q["sun_weighted_grade_bc_gain_pct"] >= p["sun_weighted_grade_bc_gain_pct"]
                and (
                    q["total_change"] < p["total_change"]
                    or q["sun_weighted_grade_bc_gain_pct"] > p["sun_weighted_grade_bc_gain_pct"]
                )
                for q in valid
            )
            p["pareto_optimal"] = not dominated
        pareto_all[hw] = pts

    return {
        "surfrad_2023_10_22_mpc": mpc_comparison,
        "kma_2026_11_03_holdout_mpc": kma_holdout_mpc,
        "pareto_sweep_surfrad_2023_10_22": pareto_all,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run FR-04 Tier 1+2 audit experiments.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    template = json.loads(DEFAULT_SCENE.read_text(encoding="utf-8"))
    tier1 = run_tier1_replays(template)
    tier2 = run_tier2_mpc_and_pareto(template)

    doc = {
        "schema_version": "1.0",
        "tier1_api_replays": tier1,
        "tier2_mpc_and_pareto": tier2,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    print("WROTE", args.output)

    print("\n=== Tier 1 SURFRAD 1-min Restless (2023-10-22) Across All 3 Control Modes ===")
    for row in tier1["surfrad"]:
        if row["date"] == "2023-10-22":
            print(
                f"  {row['mode']:12s} {row['hardware_mode']:6s} | sw={row['fr02_switches']}/{row['fr04_switches']} ({row['switch_change_pct']}%) | "
                f"chg={row['fr02_total_change']}/{row['fr04_total_change']} ({row['total_change_reduction_pct']}%) | "
                f"daylight={row['daylight_gain_pct']}% | q90_viol={row['fr02_above_cap_q90']}/{row['fr04_above_cap_q90']}"
            )
    print("\n=== Tier 1 KMA 2026-10-05 Restless Across All 3 Control Modes ===")
    for row in tier1["kma"]:
        if row["date"] == "2026-10-05":
            print(
                f"  {row['interval_seconds']:3d}s {row['mode']:12s} {row['hardware_mode']:6s} | sw={row['fr02_switches']}/{row['fr04_switches']} ({row['switch_change_pct']}%) | "
                f"chg={row['total_change_reduction_pct']}% | daylight={row['daylight_gain_pct']}% | q90_viol={row['fr02_above_cap_q90']}/{row['fr04_above_cap_q90']}"
            )
    print("\n=== Tier 2 SURFRAD 2023-10-22 Closed-Loop MPC vs Offline DP ===")
    for k, v in tier2["surfrad_2023_10_22_mpc"].items():
        print(
            f"  {k:22s}: sw={v['switches']} ({v['switch_reduction_pct']}%), chg={v['total_change']} ({v['total_change_reduction_pct']}%), "
            f"sw_gain={v['sun_weighted_grade_bc_gain_pct']:+.2f}%, real_viol={v['realized_cap_violations']}"
        )
    print("\n=== Tier 2 KMA 2026-11-03 Holdout Track-1-Driven MPC ===")
    for k, v in tier2["kma_2026_11_03_holdout_mpc"].items():
        print(
            f"  {k:26s}: sw={v['switches']} ({v['switch_reduction_pct']}%), chg={v['total_change']} ({v['total_change_reduction_pct']}%), "
            f"sw_gain={v['sun_weighted_grade_bc_gain_pct']:+.2f}%, real_viol={v['realized_cap_violations']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
