"""Track 2 (FR-03) Tier 1 Audit: Matched-5, Model Count Audit, and 3-Mode RAM Benchmark.

1. Audits the exact 10 distinct checkpoints (5 DA-V2 + 5 non-DA) + calibration variants.
2. Computes Matched-5 (4 desks + white chair in twochair) MAE and 2D IoU alongside 6/6 Oracle 2D
   and Recall@0.30m / Recall@0.50m (penalizing missed detections in the denominator).
3. Benchmarks peak process RSS (macOS ru_maxrss / bytes->MB) and wall-clock latency across:
   - Mode A: Co-loaded default (SUNSYNC_VISION_LOW_RAM=0)
   - Mode B: In-process sequential unload (SUNSYNC_VISION_LOW_RAM=1)
   - Mode C: Subprocess-isolated stage workers (YOLO worker exits -> DA-V2 worker runs)
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import resource
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

WORKSPACE_ROOT = Path(__file__).resolve().parents[3]
DEPTHTEST_ROOT = Path(
    "/Users/heegyeong/.gemini/antigravity/brain/b6e6c07a-1097-4a2a-8701-98a9217b584f/scratch/depthtest"
)
DEFAULT_OUTPUT = WORKSPACE_ROOT / "docs" / "experiments" / "tier12_fr03_audit.json"
PYTHON_EXE = WORKSPACE_ROOT / ".venv" / "bin" / "python"


def _audit_survivorship_and_models(depthtest_root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    pf = json.loads((depthtest_root / "exp_post_fix" / "post_fix_eval.json").read_text())
    da = json.loads((depthtest_root / "exp_da" / "da_summary.json").read_text())
    alt = json.loads((depthtest_root / "exp_alt" / "alt_summary.json").read_text())

    # Enumerate distinct checkpoints
    da_checkpoints = sorted({v["hf_model_id"] for v in da["models"].values()})
    alt_checkpoints = sorted({v.get("hf_model_id") or v.get("display_name") for v in alt["models"].values()})
    model_audit = {
        "distinct_da_v2_checkpoints": da_checkpoints,
        "distinct_non_da_checkpoints": alt_checkpoints,
        "distinct_checkpoint_count": len(da_checkpoints) + len(alt_checkpoints),
        "da_variants_evaluated_count": len(da["models"]),
        "alt_models_evaluated_count": len(alt["models"]),
        "table_4b_note": (
            "10 distinct monocular depth checkpoints (5 DA-V2 + 5 non-DA) plus 1 pre-fix "
            "calibration row for DA-V2 Metric-Small (11 rows in Table 4b; 12 variants total "
            "including da_v2_small_raw_buggy)."
        ),
    }

    # Matched-5 breakdown
    shared_targets = [
        ("depthtest_original.jpeg", "desk"),
        ("depthtest_distortion.jpeg", "desk"),
        ("depthtest_original_otherside.jpeg", "desk"),
        ("depthtest_distortion_otherside.jpeg", "desk"),
        ("depthtest_twochair.jpeg", "white_chair"),
    ]
    all_targets = [*shared_targets, ("depthtest_twochair.jpeg", "blue_chair")]

    def _extract_rows(per_img: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for img_id, tgt in all_targets:
            m = per_img[img_id]["primary_matches"].get(tgt, {})
            if m.get("detected"):
                ev = m["eval"]
                out[(img_id, tgt)] = {
                    "detected": True,
                    "box_iou": float(m.get("box_iou", 0.0)),
                    "front_abs_err_m": float(ev["d_wall_front_abs_err_m"]),
                    "center_abs_err_m": float(ev["d_wall_center_abs_err_m"]),
                    "footprint_iou": float(ev["desk_footprint_iou"]) if ev.get("desk_footprint_iou") is not None else None,
                    "height_abs_err_m": float(ev["height_abs_err_m"]),
                }
            else:
                out[(img_id, tgt)] = {"detected": False}
        return out

    e2e_rows = _extract_rows(pf["per_image_end_to_end"])
    ora_rows = _extract_rows(pf["per_image_oracle_2d"])

    def _agg(rows: dict[tuple[str, str], dict[str, Any]], keys: list[tuple[str, str]]) -> dict[str, Any]:
        det = [rows[k] for k in keys if rows[k]["detected"]]
        n_total = len(keys)
        n_det = len(det)
        ious = [r["footprint_iou"] for r in det if r["footprint_iou"] is not None]
        return {
            "n_total": n_total,
            "n_detected": n_det,
            "front_mae_m": sum(r["front_abs_err_m"] for r in det) / n_det if n_det else None,
            "center_mae_m": sum(r["center_abs_err_m"] for r in det) / n_det if n_det else None,
            "desk_footprint_iou_mean": sum(ious) / len(ious) if ious else None,
            "recall_at_front_0_30m": sum(1 for r in det if r["front_abs_err_m"] <= 0.30) / n_total,
            "recall_at_front_0_50m": sum(1 for r in det if r["front_abs_err_m"] <= 0.50) / n_total,
            "recall_at_center_0_30m": sum(1 for r in det if r["center_abs_err_m"] <= 0.30) / n_total,
        }

    per_target_diff = []
    for img_id, tgt in all_targets:
        per_target_diff.append(
            {
                "image_id": img_id,
                "target": tgt,
                "live_e2e": e2e_rows[(img_id, tgt)],
                "oracle_2d": ora_rows[(img_id, tgt)],
            }
        )

    survivorship = {
        "live_e2e_matched5": _agg(e2e_rows, shared_targets),
        "oracle_2d_matched5": _agg(ora_rows, shared_targets),
        "live_e2e_all6_recall": _agg(e2e_rows, all_targets),
        "oracle_2d_all6": _agg(ora_rows, all_targets),
        "per_target": per_target_diff,
    }
    return model_audit, survivorship


def _run_ram_worker(code: str, env_overrides: dict[str, str]) -> dict[str, Any]:
    env = os.environ.copy()
    env.update(env_overrides)
    env["PYTHONPATH"] = f"{WORKSPACE_ROOT / 'server'}:{WORKSPACE_ROOT / 'server' / 'backend'}"
    proc = subprocess.run(
        [str(PYTHON_EXE), "-c", code],
        cwd=str(WORKSPACE_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Worker failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    # Parse last JSON line
    for line in reversed(proc.stdout.strip().splitlines()):
        if line.startswith("{") and line.endswith("}"):
            return json.loads(line)
    raise RuntimeError(f"Worker produced no JSON stdout: {proc.stdout}\n{proc.stderr}")


def benchmark_ram_modes(image_path: Path, gt_spec_path: Path) -> dict[str, Any]:
    """Run fresh isolated OS subprocesses to measure true ru_maxrss across 3 RAM modes."""
    gt = json.loads(gt_spec_path.read_text())
    room = gt["room"]
    marker = gt["aruco_marker"]
    T_enu_m = marker["T_ENU_marker"]

    # Common single-process pipeline script
    inproc_script = f"""
