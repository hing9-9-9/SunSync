"""Cross-Track End-to-End Error Propagation + 3D Guard-Band Simulation (Tier 1/2 Audit).

Links all three AI tracks on the physical `depthtest` room (3.30 x 4.10 x 2.50 m, rotated 180 deg
around room center so the marker wall faces South and receives direct solar rays from Seoul 37.5714 N):
  - Track 2 (Vision AI) estimated desk cuboids across 4 desk views:
      * CPU Production Stack (DA-V2 Metric Indoor Small + YOLOv8n) -> exp_post_fix/post_fix_eval.json
      * Colab Optimal GPU Stack (Depth Pro EXIF + RT-DETR-X + SAM2 mask_p1) -> exp_colab_optimal/colab_optimal_results.json
      * Ground-Truth Oracle Desk ([1.10..2.30] x [1.17..2.95] x 0.76 m)
  - Sweep horizontal 3D guard-band inflation margin_m in [0.00..0.35 m] to quantify:
      * Window Cell Recall (|C_est & C_gt| / |C_gt|)
      * Under-Shading / Missed Cell Rate (|C_gt - C_est| / |C_gt|)
      * Over-Shading Rate (|C_est - C_gt| / |C_gt| and % of 100*T window-cell-steps)
      * Window Cell IoU
  - Joint Track 2 x Track 1 x Track 3 exposure dose & violation simulation on Seoul KMA Final Holdout
    2026-11-03 (09:00-16:00 KST, 10-min steps, Grade B desk cap = 150 W/m2).
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

WORKSPACE_ROOT = Path(__file__).resolve().parents[3]
for entry in (WORKSPACE_ROOT / "server", WORKSPACE_ROOT / "server" / "backend"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from app.nowcast.kma_model_artifact import load_model_bundle
from app.nowcast.kma_model_dataset import build_model_dataset, load_kma_points, load_open_meteo_points
from app.schemas.scene import Scene
from app.schemas.sunpath import SunpathPredictionRequest
from app.services.adaptive_control import _build_optical_profiles
from app.services.shading import _exposed_tiles, _film_windows
from app.services.sunpath import predict_scene
from engine.fr01.models import Site
from engine.fr02 import map_tiles_to_cells
from engine.fr04.models import AdaptiveWeights, CellObservation, HardwareFilmMode, OpticalProfileData
from tools.ai_experiments.run_fr04_real_weather_replay import (
    DEFAULT_SCENE,
    KmaRow,
    _number,
    build_scene,
    day_window,
    parse_clock,
    to_dni_records,
)
from tools.ai_experiments.run_fr04_tier12_audit import optimize_window_dp_with_init

SCRATCH_BASE = Path(
    "/Users/heegyeong/.gemini/antigravity/brain/b6e6c07a-1097-4a2a-8701-98a9217b584f/scratch"
)
POST_FIX_JSON = SCRATCH_BASE / "depthtest" / "exp_post_fix" / "post_fix_eval.json"
COLAB_OPT_JSON = SCRATCH_BASE / "depthtest" / "exp_colab_optimal" / "colab_optimal_results.json"
FR01_AUDIT_SCRATCH = SCRATCH_BASE / "tier12_audit" / "fr01"
DEFAULT_OUTPUT = WORKSPACE_ROOT / "docs" / "experiments" / "tier12_e2e_propagation.json"

ROOM_W = 3.30
ROOM_D = 4.10
ROOM_H = 2.50
DESK_VIEWS = (
    "depthtest_distortion.jpeg",
    "depthtest_distortion_otherside.jpeg",
    "depthtest_original.jpeg",
    "depthtest_original_otherside.jpeg",
)
MARGINS_M = (0.00, 0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.35)
GRADE_B_CAP = 150.0
GRADE_C_CAP = 300.0
SEOUL = Site(37.5714, 126.9658, "Asia/Seoul")


def _rotate180_bounds(
    cx_raw: float,
    cy_raw: float,
    dx: float,
    dy: float,
    dz: float,
    margin_m: float = 0.0,
) -> tuple[float, float, float, float, float]:
    """Rotate ENU cuboid 180 deg around room center (1.65, 2.05) and apply horizontal margin."""
    cx = ROOM_W - cx_raw
    cy = ROOM_D - cy_raw
    x0 = max(0.05, cx - 0.5 * dx - margin_m)
    x1 = min(ROOM_W - 0.05, cx + 0.5 * dx + margin_m)
    y0 = max(0.05, cy - 0.5 * dy - margin_m)
    y1 = min(ROOM_D - 0.05, cy + 0.5 * dy + margin_m)
    z_top = max(0.20, min(ROOM_H - 0.05, dz))
    return (x0, x1, y0, y1, z_top)


def _extract_desk_cuboid_raw(view_entry: dict[str, Any]) -> tuple[float, float, float, float, float]:
    dm = view_entry["primary_matches"]["desk"]
    f_est = float(dm["eval"]["d_wall_front_est_m"])
    cands = [
        it
        for it in view_entry["estimated_items"]
        if abs(float(it["d_wall_front_m"]) - f_est) < 1e-3
    ]
    if not cands:
        raise RuntimeError(f"Could not match desk item for f_est={f_est}")
    it = cands[0]
    cx, cy, _ = it["base_center_enu_m"]
    dx, dy, dz = it["dimensions_m"]
    return float(cx), float(cy), float(dx), float(dy), float(dz)


def _build_south_depthtest_scene(
    template: dict[str, Any],
    scene_id: str,
    bounds: tuple[float, float, float, float, float],
    records: list[dict[str, Any]],
) -> Scene:
    x0, x1, y0, y1, zt = bounds
    base = build_scene(template, scene_id, SEOUL, records, datetime.now(UTC) - timedelta(seconds=1))
    base["observations"] = [
        o for o in base["observations"] if o["observation_id"] != "obs_aruco_floor"
    ]
    base["room"] = {
        "room_id": "room_001",
        "name": "depthtest_south_rotated",
        "floor_vertices_m": [[0.0, 0.0, 0.0], [ROOM_W, 0.0, 0.0], [ROOM_W, ROOM_D, 0.0], [0.0, ROOM_D, 0.0]],
        "height_m": ROOM_H,
        "quality": {"observation_ids": ["obs_manual_room"], "confirmed": True},
        "floor_level": 1,
    }
    base["windows"] = [
        {
            "window_id": "window_001",
            "room_id": "room_001",
            "vertices_m": [[ROOM_W, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, ROOM_H], [ROOM_W, 0.0, ROOM_H]],
            "inward_normal": [0.0, 1.0, 0.0],
            "u_axis": [-1.0, 0.0, 0.0],
            "v_axis": [0.0, 0.0, 1.0],
            "azimuth_deg_true": 180.0,
            "optical_profile_id": "optics_synthetic_scalar",
            "quality": {"observation_ids": ["obs_manual_window"], "confirmed": True},
            "initial_film_direct_transmittance": 1.0,
            "film_rows": 10,
            "film_cols": 10,
        }
    ]
    base["occluders"] = [
        {
            "occluder_id": "desk_001",
            "room_id": "room_001",
            "name": "desk",
            "kind": "cuboid",
            "type": "desk",
            "base_center_m": [0.5 * (x0 + x1), 0.5 * (y0 + y1), 0.0],
            "dimensions_m": [x1 - x0, y1 - y0, zt],
            "yaw_deg_ccw_from_east": 0.0,
            "material": "opaque",
            "quality": {"observation_ids": ["obs_manual_shelf_height"], "confirmed": True},
        }
    ]
    base["protected_regions"] = [
        {
            "region_id": "desk_top",
            "room_id": "room_001",
            "name": "desk top workspace",
            "host_occluder_id": "desk_001",
            "vertices_m": [[x0, y0, zt], [x1, y0, zt], [x1, y1, zt], [x0, y1, zt]],
            "receiving_normal": [0.0, 0.0, 1.0],
            "grade": "B",
            "policy_id": "policy_demo_001",
            "quality": {"observation_ids": ["obs_manual_regions"], "confirmed": True},
        }
    ]
    base["policy"]["grades"]["B"]["max_direct_irradiance_W_m2"] = GRADE_B_CAP
    base["policy"]["grades"]["C"]["max_direct_irradiance_W_m2"] = GRADE_C_CAP
    return Scene.model_validate(base)


def _trace_window_cells(
    scene: Scene,
    start: datetime,
    duration_minutes: int,
    interval_seconds: int,
) -> tuple[set[tuple[datetime, int, int]], dict[tuple[datetime, int, int], float]]:
    req = SunpathPredictionRequest(
        start_time=start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        duration_minutes=duration_minutes,
        interval_seconds=interval_seconds,
        detail_level="diagnostic",
    )
    sp = predict_scene(scene, req)
    tiles = _exposed_tiles(sp)
    cands = map_tiles_to_cells(tiles, _film_windows(scene))
    cell_steps: set[tuple[datetime, int, int]] = set()
    irr_by_step: dict[tuple[datetime, int, int], float] = {}
    for c in cands:
        key = (c.timestamp, c.row, c.col)
        cell_steps.add(key)
        irrs = [cause.direct_irradiance_W_m2 for cause in c.causes if cause.direct_irradiance_W_m2 is not None]
        irr_by_step[key] = max(irrs) if irrs else 0.0
    return cell_steps, irr_by_step


def _load_kma_day(day: date) -> tuple[list[dict[str, Any]], datetime, datetime]:
    csv_path = FR01_AUDIT_SCRATCH / (
        "final_kma_gk2a.csv" if day.month == 11 else "dev_kma_gk2a.csv"
    )
    start, end = day_window(day, parse_clock("09:00"), parse_clock("16:00"))
    k_rows: list[KmaRow] = []
    with csv_path.open(newline="", encoding="utf-8") as fh:
        for rec in csv.DictReader(fh):
            dt_r = datetime.strptime(rec["timestamp_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            if start <= dt_r <= end:
                k_rows.append(KmaRow(dt_r, _number(rec["dsr_raw"]), _number(rec["cloud_cover_pct"])))
    k_rows.sort(key=lambda r: r.timestamp)
    records, _ = to_dni_records(k_rows, SEOUL)
    return records, start, end


def _compare_cell_sets(gt_set: set[tuple[datetime, int, int]], est_set: set[tuple[datetime, int, int]], total_slots: int) -> dict[str, float]:
    inter = len(gt_set & est_set)
    missed = len(gt_set - est_set)
    over = len(est_set - gt_set)
    union = len(gt_set | est_set)
    n_gt = max(1, len(gt_set))
    return {
        "gt_cell_steps": len(gt_set),
        "est_cell_steps": len(est_set),
        "intersection": inter,
        "missed_cell_steps": missed,
        "over_cell_steps": over,
        "recall_pct": round(100.0 * inter / n_gt, 2),
        "missed_rate_pct": round(100.0 * missed / n_gt, 2),
        "over_shading_rel_gt_pct": round(100.0 * over / n_gt, 2),
        "over_shading_of_window_pct": round(100.0 * over / max(1, total_slots), 2),
        "cell_iou_pct": round(100.0 * inter / max(1, union), 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Cross-Track E2E Error Propagation & Guard-Band Simulation")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    template = json.loads(DEFAULT_SCENE.read_text(encoding="utf-8"))
    post_fix = json.loads(POST_FIX_JSON.read_text(encoding="utf-8"))["per_image_end_to_end"]
    colab_raw = json.loads(COLAB_OPT_JSON.read_text(encoding="utf-8"))
    colab_win = colab_raw["per_combination_per_image"][colab_raw["winning_optimal_gpu_stack_id"]]

    # Ground-truth desk from scratch/depthtest/gt_spec.json rotated 180 deg around (1.65, 2.05)
    # raw GT: x in [1.0, 2.2] -> cx=1.60, dx=1.20; y in [1.15, 2.93] -> cy=2.04, dy=1.78, dz=0.76
    gt_bounds = _rotate180_bounds(1.60, 2.04, 1.20, 1.78, 0.76, margin_m=0.0)

    # Clear-sky high-irradiance reference on Seoul 2026-10-05 (09:00-16:00 KST) for pure geometry propagation
    kma_oct05_records, start_oct05, end_oct05 = _load_kma_day(date(2026, 10, 5))
    dur_min = int((end_oct05 - start_oct05).total_seconds() // 60)
    n_steps = dur_min // 10 + 1
    total_slots = 100 * n_steps

    gt_scene_oct05 = _build_south_depthtest_scene(template, "gt_oct05", gt_bounds, kma_oct05_records)
    gt_cells_oct05, _ = _trace_window_cells(gt_scene_oct05, start_oct05, dur_min, 600)
    if not gt_cells_oct05:
        raise RuntimeError("GT South-rotated desk returned 0 exposed window cells on 2026-10-05!")

    # Guard-band sweep per stack across 4 desk views
    stacks = {
        "cpu_prod_dav2_yolov8n": post_fix,
        "gpu_optimal_depthpro_rtdetrx_sam2": colab_win,
    }
    guard_band_results: dict[str, Any] = {}
    est_cells_cache: dict[tuple[str, str, float], set[tuple[datetime, int, int]]] = {}

    for stack_name, src in stacks.items():
        per_margin: list[dict[str, Any]] = []
        for margin in MARGINS_M:
            per_view_metrics = []
            m_tag = f"{int(round(margin * 100)):02d}cm"
            for v_idx, img in enumerate(DESK_VIEWS):
                raw_cube = _extract_desk_cuboid_raw(src[img])
                bounds = _rotate180_bounds(*raw_cube, margin_m=margin)
                sc = _build_south_depthtest_scene(template, f"{stack_name}_v{v_idx}_{m_tag}", bounds, kma_oct05_records)
                cells, _ = _trace_window_cells(sc, start_oct05, dur_min, 600)
                est_cells_cache[(stack_name, img, margin)] = cells
                comp = _compare_cell_sets(gt_cells_oct05, cells, total_slots)
                comp["image_id"] = img
                per_view_metrics.append(comp)
            mean_m = {
                "margin_m": margin,
                "recall_pct": round(float(np.mean([v["recall_pct"] for v in per_view_metrics])), 2),
                "missed_rate_pct": round(float(np.mean([v["missed_rate_pct"] for v in per_view_metrics])), 2),
                "over_shading_rel_gt_pct": round(float(np.mean([v["over_shading_rel_gt_pct"] for v in per_view_metrics])), 2),
                "over_shading_of_window_pct": round(float(np.mean([v["over_shading_of_window_pct"] for v in per_view_metrics])), 2),
                "cell_iou_pct": round(float(np.mean([v["cell_iou_pct"] for v in per_view_metrics])), 2),
                "per_view": per_view_metrics,
            }
            per_margin.append(mean_m)
        guard_band_results[stack_name] = per_margin

    # ------------------------------------------------------------------
    # Joint Track 2 x Track 1 x Track 3 Exposure Dose & Violation Simulation
    # on KMA Final Holdout Day 2026-11-03 (09:00-16:00 KST, 10-min steps)
    # ------------------------------------------------------------------
    kma_nov03_records, start_nov03, end_nov03 = _load_kma_day(date(2026, 11, 3))
    dur_nov03 = int((end_nov03 - start_nov03).total_seconds() // 60)
    time_grid_nov03 = [start_nov03 + timedelta(minutes=10 * i) for i in range(dur_nov03 // 10 + 1)]
    real_dni_map = {
        datetime.strptime(r["valid_time"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC): float(r["dni_W_m2"])
        for r in kma_nov03_records
    }

    # GT cells & incidence factor on 2026-11-03
    gt_scene_nov03 = _build_south_depthtest_scene(template, "gt_nov03", gt_bounds, kma_nov03_records)
    profile = next(iter(_build_optical_profiles(gt_scene_nov03).values()))
    gt_cells_nov03, gt_irr_nov03 = _trace_window_cells(gt_scene_nov03, start_nov03, dur_nov03, 600)
    if not gt_cells_nov03:
        raise RuntimeError("GT South-rotated desk returned 0 exposed window cells on 2026-11-03!")

    # Load Track 1 V1 bundle predictions on 2026-11-03
    fin_kma = load_kma_points(FR01_AUDIT_SCRATCH / "final_kma_gk2a.csv", assume_dsr_w_m2=True)
    fin_om = load_open_meteo_points(FR01_AUDIT_SCRATCH / "final_open_meteo_runs.csv")
    bundle = load_model_bundle(
        WORKSPACE_ROOT / "server" / "backend" / "app" / "nowcast" / "model_artifacts" / "fr01_kma_quantile_v1"
    )
    fc_lookup: dict[tuple[datetime, int], tuple[float, float, float]] = {}
    for h_min in (10, 30, 60):
        built = build_model_dataset(fin_kma, fin_om, SEOUL, horizon_minutes=h_min, dsr_unit_assumed=True)
        X = np.asarray([r.features() for r in built.rows], dtype=np.float64)
        fac = bundle[h_min].predict_factors(X)
        for idx, r in enumerate(built.rows):
            origin = datetime.strptime(r.prediction_origin_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            c_t = r.clear_sky_dni_target_W_m2
            fc_lookup[(origin, h_min)] = (
                float(fac["p10"][idx] * c_t),
                float(fac["p50"][idx] * c_t),
                float(fac["p90"][idx] * c_t),
            )

    # Precompute Track 2 cell sets on 2026-11-03 for the 5 geometry configs (using distortion view + 4-view average later)
    # Run across all 4 desk views so numbers represent true 4-view means!
    geom_configs = [
        ("GT Oracle", None, 0.0),
        ("CPU Prod (0cm)", "cpu_prod_dav2_yolov8n", 0.00),
        ("CPU Prod (+20cm guard)", "cpu_prod_dav2_yolov8n", 0.20),
        ("GPU Optimal (0cm)", "gpu_optimal_depthpro_rtdetrx_sam2", 0.00),
        ("GPU Optimal (+15cm guard)", "gpu_optimal_depthpro_rtdetrx_sam2", 0.15),
    ]
    irr_modes = ("Oracle_DNI", "Track1_P50", "Track1_P90")
    ctrl_modes = ("FR02_Binary", "FR04_PDLC", "FR04_LG_SGF")
    default_w = AdaptiveWeights(w_damage=1000.0, w_daylight=1.0, w_flicker=15.0)
    dt_h = 10.0 / 60.0

    # Incidence factor at GT: I_desk(t) / DNI(t) when illuminated
    # Notice: gt_irr_nov03[(t, r, c)] gives exact direct irradiance on desk from predicting with real_dni_map
    # Wait: what about cells in est_set that aren't in gt_set? For controller decisions on cell (r, c), we have est_irr[(t, r, c)].
    # For REALIZED dose/violations on TRUE GT cells, we always evaluate against true gt_cells_nov03 & gt_irr_nov03!
    joint_rows: list[dict[str, Any]] = []

    for g_label, stack_key, margin in geom_configs:
        if stack_key is None:
            view_cell_sets = [("GT", gt_cells_nov03, gt_irr_nov03)]
        else:
            view_cell_sets = []
            m_tag = f"{int(round(margin * 100)):02d}cm"
            for v_idx, img in enumerate(DESK_VIEWS):
                raw_cube = _extract_desk_cuboid_raw(stacks[stack_key][img])
                bounds = _rotate180_bounds(*raw_cube, margin_m=margin)
                sc = _build_south_depthtest_scene(template, f"nov03_{stack_key}_v{v_idx}_{m_tag}", bounds, kma_nov03_records)
                cset, cirr = _trace_window_cells(sc, start_nov03, dur_nov03, 600)
                view_cell_sets.append((img, cset, cirr))

        for irr_mode in irr_modes:
            for ctrl_mode in ctrl_modes:
                view_evals = []
                for _vname, est_set, est_irr in view_cell_sets:
                    # Simulate per-cell control trajectories across all 10x10 window cells
                    # Build controller observation for every cell touched by est_set
                    all_est_rc = {(r, c) for (_t, r, c) in est_set}
                    all_gt_rc = {(r, c) for (_t, r, c) in gt_cells_nov03}
                    all_rc = all_est_rc | all_gt_rc

                    cell_ops: dict[tuple[int, int], list[float]] = {}
                    for r, c in all_rc:
                        seq_len = len(time_grid_nov03)
                        if (r, c) not in all_est_rc:
                            cell_ops[(r, c)] = [0.0] * seq_len
                            continue

                        if ctrl_mode == "FR02_Binary":
                            ops = []
                            for t_dt in time_grid_nov03:
                                if (t_dt, r, c) not in est_set:
                                    ops.append(0.0)
                                else:
                                    dni_t = real_dni_map.get(t_dt, 0.0)
                                    # Incidence ratio on desk top from geometry
                                    geom_irr = est_irr[(t_dt, r, c)]
                                    cos_fac = (geom_irr / dni_t) if dni_t > 1e-3 else 0.0
                                    fc = fc_lookup.get((t_dt, 10))
                                    if irr_mode == "Oracle_DNI" or fc is None:
                                        used_dni = dni_t
                                    elif irr_mode == "Track1_P50":
                                        used_dni = fc[1]
                                    else:
                                        used_dni = fc[2]
                                    est_i = used_dni * cos_fac
                                    ops.append(1.0 if profile.transmitted_irradiance(est_i, 0.0) > GRADE_B_CAP else 0.0)
                            cell_ops[(r, c)] = ops
                        else:
                            hw_mode: HardwareFilmMode = "PDLC" if ctrl_mode == "FR04_PDLC" else "LG_SGF"
                            ops = []
                            prev_u = 0.0
                            H = 6
                            for idx_t, t_dt in enumerate(time_grid_nov03):
                                win_obs: list[CellObservation] = []
                                fc10 = fc_lookup.get((t_dt, 10))
                                fc30 = fc_lookup.get((t_dt, 30))
                                fc60 = fc_lookup.get((t_dt, 60))
                                for j in range(idx_t, min(seq_len, idx_t + H)):
                                    tj = time_grid_nov03[j]
                                    if (tj, r, c) not in est_set:
                                        win_obs.append(CellObservation(timestamp=tj, window_id="window_001", row=r, col=c))
                                    else:
                                        dni_j = real_dni_map.get(tj, 0.0)
                                        cos_j = (est_irr[(tj, r, c)] / dni_j) if dni_j > 1e-3 else 0.0
                                        lead = (j - idx_t) * 10
                                        if irr_mode == "Oracle_DNI":
                                            q10, q50, q90 = 0.9 * est_irr[(tj, r, c)], est_irr[(tj, r, c)], 1.1 * est_irr[(tj, r, c)]
                                        else:
                                            fc_pick = fc10 if (lead <= 10 and fc10) else (fc30 if (lead <= 30 and fc30) else fc60)
                                            if lead == 0 or fc_pick is None:
                                                base_i = est_irr[(tj, r, c)]
                                                q10, q50, q90 = 0.9 * base_i, base_i, 1.15 * base_i
                                            else:
                                                # Track1_P50 uses [p10, p50, p90]; Track1_P90 treats p90 as conservative nominal
                                                if irr_mode == "Track1_P50":
                                                    q10, q50, q90 = fc_pick[0] * cos_j, fc_pick[1] * cos_j, fc_pick[2] * cos_j
                                                else:
                                                    q10, q50, q90 = fc_pick[1] * cos_j, fc_pick[2] * cos_j, 1.10 * fc_pick[2] * cos_j
                                        win_obs.append(
                                            CellObservation(
                                                timestamp=tj,
                                                window_id="window_001",
                                                row=r,
                                                col=c,
                                                strictest_grade="B",
                                                cap_W_m2=GRADE_B_CAP,
                                                irradiance_q10=q10,
                                                irradiance_q50=q50,
                                                irradiance_q90=q90,
                                                reasons=(("desk_top", "B"),),
                                            )
                                        )
                                sol = optimize_window_dp_with_init(win_obs, profile, default_w, hw_mode, prev_u)
                                u_t = sol[0]
                                ops.append(u_t)
                                prev_u = u_t
                            cell_ops[(r, c)] = ops

                    # Realized evaluation against TRUE GT illuminated desk cells!
                    viol_steps = 0
                    excess_dose_wh_m2 = 0.0
                    gt_exposed_steps = len(gt_cells_nov03)
                    switches = 0
                    total_u_all_window = 0.0
                    for r, c in all_rc:
                        ops = cell_ops[(r, c)]
                        total_u_all_window += sum(ops)
                        for idx_t, t_dt in enumerate(time_grid_nov03):
                            if idx_t > 0 and abs(ops[idx_t] - ops[idx_t - 1]) > 0.01:
                                switches += 1
                            if (t_dt, r, c) in gt_cells_nov03:
                                i_true = gt_irr_nov03[(t_dt, r, c)]
                                trans = profile.transmitted_irradiance(i_true, ops[idx_t])
                                if trans > GRADE_B_CAP + 1e-6:
                                    viol_steps += 1
                                    excess_dose_wh_m2 += (trans - GRADE_B_CAP) * dt_h

                    view_evals.append(
                        {
                            "gt_exposed_cell_steps": gt_exposed_steps,
                            "realized_violation_steps": viol_steps,
                            "realized_violation_rate_pct": round(100.0 * viol_steps / max(1, gt_exposed_steps), 2),
                            "excess_dose_Wh_m2": round(excess_dose_wh_m2, 2),
                            "switches": switches,
                            "mean_window_opacity": round(total_u_all_window / (100 * len(time_grid_nov03)), 4),
                        }
                    )

                joint_rows.append(
                    {
                        "geometry": g_label,
                        "irradiance": irr_mode,
                        "controller": ctrl_mode,
                        "realized_violation_steps": round(float(np.mean([v["realized_violation_steps"] for v in view_evals])), 2),
                        "realized_violation_rate_pct": round(float(np.mean([v["realized_violation_rate_pct"] for v in view_evals])), 2),
                        "excess_dose_Wh_m2": round(float(np.mean([v["excess_dose_Wh_m2"] for v in view_evals])), 2),
                        "switches": round(float(np.mean([v["switches"] for v in view_evals])), 1),
                        "mean_window_opacity": round(float(np.mean([v["mean_window_opacity"] for v in view_evals])), 4),
                    }
                )

    out_doc = {
        "schema_version": "1.0",
        "room_south_rotated_m": {"width": ROOM_W, "depth": ROOM_D, "height": ROOM_H},
        "gt_desk_south_rotated_bounds": {
            "x_min": round(gt_bounds[0], 4),
            "x_max": round(gt_bounds[1], 4),
            "y_min": round(gt_bounds[2], 4),
            "y_max": round(gt_bounds[3], 4),
            "z_top": round(gt_bounds[4], 4),
        },
        "oct05_gt_exposed_cell_steps": len(gt_cells_oct05),
        "nov03_gt_exposed_cell_steps": len(gt_cells_nov03),
        "guard_band_sweep_oct05_4view_mean": guard_band_results,
        "joint_e2e_nov03_holdout": joint_rows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(out_doc, indent=2) + "\n", encoding="utf-8")
    print("WROTE", args.output)

    print("\n=== Guard-Band Sweep (4-View Mean on Seoul 2026-10-05) ===")
    for stack_name, rows in guard_band_results.items():
        print(f"Stack: {stack_name}")
        for r in rows:
            print(
                f"  margin={r['margin_m']*100:4.0f}cm | recall={r['recall_pct']:6.2f}% | missed={r['missed_rate_pct']:6.2f}% | "
                f"over_rel_gt={r['over_shading_rel_gt_pct']:6.2f}% | over_win={r['over_shading_of_window_pct']:5.2f}% | cell_iou={r['cell_iou_pct']:5.2f}%"
            )

    print("\n=== Joint E2E Simulation (KMA Holdout 2026-11-03, LG_SGF & FR-02 Highlights) ===")
    for row in joint_rows:
        if row["controller"] in ("FR02_Binary", "FR04_LG_SGF"):
            print(
                f"  {row['geometry']:25s} | {row['irradiance']:10s} | {row['controller']:11s} | "
                f"viol={row['realized_violation_rate_pct']:6.2f}% | dose={row['excess_dose_Wh_m2']:7.2f} Wh/m2 | "
                f"sw={row['switches']:5.1f} | u_bar={row['mean_window_opacity']:.4f}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
