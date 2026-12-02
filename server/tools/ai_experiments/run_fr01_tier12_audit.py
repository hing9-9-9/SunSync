"""Track 1 (FR-01.4) Tier 1 + Tier 2 Quantitative Audit Simulation.

Uses the leakage-free archived KMA GK2A + Open-Meteo datasets (train Oct 5-28,
validation Oct 29-30, diagnostic Oct 31-Nov 1, frozen final test Nov 2-5) and
the frozen V1 artifact (`fr01_kma_quantile_v1`) to compute:

1. Exact parity verification against Table 3 / Table IV of the blog/report.
2. Smart Persistence baseline & Forecast Skill Scores (MAE / RMSE / Bias).
3. Proper probabilistic metrics: P10/P50/P90 Pinball, Mean Quantile Score,
   Weighted Interval Score (WIS), 80% Winkler Score, Piecewise-Linear 3Q CRPS.
4. Time-series residual & coverage autocorrelation, Bartlett n_eff,
   Circular Block Bootstrap 95% PICP confidence intervals, and day-by-day coverage.
5. Exact Linear Programming (HiGHS) verification vs L-BFGS-B.
6. Nonlinear Quantile Regression baselines (Poly+Hinge Basis LP-QR and GBDT-QR)
   trained strictly on Train, selected on Validation, and evaluated on Final Test.
7. Zero-leakage Split CQR (DNI-space & clear-sky-factor-space) and
   Causal Online Adaptive Conformal Inference (ACI) across horizon 10/30/60 min.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from scipy.optimize import linprog
from scipy.sparse import csc_matrix, hstack, eye

WORKSPACE_ROOT = Path(__file__).resolve().parents[3]
BACKEND_DIR = WORKSPACE_ROOT / "server" / "backend"
for entry in (BACKEND_DIR, WORKSPACE_ROOT / "server"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from app.nowcast.kma_final_test import evaluate_final_rows
from app.nowcast.kma_linear_model import (
    DEFAULT_WEIGHT_BOUNDS,
    LinearQuantileRegressor,
    enforce_monotonic_quantiles,
)
from app.nowcast.kma_model_artifact import LoadedQuantileArtifact, load_model_bundle
from app.nowcast.kma_model_dataset import (
    ALLOWED_HORIZON_MINUTES,
    ModelDatasetRow,
    build_model_dataset,
    load_kma_points,
    load_open_meteo_points,
    parse_utc,
    split_development_rows,
    validate_no_leakage,
)
from engine.fr01.models import Site

DEFAULT_SCRATCH_FR01 = Path(
    "/Users/heegyeong/.gemini/antigravity/brain/b6e6c07a-1097-4a2a-8701-98a9217b584f/scratch/tier12_audit/fr01"
)
DEFAULT_OUTPUT = WORKSPACE_ROOT / "docs" / "experiments" / "tier12_fr01_audit.json"
SEOUL_SITE = Site(37.5714, 126.9658, "Asia/Seoul")


# ---------------------------------------------------------------------------
# Metrics Helpers
# ---------------------------------------------------------------------------


def pinball_loss(y: np.ndarray, q_pred: np.ndarray, tau: float) -> float:
    err = y - q_pred
    return float(np.mean(np.maximum(tau * err, (tau - 1.0) * err)))


def winkler_score(y: np.ndarray, lower: np.ndarray, upper: np.ndarray, alpha: float = 0.20) -> float:
    width = upper - lower
    penalty = (2.0 / alpha) * (np.maximum(lower - y, 0.0) + np.maximum(y - upper, 0.0))
    return float(np.mean(width + penalty))


def piecewise_3q_crps(
    y: np.ndarray,
    q10: np.ndarray,
    q50: np.ndarray,
    q90: np.ndarray,
    upper_bound: np.ndarray,
) -> float:
    """Compute CRPS via 99-point quantile integration on interpolated/clipped 3Q distribution."""
    taus = np.linspace(0.01, 0.99, 99, dtype=np.float64)
    # Piecewise linear interpolation from (0, q0) -> (0.1, q10) -> (0.5, q50) -> (0.9, q90) -> (1.0, q100)
    # Tails are clamped cleanly within physical limits [0, upper_bound].
    q0 = np.clip(q10 - 0.25 * (q50 - q10), 0.0, q10)
    q100 = np.clip(q90 + 0.25 * (q90 - q50), q90, upper_bound)

    total = np.zeros_like(y, dtype=np.float64)
    for tau in taus:
        if tau <= 0.10:
            w = tau / 0.10
            q_tau = q0 + w * (q10 - q0)
        elif tau <= 0.50:
            w = (tau - 0.10) / 0.40
            q_tau = q10 + w * (q50 - q10)
        elif tau <= 0.90:
            w = (tau - 0.50) / 0.40
            q_tau = q50 + w * (q90 - q50)
        else:
            w = (tau - 0.90) / 0.10
            q_tau = q90 + w * (q100 - q90)
        err = y - q_tau
        total += 2.0 * np.maximum(tau * err, (tau - 1.0) * err)
    return float(np.mean(total / len(taus)))


def smart_persistence_dni(rows: list[ModelDatasetRow] | tuple[ModelDatasetRow, ...]) -> np.ndarray:
    k_origin = np.asarray(
        [
            min(1.05, max(0.0, r.kma_dni_prior_W_m2 / max(1e-6, r.clear_sky_dni_origin_W_m2)))
            for r in rows
        ],
        dtype=np.float64,
    )
    c_target = np.asarray([r.clear_sky_dni_target_W_m2 for r in rows], dtype=np.float64)
    return k_origin * c_target


def eval_band_metrics(
    y: np.ndarray,
    p10: np.ndarray,
    p50: np.ndarray,
    p90: np.ndarray,
    clear_sky_target: np.ndarray,
    sp_pred: np.ndarray,
    om_pred: np.ndarray,
) -> dict[str, Any]:
    err_v1 = p50 - y
    err_sp = sp_pred - y
    err_om = om_pred - y

    mae_v1 = float(np.mean(np.abs(err_v1)))
    rmse_v1 = float(np.sqrt(np.mean(err_v1**2)))
    bias_v1 = float(np.mean(err_v1))

    mae_sp = float(np.mean(np.abs(err_sp)))
    rmse_sp = float(np.sqrt(np.mean(err_sp**2)))
    bias_sp = float(np.mean(err_sp))

    mae_om = float(np.mean(np.abs(err_om)))
    rmse_om = float(np.sqrt(np.mean(err_om**2)))
    bias_om = float(np.mean(err_om))

    l10 = pinball_loss(y, p10, 0.10)
    l50 = pinball_loss(y, p50, 0.50)
    l90 = pinball_loss(y, p90, 0.90)
    mean_pb = (l10 + l50 + l90) / 3.0
    wis80 = 2.0 * mean_pb
    wink80 = winkler_score(y, p10, p90, 0.20)
    crps3q = piecewise_3q_crps(y, p10, p50, p90, 1.05 * clear_sky_target)

    cov = (y >= p10) & (y <= p90)
    picp = float(np.mean(cov))
    width = float(np.mean(p90 - p10))

    return {
        "row_count": int(len(y)),
        "p50": {"mae_W_m2": mae_v1, "rmse_W_m2": rmse_v1, "bias_W_m2": bias_v1},
        "smart_persistence": {"mae_W_m2": mae_sp, "rmse_W_m2": rmse_sp, "bias_W_m2": bias_sp},
        "open_meteo": {"mae_W_m2": mae_om, "rmse_W_m2": rmse_om, "bias_W_m2": bias_om},
        "skill_vs_sp": {
            "mae_skill_pct": float((1.0 - mae_v1 / mae_sp) * 100.0) if mae_sp > 0 else 0.0,
            "rmse_skill_pct": float((1.0 - rmse_v1 / rmse_sp) * 100.0) if rmse_sp > 0 else 0.0,
        },
        "skill_vs_om": {
            "mae_skill_pct": float((1.0 - mae_v1 / mae_om) * 100.0) if mae_om > 0 else 0.0,
            "rmse_skill_pct": float((1.0 - rmse_v1 / rmse_om) * 100.0) if rmse_om > 0 else 0.0,
        },
        "probabilistic": {
            "p10_pinball_W_m2": l10,
            "p50_pinball_W_m2": l50,
            "p90_pinball_W_m2": l90,
            "mean_pinball_3q_W_m2": mean_pb,
            "wis_80_W_m2": wis80,
            "winkler_80_W_m2": wink80,
            "crps_3q_W_m2": crps3q,
            "picp_p10_p90": picp,
            "mean_interval_width_W_m2": width,
        },
    }


def autocorrelation_and_bootstrap(
    rows: tuple[ModelDatasetRow, ...],
    y: np.ndarray,
    p10: np.ndarray,
    p50: np.ndarray,
    p90: np.ndarray,
    block_len: int = 6,
    n_boot: int = 10000,
    seed: int = 42,
) -> dict[str, Any]:
    """Compute adjacent-step autocorrelation, Bartlett n_eff, and circular block bootstrap CIs."""
    times = [parse_utc(r.prediction_origin_utc, field="origin") for r in rows]
    res = p50 - y
    cov = ((y >= p10) & (y <= p90)).astype(np.float64)

    # Adjacent pairs within <= 20 min (ignoring night gaps)
    idx_a: list[int] = []
    idx_b: list[int] = []
    for i in range(len(times) - 1):
        if (times[i + 1] - times[i]).total_seconds() <= 1200.0:
            idx_a.append(i)
            idx_b.append(i + 1)

    def _lag1(series: np.ndarray) -> float:
        if len(idx_a) < 5:
            return 0.0
        a = series[idx_a]
        b = series[idx_b]
        va = a - np.mean(a)
        vb = b - np.mean(b)
        denom = float(np.sqrt(np.sum(va**2) * np.sum(vb**2)))
        return float(np.sum(va * vb) / denom) if denom > 1e-12 else 0.0

    rho1_res = _lag1(res)
    rho1_cov = _lag1(cov)
    n = len(y)
    n_eff_res = float(n * (1.0 - max(0.0, rho1_res)) / (1.0 + max(0.0, rho1_res)))
    n_eff_cov = float(n * (1.0 - max(0.0, rho1_cov)) / (1.0 + max(0.0, rho1_cov)))

    # Circular block bootstrap (block_len=6 -> 60 min contiguous chunk)
    rng = np.random.default_rng(seed)
    n_blocks = int(math.ceil(n / block_len))
    starts = rng.integers(0, n, size=(n_boot, n_blocks))
    offsets = np.arange(block_len)
    indices = (starts[:, :, None] + offsets[None, None, :]) % n
    flat_idx = indices.reshape(n_boot, -1)[:, :n]
    boot_picp = np.mean(cov[flat_idx], axis=1)
    ci_low, ci_high = np.percentile(boot_picp, [2.5, 97.5])

    # Day-by-day breakdown (UTC date)
    by_day: dict[str, list[int]] = defaultdict(list)
    for i, r in enumerate(rows):
        day = r.prediction_origin_utc[:10]
        by_day[day].append(i)
    day_stats = {}
    for day, d_idx in sorted(by_day.items()):
        d_cov = cov[d_idx]
        d_mae = float(np.mean(np.abs(res[d_idx])))
        day_stats[day] = {
            "n": len(d_idx),
            "picp": float(np.mean(d_cov)),
            "mae_W_m2": d_mae,
        }

    return {
        "n": int(n),
        "lag1_autocorr_residual": rho1_res,
        "lag1_autocorr_coverage_indicator": rho1_cov,
        "bartlett_n_eff_residual": n_eff_res,
        "bartlett_n_eff_coverage": n_eff_cov,
        "block_bootstrap_len": block_len,
        "block_bootstrap_draws": n_boot,
        "picp_mean": float(np.mean(cov)),
        "picp_block_boot_ci95": [float(ci_low), float(ci_high)],
        "per_day": day_stats,
    }


# ---------------------------------------------------------------------------
# Exact LP (HiGHS) Quantile Regression Solver
# ---------------------------------------------------------------------------


def fit_quantile_lp_highs(
    x: np.ndarray,
    y: np.ndarray,
    tau: float,
    bounds: Sequence[tuple[float, float]],
    l1_penalty: float = 0.0,
) -> tuple[np.ndarray, float]:
    """Solve min_{w} mean(pinball(y - Xw, tau)) + l1_penalty * sum |w_j| via HiGHS LP."""
    n, d = x.shape
    inv_n = 1.0 / float(n)
    # Variables: [w_pos (d), w_neg (d), u (n), v (n)] with w = w_pos - w_neg
    # If l1_penalty == 0, we can solve directly over [w (d), u (n), v (n)].
    if l1_penalty <= 0.0:
        c = np.concatenate(
            [
                np.zeros(d, dtype=np.float64),
                np.full(n, tau * inv_n, dtype=np.float64),
                np.full(n, (1.0 - tau) * inv_n, dtype=np.float64),
            ]
        )
        A_eq = hstack([csc_matrix(x), eye(n, format="csc"), -eye(n, format="csc")], format="csc")
        var_bounds = list(bounds) + [(0.0, None)] * (2 * n)
        res = linprog(c=c, A_eq=A_eq, b_eq=y, bounds=var_bounds, method="highs")
        if not res.success:
            raise RuntimeError(f"HiGHS LP failed: {res.message}")
        w = np.asarray(res.x[:d], dtype=np.float64)
        obj = float(np.mean(np.maximum(tau * (y - x @ w), (tau - 1.0) * (y - x @ w))))
        return w, obj

    # Regularized case: w_j = w_pos_j - w_neg_j (intercept j=0 unpenalized)
    pen_vec = np.full(d, l1_penalty, dtype=np.float64)
    pen_vec[0] = 0.0
    c = np.concatenate(
        [
            pen_vec,
            pen_vec,
            np.full(n, tau * inv_n, dtype=np.float64),
            np.full(n, (1.0 - tau) * inv_n, dtype=np.float64),
        ]
    )
    A_eq = hstack(
        [csc_matrix(x), -csc_matrix(x), eye(n, format="csc"), -eye(n, format="csc")],
        format="csc",
    )
    pos_bounds = []
    neg_bounds = []
    for lb, ub in bounds:
        pos_bounds.append((max(0.0, lb), max(0.0, ub) if ub is not None else None))
        neg_bounds.append((max(0.0, -ub) if ub is not None else 0.0, max(0.0, -lb)))
    var_bounds = pos_bounds + neg_bounds + [(0.0, None)] * (2 * n)
    res = linprog(c=c, A_eq=A_eq, b_eq=y, bounds=var_bounds, method="highs")
    if not res.success:
        raise RuntimeError(f"Regularized HiGHS LP failed: {res.message}")
    w = np.asarray(res.x[:d] - res.x[d : 2 * d], dtype=np.float64)
    obj = float(np.mean(np.maximum(tau * (y - x @ w), (tau - 1.0) * (y - x @ w))))
    return w, obj


# ---------------------------------------------------------------------------
# Nonlinear Quantile Baselines (Poly+Hinge Basis LP-QR and Pure-NumPy GBDT-QR)
# ---------------------------------------------------------------------------


def build_nonlinear_features(rows: tuple[ModelDatasetRow, ...]) -> np.ndarray:
    """Create deterministic polynomial + piecewise-hinge basis from causal origin features."""
    x_prior = np.asarray([r.direct_prior_factor for r in rows], dtype=np.float64)
    k_om = np.asarray([r.open_meteo_factor for r in rows], dtype=np.float64)
    t_cloud = np.asarray([r.cloud_transmittance for r in rows], dtype=np.float64)
    sin_el = np.asarray([math.sin(math.radians(r.solar_elevation_origin_deg)) for r in rows])
    cos_zen_ratio = np.asarray(
        [r.clear_sky_dni_target_W_m2 / max(1e-6, r.clear_sky_dni_origin_W_m2) for r in rows]
    )
    cols = [
        np.ones_like(x_prior),
        x_prior,
        k_om,
        t_cloud,
        sin_el,
        cos_zen_ratio,
        x_prior**2,
        t_cloud**2,
        x_prior * t_cloud,
        x_prior * k_om,
        np.maximum(0.0, x_prior - 0.5),
        np.maximum(0.0, x_prior - 0.8),
        np.maximum(0.0, t_cloud - 0.3),
        np.maximum(0.0, t_cloud - 0.7),
    ]
    return np.column_stack(cols)


@dataclass
class _TreeNode:
    is_leaf: bool
    value: float = 0.0
    feature_idx: int = -1
    threshold: float = 0.0
    left: _TreeNode | None = None
    right: _TreeNode | None = None


class QuantileTree:
    """Small depth-limited CART tree for Pinball GBDT."""

    def __init__(self, max_depth: int = 3, min_samples_leaf: int = 15) -> None:
        self.max_depth = max_depth
        self.min_samples_leaf = min_samples_leaf
        self.root: _TreeNode | None = None

    def fit(self, X: np.ndarray, pseudo_grad: np.ndarray, residual: np.ndarray, tau: float) -> None:
        idx = np.arange(len(X))
        self.root = self._build(X, pseudo_grad, residual, idx, depth=0, tau=tau)

    def _leaf_value(self, residual: np.ndarray, idx: np.ndarray, tau: float) -> float:
        return float(np.quantile(residual[idx], tau))

    def _build(
        self,
        X: np.ndarray,
        g: np.ndarray,
        residual: np.ndarray,
        idx: np.ndarray,
        depth: int,
        tau: float,
    ) -> _TreeNode:
        if depth >= self.max_depth or len(idx) < 2 * self.min_samples_leaf:
            return _TreeNode(is_leaf=True, value=self._leaf_value(residual, idx, tau))

        n_cur = len(idx)
        g_cur = g[idx]
        total_sum = float(np.sum(g_cur))
        best_gain = 1e-12
        best_feat = -1
        best_thr = 0.0
        best_left_mask = None

        parent_score = (total_sum * total_sum) / n_cur
        for f in range(X.shape[1]):
            vals = X[idx, f]
            order = np.argsort(vals, kind="mergesort")
            s_vals = vals[order]
            s_g = g_cur[order]
            cum_g = np.cumsum(s_g)
            # Valid split indices: [min_samples_leaf - 1, n_cur - min_samples_leaf - 1]
            # and strict value change s_vals[k] < s_vals[k+1]
            valid_end = n_cur - self.min_samples_leaf
            for k in range(self.min_samples_leaf - 1, valid_end):
                if s_vals[k] >= s_vals[k + 1] - 1e-12:
                    continue
                n_l = k + 1
                n_r = n_cur - n_l
                sum_l = float(cum_g[k])
                sum_r = total_sum - sum_l
                gain = (sum_l * sum_l) / n_l + (sum_r * sum_r) / n_r - parent_score
                if gain > best_gain:
                    best_gain = gain
                    best_feat = f
                    best_thr = 0.5 * float(s_vals[k] + s_vals[k + 1])

        if best_feat == -1:
            return _TreeNode(is_leaf=True, value=self._leaf_value(residual, idx, tau))

        left_mask = X[idx, best_feat] <= best_thr
        left_node = self._build(X, g, residual, idx[left_mask], depth + 1, tau)
        right_node = self._build(X, g, residual, idx[~left_mask], depth + 1, tau)
        return _TreeNode(
            is_leaf=False,
            feature_idx=best_feat,
            threshold=best_thr,
            left=left_node,
            right=right_node,
        )

    def predict(self, X: np.ndarray) -> np.ndarray:
        assert self.root is not None
        out = np.empty(len(X), dtype=np.float64)
        for i in range(len(X)):
            node = self.root
            while not node.is_leaf:
                if X[i, node.feature_idx] <= node.threshold:
                    assert node.left is not None
                    node = node.left
                else:
                    assert node.right is not None
                    node = node.right
            out[i] = node.value
        return out


class GBDTQuantileRegressor:
    """Gradient-boosted decision trees minimizing exact pinball loss with val early stopping."""

    def __init__(
        self,
        tau: float,
        max_trees: int = 120,
        lr: float = 0.05,
        max_depth: int = 3,
        min_samples_leaf: int = 15,
    ) -> None:
        self.tau = tau
        self.max_trees = max_trees
        self.lr = lr
        self.max_depth = max_depth
        self.min_samples_leaf = min_samples_leaf
        self.init_val: float = 0.0
        self.trees: list[QuantileTree] = []
        self.best_n_trees: int = 0

    def fit(
        self,
        X_train: np.ndarray,
        y_train: np.ndarray,
        X_val: np.ndarray,
        y_val: np.ndarray,
    ) -> int:
        self.init_val = float(np.quantile(y_train, self.tau))
        pred_tr = np.full(len(y_train), self.init_val, dtype=np.float64)
        pred_val = np.full(len(y_val), self.init_val, dtype=np.float64)

        best_val_loss = pinball_loss(y_val, np.clip(pred_val, 0.0, 1.05), self.tau)
        self.best_n_trees = 0
        all_trees: list[QuantileTree] = []

        for step in range(1, self.max_trees + 1):
            residual = y_train - pred_tr
            # Negative gradient of pinball loss wrt prediction
            pseudo_grad = np.where(residual > 0.0, self.tau, np.where(residual < 0.0, self.tau - 1.0, 0.0))
            tree = QuantileTree(max_depth=self.max_depth, min_samples_leaf=self.min_samples_leaf)
            tree.fit(X_train, pseudo_grad, residual, self.tau)
            pred_tr += self.lr * tree.predict(X_train)
            pred_val += self.lr * tree.predict(X_val)
            all_trees.append(tree)

            val_loss = pinball_loss(y_val, np.clip(pred_val, 0.0, 1.05), self.tau)
            if val_loss < best_val_loss - 1e-6:
                best_val_loss = val_loss
                self.best_n_trees = step

        self.trees = all_trees[: self.best_n_trees]
        return self.best_n_trees

    def predict_raw(self, X: np.ndarray) -> np.ndarray:
        pred = np.full(len(X), self.init_val, dtype=np.float64)
        for tree in self.trees:
            pred += self.lr * tree.predict(X)
        return pred


# ---------------------------------------------------------------------------
# Conformalized Quantile Regression (Split CQR & Causal Online ACI)
# ---------------------------------------------------------------------------


def split_cqr_evaluate(
    y_val: np.ndarray,
    p10_val: np.ndarray,
    p90_val: np.ndarray,
    c_val: np.ndarray,
    y_test: np.ndarray,
    p10_test: np.ndarray,
    p50_test: np.ndarray,
    p90_test: np.ndarray,
    c_test: np.ndarray,
    sp_test: np.ndarray,
    om_test: np.ndarray,
    alpha: float = 0.20,
) -> dict[str, Any]:
    """Compute Split CQR in both W/m^2 space and dimensionless clear-sky factor k space."""
    n_val = len(y_val)
    q_level = min(1.0, math.ceil((n_val + 1) * (1.0 - alpha)) / float(n_val))

    # 1. W/m^2 space
    scores_w = np.maximum(p10_val - y_val, y_val - p90_val)
    q_corr_w = float(np.quantile(scores_w, q_level, method="higher"))
    p10_cqr_w = np.clip(p10_test - q_corr_w, 0.0, 1.05 * c_test)
    p90_cqr_w = np.clip(p90_test + q_corr_w, p50_test, 1.05 * c_test)
    p10_cqr_w = np.minimum(p10_cqr_w, p50_test)
    m_w = eval_band_metrics(y_test, p10_cqr_w, p50_test, p90_cqr_w, c_test, sp_test, om_test)

    # 2. Factor k space (scales with clear-sky irradiance!)
    k_val = y_val / np.maximum(1e-6, c_val)
    k10_val = p10_val / np.maximum(1e-6, c_val)
    k90_val = p90_val / np.maximum(1e-6, c_val)
    scores_k = np.maximum(k10_val - k_val, k_val - k90_val)
    q_corr_k = float(np.quantile(scores_k, q_level, method="higher"))

    k10_test = p10_test / np.maximum(1e-6, c_test)
    k50_test = p50_test / np.maximum(1e-6, c_test)
    k90_test = p90_test / np.maximum(1e-6, c_test)
    p10_cqr_k = np.minimum(np.clip(k10_test - q_corr_k, 0.0, 1.05), k50_test) * c_test
    p90_cqr_k = np.maximum(np.clip(k90_test + q_corr_k, 0.0, 1.05), k50_test) * c_test
    m_k = eval_band_metrics(y_test, p10_cqr_k, p50_test, p90_cqr_k, c_test, sp_test, om_test)

    return {
        "alpha": alpha,
        "finite_sample_quantile_level": q_level,
        "dni_space": {
            "q_correction_W_m2": q_corr_w,
            "final_test": m_w["probabilistic"],
        },
        "factor_space": {
            "q_correction_factor": q_corr_k,
            "final_test": m_k["probabilistic"],
        },
    }


def causal_online_aci_evaluate(
    stream_rows: list[ModelDatasetRow],
    stream_y: np.ndarray,
    stream_p10: np.ndarray,
    stream_p50: np.ndarray,
    stream_p90: np.ndarray,
    stream_c: np.ndarray,
    eval_mask: np.ndarray,
    sp_eval: np.ndarray,
    om_eval: np.ndarray,
    gamma: float = 0.05,
    alpha_target: float = 0.20,
    min_init_scores: int = 20,
) -> dict[str, Any]:
    """Run strictly causal Online Adaptive Conformal Inference across chronological stream.

    At step i (origin t_i), only rows j < i with valid_time_j <= origin_i have realized
    conformity scores available for calibration and alpha updates (zero target leakage).
    """
    origins = [parse_utc(r.prediction_origin_utc, field="origin") for r in stream_rows]
    valids = [parse_utc(r.valid_time_utc, field="valid") for r in stream_rows]

    k_y = stream_y / np.maximum(1e-6, stream_c)
    k10 = stream_p10 / np.maximum(1e-6, stream_c)
    k50 = stream_p50 / np.maximum(1e-6, stream_c)
    k90 = stream_p90 / np.maximum(1e-6, stream_c)
    scores_k = np.maximum(k10 - k_y, k_y - k90)

    n = len(stream_rows)
    out_p10 = stream_p10.copy()
    out_p90 = stream_p90.copy()

    alpha_t = alpha_target
    next_to_realize = 0
    realized_scores: list[float] = []
    alpha_history: list[float] = []

    for i in range(n):
        origin_i = origins[i]
        # Release any earlier forecast whose target timestamp has already arrived by origin_i
        while next_to_realize < i and valids[next_to_realize] <= origin_i:
            j = next_to_realize
            realized_scores.append(float(scores_k[j]))
            # Measure whether the issued ACI interval for step j covered y_j
            err_j = 1.0 if (k_y[j] < (out_p10[j] / stream_c[j]) - 1e-9 or k_y[j] > (out_p90[j] / stream_c[j]) + 1e-9) else 0.0
            if len(realized_scores) > min_init_scores:
                alpha_t = min(0.50, max(0.01, alpha_t + gamma * (alpha_target - err_j)))
            next_to_realize += 1

        if len(realized_scores) >= min_init_scores:
            q_level = min(1.0, max(0.0, 1.0 - alpha_t))
            # Recent rolling window up to last 96 realized daylight observations
            window = realized_scores[-96:]
            q_corr_k = float(np.quantile(window, q_level))
            adj_k10 = min(k50[i], max(0.0, k10[i] - q_corr_k))
            adj_k90 = max(k50[i], min(1.05, k90[i] + q_corr_k))
            out_p10[i] = adj_k10 * stream_c[i]
            out_p90[i] = adj_k90 * stream_c[i]
        alpha_history.append(alpha_t)

    m_eval = eval_band_metrics(
        stream_y[eval_mask],
        out_p10[eval_mask],
        stream_p50[eval_mask],
        out_p90[eval_mask],
        stream_c[eval_mask],
        sp_eval,
        om_eval,
    )
    return {
        "gamma": gamma,
        "alpha_target": alpha_target,
        "final_test_alpha_mean": float(np.mean(np.asarray(alpha_history)[eval_mask])),
        "final_test": m_eval["probabilistic"],
    }


# ---------------------------------------------------------------------------
# Main Audit Driver
# ---------------------------------------------------------------------------


def run_audit(scratch_fr01: Path, output_path: Path) -> dict[str, Any]:
    dev_kma = load_kma_points(scratch_fr01 / "dev_kma_gk2a.csv", assume_dsr_w_m2=True)
    dev_om = load_open_meteo_points(scratch_fr01 / "dev_open_meteo_runs.csv")
    fin_kma = load_kma_points(scratch_fr01 / "final_kma_gk2a.csv", assume_dsr_w_m2=True)
    fin_om = load_open_meteo_points(scratch_fr01 / "final_open_meteo_runs.csv")

    bundle = load_model_bundle(BACKEND_DIR / "app" / "nowcast" / "model_artifacts" / "fr01_kma_quantile_v1")

    expected_counts = {
        10: (97, 180, 62.29, 73.16),
        30: (91, 168, 83.62, 122.30),
        60: (82, 151, 117.43, 177.54),
    }

    horizons_out: dict[str, Any] = {}
    for horizon in ALLOWED_HORIZON_MINUTES:
        dev_built = build_model_dataset(dev_kma, dev_om, SEOUL_SITE, horizon_minutes=horizon, dsr_unit_assumed=True)
        validate_no_leakage(dev_built.rows)
        splits = split_development_rows(dev_built.rows)

        fin_built = build_model_dataset(fin_kma, fin_om, SEOUL_SITE, horizon_minutes=horizon, dsr_unit_assumed=True)
        validate_no_leakage(fin_built.rows)

        model = bundle[horizon]
        _, val_native = evaluate_final_rows(model, splits.validation)
        _, fin_native = evaluate_final_rows(model, fin_built.rows)

        # Parity assertions against README Table 3
        exp_val_n, exp_fin_n, exp_val_mae, exp_fin_mae = expected_counts[horizon]
        assert len(splits.validation) == exp_val_n, (horizon, len(splits.validation), exp_val_n)
        assert len(fin_built.rows) == exp_fin_n, (horizon, len(fin_built.rows), exp_fin_n)
        assert abs(val_native["p50"]["mae_W_m2"] - exp_val_mae) < 0.02, (horizon, val_native["p50"]["mae_W_m2"])
        assert abs(fin_native["p50"]["mae_W_m2"] - exp_fin_mae) < 0.02, (horizon, fin_native["p50"]["mae_W_m2"])

        def _predict_v1(rows_seq: tuple[ModelDatasetRow, ...]) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
            X = np.asarray([r.features() for r in rows_seq], dtype=np.float64)
            f = model.predict_factors(X)
            c = np.asarray([r.clear_sky_dni_target_W_m2 for r in rows_seq], dtype=np.float64)
            y = np.asarray([r.reference_dni_W_m2 for r in rows_seq], dtype=np.float64)
            sp = smart_persistence_dni(rows_seq)
            om = np.asarray([r.open_meteo_dni_W_m2 for r in rows_seq], dtype=np.float64)
            return y, f["p10"] * c, f["p50"] * c, f["p90"] * c, c, sp, om

        y_tr, p10_tr, p50_tr, p90_tr, c_tr, sp_tr, om_tr = _predict_v1(splits.train)
        y_va, p10_va, p50_va, p90_va, c_va, sp_va, om_va = _predict_v1(splits.validation)
        y_fi, p10_fi, p50_fi, p90_fi, c_fi, sp_fi, om_fi = _predict_v1(fin_built.rows)

        v1_val_metrics = eval_band_metrics(y_va, p10_va, p50_va, p90_va, c_va, sp_va, om_va)
        v1_fin_metrics = eval_band_metrics(y_fi, p10_fi, p50_fi, p90_fi, c_fi, sp_fi, om_fi)
        ac_boot_val = autocorrelation_and_bootstrap(splits.validation, y_va, p10_va, p50_va, p90_va)
        ac_boot_fin = autocorrelation_and_bootstrap(fin_built.rows, y_fi, p10_fi, p50_fi, p90_fi)

        # ------------------------------------------------------------------
        # Tier 2.1: Exact HiGHS LP vs L-BFGS-B Verification
        # ------------------------------------------------------------------
        X_tr = np.asarray([r.features() for r in splits.train], dtype=np.float64)
        k_tr = np.asarray([r.reference_dni_factor for r in splits.train], dtype=np.float64)
        X_va = np.asarray([r.features() for r in splits.validation], dtype=np.float64)
        X_fi = np.asarray([r.features() for r in fin_built.rows], dtype=np.float64)

        lp_weights: dict[str, list[float]] = {}
        max_w_diff = 0.0
        max_obj_diff = 0.0
        lp_raw_va: dict[float, np.ndarray] = {}
        lp_raw_fi: dict[float, np.ndarray] = {}
        for q_label, q_val in (("p10", 0.10), ("p50", 0.50), ("p90", 0.90)):
            w_lp, obj_lp = fit_quantile_lp_highs(X_tr, k_tr, q_val, DEFAULT_WEIGHT_BOUNDS)
            w_lbfgs = np.asarray(model.models[q_label].weights_, dtype=np.float64)
            obj_lbfgs = pinball_loss(k_tr, X_tr @ w_lbfgs, q_val)
            max_w_diff = max(max_w_diff, float(np.max(np.abs(w_lp - w_lbfgs))))
            max_obj_diff = max(max_obj_diff, float(abs(obj_lp - obj_lbfgs)))
            lp_weights[q_label] = [round(float(v), 6) for v in w_lp]
            lp_raw_va[q_val] = X_va @ w_lp
            lp_raw_fi[q_val] = X_fi @ w_lp

        lp_f_va = enforce_monotonic_quantiles(lp_raw_va[0.10], lp_raw_va[0.50], lp_raw_va[0.90])
        lp_f_fi = enforce_monotonic_quantiles(lp_raw_fi[0.10], lp_raw_fi[0.50], lp_raw_fi[0.90])
        lp_fin_metrics = eval_band_metrics(
            y_fi, lp_f_fi[0] * c_fi, lp_f_fi[1] * c_fi, lp_f_fi[2] * c_fi, c_fi, sp_fi, om_fi
        )

        # ------------------------------------------------------------------
        # Tier 2.2: Nonlinear Model Comparisons (Poly+Hinge LP-QR & GBDT-QR)
        # ------------------------------------------------------------------
        Xnl_tr = build_nonlinear_features(splits.train)
        Xnl_va = build_nonlinear_features(splits.validation)
        Xnl_fi = build_nonlinear_features(fin_built.rows)
        nl_bounds = [(-2.0, 2.0)] * Xnl_tr.shape[1]

        poly_raw_tr: dict[float, np.ndarray] = {}
        poly_raw_va: dict[float, np.ndarray] = {}
        poly_raw_fi: dict[float, np.ndarray] = {}
        poly_chosen_l1: dict[str, float] = {}
        for q_label, q_val in (("p10", 0.10), ("p50", 0.50), ("p90", 0.90)):
            best_l1 = 0.005
            best_w = None
            best_val_pb = float("inf")
            for lam in (0.0, 0.002, 0.005, 0.01, 0.02):
                w_cand, _ = fit_quantile_lp_highs(Xnl_tr, k_tr, q_val, nl_bounds, l1_penalty=lam)
                val_pb = pinball_loss(y_va, np.clip(Xnl_va @ w_cand, 0.0, 1.05) * c_va, q_val)
                if val_pb < best_val_pb:
                    best_val_pb = val_pb
                    best_l1 = lam
                    best_w = w_cand
            assert best_w is not None
            poly_chosen_l1[q_label] = best_l1
            poly_raw_tr[q_val] = Xnl_tr @ best_w
            poly_raw_va[q_val] = Xnl_va @ best_w
            poly_raw_fi[q_val] = Xnl_fi @ best_w

        poly_f_tr = enforce_monotonic_quantiles(poly_raw_tr[0.10], poly_raw_tr[0.50], poly_raw_tr[0.90])
        poly_f_va = enforce_monotonic_quantiles(poly_raw_va[0.10], poly_raw_va[0.50], poly_raw_va[0.90])
        poly_f_fi = enforce_monotonic_quantiles(poly_raw_fi[0.10], poly_raw_fi[0.50], poly_raw_fi[0.90])
        poly_tr_metrics = eval_band_metrics(y_tr, poly_f_tr[0] * c_tr, poly_f_tr[1] * c_tr, poly_f_tr[2] * c_tr, c_tr, sp_tr, om_tr)
        poly_va_metrics = eval_band_metrics(y_va, poly_f_va[0] * c_va, poly_f_va[1] * c_va, poly_f_va[2] * c_va, c_va, sp_va, om_va)
        poly_fi_metrics = eval_band_metrics(y_fi, poly_f_fi[0] * c_fi, poly_f_fi[1] * c_fi, poly_f_fi[2] * c_fi, c_fi, sp_fi, om_fi)

        # GBDT-QR (strictly fitted on Train, n_trees selected on Val)
        k_va = np.asarray([r.reference_dni_factor for r in splits.validation], dtype=np.float64)
        gbdt_raw_tr: dict[float, np.ndarray] = {}
        gbdt_raw_va: dict[float, np.ndarray] = {}
        gbdt_raw_fi: dict[float, np.ndarray] = {}
        gbdt_trees_used: dict[str, int] = {}
        for q_label, q_val in (("p10", 0.10), ("p50", 0.50), ("p90", 0.90)):
            gbdt = GBDTQuantileRegressor(q_val, max_trees=120, lr=0.05, max_depth=3, min_samples_leaf=15)
            n_used = gbdt.fit(Xnl_tr[:, 1:], k_tr, Xnl_va[:, 1:], k_va)
            gbdt_trees_used[q_label] = n_used
            gbdt_raw_tr[q_val] = gbdt.predict_raw(Xnl_tr[:, 1:])
            gbdt_raw_va[q_val] = gbdt.predict_raw(Xnl_va[:, 1:])
            gbdt_raw_fi[q_val] = gbdt.predict_raw(Xnl_fi[:, 1:])

        gbdt_f_tr = enforce_monotonic_quantiles(gbdt_raw_tr[0.10], gbdt_raw_tr[0.50], gbdt_raw_tr[0.90])
        gbdt_f_va = enforce_monotonic_quantiles(gbdt_raw_va[0.10], gbdt_raw_va[0.50], gbdt_raw_va[0.90])
        gbdt_f_fi = enforce_monotonic_quantiles(gbdt_raw_fi[0.10], gbdt_raw_fi[0.50], gbdt_raw_fi[0.90])
        gbdt_tr_metrics = eval_band_metrics(y_tr, gbdt_f_tr[0] * c_tr, gbdt_f_tr[1] * c_tr, gbdt_f_tr[2] * c_tr, c_tr, sp_tr, om_tr)
        gbdt_va_metrics = eval_band_metrics(y_va, gbdt_f_va[0] * c_va, gbdt_f_va[1] * c_va, gbdt_f_va[2] * c_va, c_va, sp_va, om_va)
        gbdt_fi_metrics = eval_band_metrics(y_fi, gbdt_f_fi[0] * c_fi, gbdt_f_fi[1] * c_fi, gbdt_f_fi[2] * c_fi, c_fi, sp_fi, om_fi)

        # ------------------------------------------------------------------
        # Tier 2.3: Split CQR & Causal Online ACI (on top of frozen V1!)
        # ------------------------------------------------------------------
        cqr_res = split_cqr_evaluate(
            y_va, p10_va, p90_va, c_va,
            y_fi, p10_fi, p50_fi, p90_fi, c_fi, sp_fi, om_fi,
            alpha=0.20,
        )

        # Chronological stream: validation + diagnostic + final_test
        stream_rows = list(splits.validation) + list(splits.diagnostic) + list(fin_built.rows)
        y_st, p10_st, p50_st, p90_st, c_st, _sp_st, _om_st = _predict_v1(tuple(stream_rows))
        n_before_fin = len(splits.validation) + len(splits.diagnostic)
        eval_mask = np.zeros(len(stream_rows), dtype=bool)
        eval_mask[n_before_fin:] = True

        aci_runs = {}
        for gamma in (0.03, 0.05, 0.10):
            aci_runs[f"gamma_{gamma:.2f}"] = causal_online_aci_evaluate(
                stream_rows, y_st, p10_st, p50_st, p90_st, c_st, eval_mask, sp_fi, om_fi, gamma=gamma
            )

        horizons_out[str(horizon)] = {
            "train_rows": len(splits.train),
            "validation_rows": len(splits.validation),
            "diagnostic_rows": len(splits.diagnostic),
            "final_test_rows": len(fin_built.rows),
            "validation": v1_val_metrics,
            "final_test": v1_fin_metrics,
            "autocorr_and_bootstrap": {
                "validation": ac_boot_val,
                "final_test": ac_boot_fin,
            },
            "lp_highs_verification": {
                "max_weight_abs_diff": max_w_diff,
                "max_train_pinball_diff": max_obj_diff,
                "lp_weights": lp_weights,
                "final_test": lp_fin_metrics,
            },
            "nonlinear_comparison": {
                "poly_hinge_lp": {
                    "l1_selected_on_val": poly_chosen_l1,
                    "train": poly_tr_metrics,
                    "validation": poly_va_metrics,
                    "final_test": poly_fi_metrics,
                },
                "gbdt_qr": {
                    "trees_selected_on_val": gbdt_trees_used,
                    "train": gbdt_tr_metrics,
                    "validation": gbdt_va_metrics,
                    "final_test": gbdt_fi_metrics,
                },
            },
            "conformal_calibration": {
                "split_cqr": cqr_res,
                "causal_online_aci": aci_runs,
            },
        }

    doc = {
        "schema_version": "1.0",
        "model_version": "fr01_kma_quantile_v1",
        "site": {"latitude_deg": SEOUL_SITE.latitude_deg, "longitude_deg": SEOUL_SITE.longitude_deg},
        "horizons": horizons_out,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return doc


def main() -> int:
    parser = argparse.ArgumentParser(description="Run FR-01 Tier 1+2 audit experiments.")
    parser.add_argument("--scratch-fr01", type=Path, default=DEFAULT_SCRATCH_FR01)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    doc = run_audit(args.scratch_fr01, args.output)
    print("WROTE", args.output)
    for h, hd in doc["horizons"].items():
        ft = hd["final_test"]
        ab = hd["autocorr_and_bootstrap"]["final_test"]
        lp = hd["lp_highs_verification"]
        cqr = hd["conformal_calibration"]["split_cqr"]
        aci = hd["conformal_calibration"]["causal_online_aci"]["gamma_0.05"]["final_test"]
        nl_poly = hd["nonlinear_comparison"]["poly_hinge_lp"]["final_test"]
        nl_gbdt = hd["nonlinear_comparison"]["gbdt_qr"]["final_test"]
        print(f"\n=== Horizon {h} min (Val={hd['validation_rows']}, Final={hd['final_test_rows']}) ===")
        print(f"  MAE: V1={ft['p50']['mae_W_m2']:.2f} | SP={ft['smart_persistence']['mae_W_m2']:.2f} (Skill={ft['skill_vs_sp']['mae_skill_pct']:+.1f}%) | OM={ft['open_meteo']['mae_W_m2']:.2f} (Skill={ft['skill_vs_om']['mae_skill_pct']:+.1f}%)")
        print(f"  RMSE: V1={ft['p50']['rmse_W_m2']:.2f} | SP={ft['smart_persistence']['rmse_W_m2']:.2f} (Skill={ft['skill_vs_sp']['rmse_skill_pct']:+.1f}%) | OM={ft['open_meteo']['rmse_W_m2']:.2f}")
        print(f"  Prob: Pinball(P10/P50/P90)={ft['probabilistic']['p10_pinball_W_m2']:.2f}/{ft['probabilistic']['p50_pinball_W_m2']:.2f}/{ft['probabilistic']['p90_pinball_W_m2']:.2f} | Winkler80={ft['probabilistic']['winkler_80_W_m2']:.2f} | CRPS3Q={ft['probabilistic']['crps_3q_W_m2']:.2f}")
        print(f"  PICP={ft['probabilistic']['picp_p10_p90']*100:.1f}% | rho1_res={ab['lag1_autocorr_residual']:.3f} (n_eff={ab['bartlett_n_eff_residual']:.1f}) | BlockBoot95%=[{ab['picp_block_boot_ci95'][0]*100:.1f}%, {ab['picp_block_boot_ci95'][1]*100:.1f}%]")
        print(f"  HiGHS LP vs L-BFGS-B: max_dw={lp['max_weight_abs_diff']:.2e}, max_dobj={lp['max_train_pinball_diff']:.2e}, LP_MAE={lp['final_test']['p50']['mae_W_m2']:.2f}")
        print(f"  Nonlinear Final MAE: PolyHinge={nl_poly['p50']['mae_W_m2']:.2f} (Wink={nl_poly['probabilistic']['winkler_80_W_m2']:.1f}, PICP={nl_poly['probabilistic']['picp_p10_p90']*100:.1f}%) | GBDT={nl_gbdt['p50']['mae_W_m2']:.2f} (Wink={nl_gbdt['probabilistic']['winkler_80_W_m2']:.1f}, PICP={nl_gbdt['probabilistic']['picp_p10_p90']*100:.1f}%)")
        print(f"  CQR-DNI: PICP={cqr['dni_space']['final_test']['picp_p10_p90']*100:.1f}%, W={cqr['dni_space']['final_test']['mean_interval_width_W_m2']:.1f}, Wink={cqr['dni_space']['final_test']['winkler_80_W_m2']:.1f}")
        print(f"  CQR-k  : PICP={cqr['factor_space']['final_test']['picp_p10_p90']*100:.1f}%, W={cqr['factor_space']['final_test']['mean_interval_width_W_m2']:.1f}, Wink={cqr['factor_space']['final_test']['winkler_80_W_m2']:.1f}")
        print(f"  ACI(0.05): PICP={aci['picp_p10_p90']*100:.1f}%, W={aci['mean_interval_width_W_m2']:.1f}, Wink={aci['winkler_80_W_m2']:.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