import base64, json, os, resource, time
from pathlib import Path
from app.schemas.vision_ai import MarkerAnchorInput, VisionFurnitureEstimateRequest
from engine.vision_ai.pipeline import VisionRegistrationPipeline
from engine.vision_ai.protocols import create_default_depth_estimator, create_default_detector

def rss_mb():
    val = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS returns bytes, Linux returns KiB
    return val / (1024.0 * 1024.0) if os.uname().sysname == 'Darwin' else val / 1024.0

b64 = base64.b64encode(Path({str(image_path)!r}).read_bytes()).decode('ascii')
req = VisionFurnitureEstimateRequest(
    image_base64=b64,
    marker_anchor=MarkerAnchorInput(code_id=31, side_length_m=0.60),
    mode='experiment',
)
pipe = VisionRegistrationPipeline(
    detector=create_default_detector(mode='on'),
    depth_estimator=create_default_depth_estimator(mode='on'),
)
t0 = time.perf_counter()
_, _, items = pipe.run(
    scene_id='ram_bench',
    room_id='room_01',
    room_floor_vertices={room['floor_vertices_m']!r},
    room_height_m={room['height_m']!r},
    T_ENU_marker={T_enu_m!r},
    request=req,
    observation_id='obs_ram',
)
t1 = time.perf_counter()
# Second call checks cold-vs-warm behavior when low_ram unloads
t2 = time.perf_counter()
_, _, items2 = pipe.run(
    scene_id='ram_bench_2',
    room_id='room_01',
    room_floor_vertices={room['floor_vertices_m']!r},
    room_height_m={room['height_m']!r},
    T_ENU_marker={T_enu_m!r},
    request=req,
    observation_id='obs_ram_2',
)
t3 = time.perf_counter()
print(json.dumps({{
    'peak_rss_mb': round(rss_mb(), 2),
    'cold_latency_s': round(t1 - t0, 3),
    'second_call_latency_s': round(t3 - t2, 3),
    'items_detected': len(items),
}}))
"""

    mode_a = _run_ram_worker(inproc_script, {"SUNSYNC_VISION_LOW_RAM": "0"})
    mode_b = _run_ram_worker(inproc_script, {"SUNSYNC_VISION_LOW_RAM": "1"})

    # Mode C: subprocess-isolated stage workers (Stage 1 YOLO exits cleanly before Stage 2 loads)
    with tempfile.TemporaryDirectory() as tmpdir:
        det_json = Path(tmpdir) / "stage1_detections.json"
        worker1_script = f"""
import json, os, resource, time
from pathlib import Path
from PIL import Image, ImageOps
import numpy as np
from engine.vision_ai.protocols import create_default_detector
from engine.vision_ai.pipeline import VisionRegistrationPipeline

def rss_mb():
    val = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return val / (1024.0 * 1024.0) if os.uname().sysname == 'Darwin' else val / 1024.0

