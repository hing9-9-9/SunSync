"""Generate high-DPI publication figures (fig10 and fig11) from verified Tier 1 + Tier 2 JSON outputs."""

from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
EXP_DIR = ROOT / "docs" / "experiments"
FIG_DIR = ROOT / "docs" / "ai_applications" / "figures"

plt.rcParams.update(
    {
        "font.size": 9.5,
        "axes.titlesize": 10.5,
        "axes.labelsize": 9.5,
        "legend.fontsize": 8.2,
        "xtick.labelsize": 8.5,
        "ytick.labelsize": 8.5,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "savefig.dpi": 300,
    }
)


def make_fig10(fr01: dict, fr04: dict) -> None:
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.6, 4.35), constrained_layout=True)

    # Panel (a): Track 1 Final Test PICP calibration & Winkler-80 score across horizons
    horizons = ["10", "30", "60"]
    x = np.arange(len(horizons))
    w = 0.24

    v1_picp = [fr01["horizons"][h]["final_test"]["probabilistic"]["picp_p10_p90"] * 100.0 for h in horizons]
    cqr_picp = [
        fr01["horizons"][h]["conformal_calibration"]["split_cqr"]["dni_space"]["final_test"]["picp_p10_p90"] * 100.0
        for h in horizons
    ]
    aci_picp = [
        fr01["horizons"][h]["conformal_calibration"]["causal_online_aci"]["gamma_0.05"]["final_test"]["picp_p10_p90"]
        * 100.0
        for h in horizons
    ]
    boot_lo = [
        v1_picp[i] - fr01["horizons"][h]["autocorr_and_bootstrap"]["final_test"]["picp_block_boot_ci95"][0] * 100.0
        for i, h in enumerate(horizons)
    ]
    boot_hi = [
        fr01["horizons"][h]["autocorr_and_bootstrap"]["final_test"]["picp_block_boot_ci95"][1] * 100.0 - v1_picp[i]
        for i, h in enumerate(horizons)
    ]

    b1 = ax1.bar(
        x - w,
        v1_picp,
        w,
        yerr=[boot_lo, boot_hi],
        capsize=3,
        color="#2b6cb0",
        label="Frozen Linear V1 (with 95% Block-Boot CI)",
        zorder=3,
    )
    b2 = ax1.bar(x, cqr_picp, w, color="#718096", label="Split CQR (Val-calibrated)", zorder=3)
    b3 = ax1.bar(x + w, aci_picp, w, color="#2f855a", label="Causal Online ACI (gamma=0.05)", zorder=3)
    ax1.axhline(80.0, color="#c53030", linestyle="--", linewidth=1.2, label="Nominal Target (80%)", zorder=4)

    for idx_b, bar in enumerate(b1):
        val = bar.get_height()
        ax1.text(
            bar.get_x() + bar.get_width() / 2.0,
            val + boot_hi[idx_b] + 1.4,
            f"{val:.1f}%",
            ha="center",
            va="bottom",
            fontsize=7.3,
        )
    for bars in (b2, b3):
        for bar in bars:
            val = bar.get_height()
            ax1.text(
                bar.get_x() + bar.get_width() / 2.0,
                val + 1.1,
                f"{val:.1f}%",
                ha="center",
                va="bottom",
                fontsize=7.3,
            )

    # Annotate GBDT-QR P50 MAE advantage underneath horizon ticks
    v1_maes = [fr01["horizons"][h]["final_test"]["p50"]["mae_W_m2"] for h in horizons]
    gb_maes = [fr01["horizons"][h]["nonlinear_comparison"]["gbdt_qr"]["final_test"]["p50"]["mae_W_m2"] for h in horizons]
    xtick_labels = [
        f"{h} min\n(V1: {v:.1f} vs GBDT: {g:.1f})"
        for h, v, g in zip(horizons, v1_maes, gb_maes)
    ]
    ax1.set_xticks(x)
    ax1.set_xticklabels(xtick_labels)
    ax1.set_ylim(50.0, 108.0)
    ax1.set_ylabel("Final Test PICP (P10-P90, %)")
    ax1.set_title("(a) Track 1 Probabilistic Calibration & Nonlinear Audit (Nov 2-5)")
    ax1.grid(axis="y", alpha=0.25, zorder=0)
    ax1.legend(loc="upper right", frameon=True, framealpha=0.94, fontsize=7.6)

    # Panel (b): Track 3 SURFRAD 2023-10-22 Pareto Frontier + Causal MPC
    pareto = fr04["tier2_mpc_and_pareto"]["pareto_sweep_surfrad_2023_10_22"]
    mpc = fr04["tier2_mpc_and_pareto"]["surfrad_2023_10_22_mpc"]

    for hw, color, marker, label_prefix in [
        ("PDLC", "#c53030", "s", "PDLC (2-Level)"),
        ("LG_SGF", "#2b6cb0", "o", "LG_SGF (5-Level)"),
    ]:
        pts = pareto[hw]
        opt_pts = sorted([p for p in pts if p["pareto_optimal"]], key=lambda p: p["total_change"])
        dom_pts = [p for p in pts if not p["pareto_optimal"]]
        if dom_pts:
            ax2.scatter(
                [p["total_change"] for p in dom_pts],
                [p["sun_weighted_grade_bc_gain_pct"] for p in dom_pts],
                color=color,
                alpha=0.25,
                s=22,
                marker=marker,
                zorder=2,
            )
        ax2.plot(
            [p["total_change"] for p in opt_pts],
            [p["sun_weighted_grade_bc_gain_pct"] for p in opt_pts],
            color=color,
            linewidth=1.7,
            marker=marker,
            markersize=4.8,
            label=f"{label_prefix} Pareto Frontier",
            zorder=3,
        )
        # Star default (1000, 1.0, 15.0)
        dflt = [p for p in pts if p["is_default"]][0]
        ax2.scatter(
            [dflt["total_change"]],
            [dflt["sun_weighted_grade_bc_gain_pct"]],
            color=color,
            edgecolor="black",
            s=130,
            marker="*",
            zorder=5,
            label=f"{hw} Default (1000, 1, 15)",
        )

    # Mark Causal H=30 MPC points
    ax2.scatter(
        [mpc["LG_SGF_mpc_causal_H30"]["total_change"]],
        [mpc["LG_SGF_mpc_causal_H30"]["sun_weighted_grade_bc_gain_pct"]],
        color="#d69e2e",
        edgecolor="black",
        s=75,
        marker="^",
        zorder=6,
        label="LG_SGF Causal MPC (H=30, 0 viol)",
    )
    ax2.axhline(0.0, color="#4a5568", linestyle=":", linewidth=1.0, zorder=1)
    ax2.axvline(716.0, color="#718096", linestyle="--", linewidth=1.0, zorder=1)
    ax2.text(704.0, 18.0, "FR-02 Base\n(716)", ha="right", fontsize=7.6, color="#4a5568")

    ax2.set_xlabel("Total Opacity Change Across Day (Lower = Less Flicker)")
    ax2.set_ylabel("Sun-Weighted Grade B/C Daylight Gain (%)")
    ax2.set_title("(b) Track 3 Multi-Objective Pareto Frontier & Causal MPC (Oct 22)")
    ax2.set_xlim(50.0, 745.0)
    ax2.set_ylim(-108.0, 52.0)
    ax2.grid(alpha=0.25, zorder=0)
    ax2.legend(loc="center right", bbox_to_anchor=(0.98, 0.44), frameon=True, framealpha=0.94, fontsize=7.5)

    for ext in ("png", "pdf"):
        fig.savefig(FIG_DIR / f"fig10_tier12_track1_track3_audit.{ext}", bbox_inches="tight")
    plt.close(fig)