t0 = time.perf_counter()
img_pil = ImageOps.exif_transpose(Image.open({str(image_path)!r})).convert('RGB')
img = np.asarray(img_pil)
detector = create_default_detector(mode='on')
pipe = VisionRegistrationPipeline(detector=detector)
corners = pipe._detect_aruco_corners(img, 31)
ex = []
if corners:
    xs = [p[0] for p in corners]
    ys = [p[1] for p in corners]
    ex.append((min(xs), min(ys), max(xs), max(ys)))
dets = detector.detect(img, exclude_boxes=ex or None)
payload = [{{'box_xyxy': list(d.box_xyxy), 'label': d.label, 'confidence': d.confidence, 'raw_class_name': d.raw_class_name}} for d in dets]
Path({str(det_json)!r}).write_text(json.dumps(payload))
t1 = time.perf_counter()
print(json.dumps({{'worker_rss_mb': round(rss_mb(), 2), 'elapsed_s': round(t1 - t0, 3), 'n_dets': len(payload)}}))
"""
        worker2_script = f"""
import base64, json, os, resource, time
from pathlib import Path
from app.schemas.vision_ai import Detection2DInput, MarkerAnchorInput, VisionFurnitureEstimateRequest
from engine.vision_ai.pipeline import VisionRegistrationPipeline
from engine.vision_ai.protocols import CompositeDepthEstimator

def rss_mb():
    val = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return val / (1024.0 * 1024.0) if os.uname().sysname == 'Darwin' else val / 1024.0

t0 = time.perf_counter()
dets_raw = json.loads(Path({str(det_json)!r}).read_text())
det_inputs = [
    Detection2DInput(
        box_xyxy=tuple(d['box_xyxy']),
        label=d['label'],
        confidence=d['confidence'],
        protection_grade='B' if d['label']=='bookshelf' else ('C' if d['label']=='desk' else 'D'),
    ) for d in dets_raw
]
b64 = base64.b64encode(Path({str(image_path)!r}).read_bytes()).decode('ascii')
req = VisionFurnitureEstimateRequest(
    image_base64=b64,
    detections=det_inputs,
    marker_anchor=MarkerAnchorInput(code_id=31, side_length_m=0.60),
    mode='experiment',
)
pipe = VisionRegistrationPipeline(depth_estimator=CompositeDepthEstimator(mode='on'))
_, _, items = pipe.run(
    scene_id='ram_bench_worker2',
    room_id='room_01',
    room_floor_vertices={room['floor_vertices_m']!r},
    room_height_m={room['height_m']!r},
    T_ENU_marker={T_enu_m!r},
    request=req,
    observation_id='obs_w2',
)
t1 = time.perf_counter()
print(json.dumps({{'worker_rss_mb': round(rss_mb(), 2), 'elapsed_s': round(t1 - t0, 3), 'items_detected': len(items)}}))
"""
        t_wall0 = time.perf_counter()
        w1 = _run_ram_worker(worker1_script, {})
        w2 = _run_ram_worker(worker2_script, {})
        t_wall1 = time.perf_counter()

    mode_c = {
        "worker1_yolo": w1,
        "worker2_depth": w2,
        "peak_concurrent_rss_mb": round(max(w1["worker_rss_mb"], w2["worker_rss_mb"]), 2),
        "total_wall_latency_s": round(t_wall1 - t_wall0, 3),
    }
    return {
        "image": image_path.name,
        "budget_mb": 1900.0,
        "mode_a_coloaded_default": mode_a,
        "mode_b_inproc_sequential_low_ram": mode_b,
        "mode_c_subprocess_isolated": mode_c,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run FR-03 Tier 1 audit & RAM benchmarks.")
    parser.add_argument("--depthtest-root", type=Path, default=DEPTHTEST_ROOT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    model_audit, survivorship = _audit_survivorship_and_models(args.depthtest_root)
    ram_bench = benchmark_ram_modes(
        args.depthtest_root / "raw" / "depthtest_distortion.jpeg",
        args.depthtest_root / "gt_spec.json",
    )

    doc = {
        "schema_version": "1.0",
        "model_audit": model_audit,
        "survivorship_audit": survivorship,
        "ram_benchmark": ram_bench,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    print("WROTE", args.output)
    print("Distinct checkpoints:", model_audit["distinct_checkpoint_count"],
          "(DA:", len(model_audit["distinct_da_v2_checkpoints"]),
          "+ Non-DA:", len(model_audit["distinct_non_da_checkpoints"]), ")")
    print("Matched-5 Live E2E:", survivorship["live_e2e_matched5"])
    print("Matched-5 Oracle 2D:", survivorship["oracle_2d_matched5"])
    print("All-6 Recall Live E2E:", survivorship["live_e2e_all6_recall"])
    print("RAM Mode A (Co-loaded):      ", ram_bench["mode_a_coloaded_default"])
    print("RAM Mode B (Sequential Unld):", ram_bench["mode_b_inproc_sequential_low_ram"])
    print("RAM Mode C (Subprocess Isol):", ram_bench["mode_c_subprocess_isolated"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