def make_fig11(fr03: dict, e2e: dict) -> None:
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.6, 4.35), constrained_layout=True)

    # Panel (a): Guard-band sweep on Seoul 2026-10-05 (Missed vs Over-shading of window)
    cpu_rows = e2e["guard_band_sweep_oct05_4view_mean"]["cpu_prod_dav2_yolov8n"]
    gpu_rows = e2e["guard_band_sweep_oct05_4view_mean"]["gpu_optimal_depthpro_rtdetrx_sam2"]

    ax1.plot(
        [r["over_shading_of_window_pct"] for r in cpu_rows],
        [r["missed_rate_pct"] for r in cpu_rows],
        color="#d97706",
        marker="s",
        linewidth=1.8,
        label="Tier-1 CPU Prod (DA-V2-S + YOLOv8n)",
        zorder=3,
    )
    ax1.plot(
        [r["over_shading_of_window_pct"] for r in gpu_rows],
        [r["missed_rate_pct"] for r in gpu_rows],
        color="#2563eb",
        marker="o",
        linewidth=1.9,
        label="Tier-3 GPU Opt. (DepthPro + RT-DETR + SAM2)",
        zorder=4,
    )

    for r in cpu_rows:
        cm = int(round(r["margin_m"] * 100))
        if cm in (0, 20, 35):
            ax1.annotate(
                f"+{cm}cm",
                (r["over_shading_of_window_pct"], r["missed_rate_pct"]),
                xytext=(5, 4),
                textcoords="offset points",
                fontsize=7.6,
                color="#92400e",
            )
    for r in gpu_rows:
        cm = int(round(r["margin_m"] * 100))
        if cm in (0, 15, 25):
            dx, dy = (5, 3) if cm != 15 else (6, 5)
            ax1.annotate(
                f"+{cm}cm" + (" (sweet spot)" if cm == 15 else ""),
                (r["over_shading_of_window_pct"], r["missed_rate_pct"]),
                xytext=(dx, dy),
                textcoords="offset points",
                fontsize=7.6,
                fontweight="bold" if cm == 15 else "normal",
                color="#1e40af",
            )

    ax1.set_xlabel("Excess Window Over-Shading (% of Full Window Area-Time)")
    ax1.set_ylabel("Under-Shading / Missed GT Cell Rate (%)")
    ax1.set_title("(a) Cross-Track 3D Guard-Band Trade-Off (South-Rotated depthtest)")
    ax1.set_xlim(-0.8, 20.5)
    ax1.set_ylim(-1.5, 32.5)
    ax1.grid(alpha=0.25, zorder=0)
    ax1.legend(loc="upper right", frameon=True, framealpha=0.92)

    # Panel (b): 3-Mode Peak OS RSS Benchmark on 1.9 GB AWS Budget
    ram = fr03["ram_benchmark"]
    modes = [
        "Mode A\nCo-Loaded\nDefault",
        "Mode B\nIn-Proc\nLOW_RAM=1",
        "Mode C-1\nSubproc\nYOLO Worker",
        "Mode C-2\nSubproc\nDepth Worker",
    ]
    rss_vals = [
        ram["mode_a_coloaded_default"]["peak_rss_mb"],
        ram["mode_b_inproc_sequential_low_ram"]["peak_rss_mb"],
        ram["mode_c_subprocess_isolated"]["worker1_yolo"]["worker_rss_mb"],
        ram["mode_c_subprocess_isolated"]["worker2_depth"]["worker_rss_mb"],
    ]
    lats = [
        f"{ram['mode_a_coloaded_default']['cold_latency_s']:.2f}s cold\n({ram['mode_a_coloaded_default']['second_call_latency_s']:.2f}s warm)",
        f"{ram['mode_b_inproc_sequential_low_ram']['cold_latency_s']:.2f}s cold\n({ram['mode_b_inproc_sequential_low_ram']['second_call_latency_s']:.2f}s warm)",
        f"{ram['mode_c_subprocess_isolated']['worker1_yolo']['elapsed_s']:.2f}s\nworker",
        f"{ram['mode_c_subprocess_isolated']['worker2_depth']['elapsed_s']:.2f}s\n(5.92s wall)",
    ]
    colors = ["#c53030", "#dd6b20", "#2f855a", "#2b6cb0"]
    bars = ax2.bar(np.arange(len(modes)), rss_vals, width=0.52, color=colors, zorder=3)
    ax2.axhline(1900.0, color="#1a202c", linestyle="--", linewidth=1.3, label="AWS CPU Budget (1,900 MB)", zorder=4)

    for bar, val, lat in zip(bars, rss_vals, lats):
        ax2.text(
            bar.get_x() + bar.get_width() / 2.0,
            val + 20.0,
            f"{val:,.0f} MB",
            ha="center",
            va="bottom",
            fontsize=8.2,
            fontweight="bold",
        )
        ax2.text(
            bar.get_x() + bar.get_width() / 2.0,
            val * 0.52,
            lat,
            ha="center",
            va="center",
            fontsize=7.6,
            fontweight="bold",
            color="white",
        )

    ax2.set_xticks(np.arange(len(modes)))
    ax2.set_xticklabels(modes)
    ax2.set_ylabel("Measured Peak OS RSS (MB)")
    ax2.set_title("(b) Track 2 3-Mode Memory Budget Audit (depthtest_distortion)")
    ax2.set_ylim(0.0, 2220.0)
    ax2.grid(axis="y", alpha=0.25, zorder=0)
    ax2.legend(loc="upper right", frameon=True, framealpha=0.94)

    for ext in ("png", "pdf"):
        fig.savefig(FIG_DIR / f"fig11_tier12_vision_ram_and_e2e.{ext}", bbox_inches="tight")
    plt.close(fig)


def main() -> int:
    FIG_DIR.mkdir(parents=True, exist_ok=True)
    fr01 = json.loads((EXP_DIR / "tier12_fr01_audit.json").read_text(encoding="utf-8"))
    fr03 = json.loads((EXP_DIR / "tier12_fr03_audit.json").read_text(encoding="utf-8"))
    fr04 = json.loads((EXP_DIR / "tier12_fr04_audit.json").read_text(encoding="utf-8"))
    e2e = json.loads((EXP_DIR / "tier12_e2e_propagation.json").read_text(encoding="utf-8"))

    make_fig10(fr01, fr04)
    make_fig11(fr03, e2e)
    print("Generated fig10 and fig11 (.png and .pdf) in", FIG_DIR)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
