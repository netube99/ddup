"""ML inference runtime: ONNX session cache, panel batch scoring, holding scoring."""
import logging

import numpy as np
import pandas as pd

from btcore.ml import scaler as ml_scaler
from btcore.ml.spec import SCOPE_PANEL, ModelSpec
from btcore.types import bar_get

logger = logging.getLogger(__name__)
_sessions: dict[str, object] = {}


def _get_session(artifact: str):
    if artifact not in _sessions:
        try:
            import onnxruntime as rt
        except ImportError as exc:
            raise RuntimeError("缺少 onnxruntime —— uv pip install onnxruntime") from exc
        _sessions[artifact] = rt.InferenceSession(artifact, providers=["CPUExecutionProvider"])
    return _sessions[artifact]


def _apply_scaler(spec: ModelSpec, arr: np.ndarray) -> np.ndarray:
    if not spec.scaler_mean:
        return arr
    if len(spec.scaler_mean) != arr.shape[1]:
        raise RuntimeError(
            f"模型 {spec.name} scaler 维度 {len(spec.scaler_mean)} != 特征维度 {arr.shape[1]}"
        )
    return ml_scaler.standardize(
        arr, np.asarray(spec.scaler_mean, dtype=np.float32),
        np.asarray(spec.scaler_std, dtype=np.float32),
    )


def _run_batch(spec: ModelSpec, arr: np.ndarray) -> np.ndarray:
    arr = _apply_scaler(spec, arr.astype(np.float32, copy=False))
    sess = _get_session(spec.artifact)
    outs = sess.run(None, {sess.get_inputs()[0].name: arr})
    if isinstance(raw := (outs[1] if len(outs) > 1 else outs[0]), np.ndarray):
        return (raw[:, 1] if raw.ndim == 2 and raw.shape[1] > 1 else raw.ravel()).astype(np.float64)
    raise RuntimeError(f"模型 {spec.name} ONNX 输出形态不支持: {type(raw)}")


def _xs_transform(scores: pd.Series, transform: str, grouped: bool) -> pd.Series:
    if scores.empty or transform == "none":
        return scores
    tgt = scores.groupby(level="trade_date", sort=False) if grouped else scores
    if transform == "xs_rank":
        return tgt.rank(pct=True)
    if transform == "xs_zscore":
        if grouped:
            std = tgt.transform("std")
            return ((scores - tgt.transform("mean")) / std.where(std > 1e-10)).fillna(0.0)
        return (scores - scores.mean()) / s if (s := scores.std()) > 1e-10 else scores * 0.0
    return scores


def apply_post_transform_flat(scores: pd.Series, transform: str) -> pd.Series:
    """Apply cross-sectional post-transform to a flat Series of holding scores."""
    return _xs_transform(scores, transform, grouped=False)


def materialize_predictions(bars_df: pd.DataFrame, specs: list[ModelSpec]) -> None:
    """Batch-infer panel-scope models and write ml_<name> columns in place."""
    for spec in specs:
        if spec.scope != SCOPE_PANEL:
            continue
        cols = spec.features + spec.raw_features
        if missing := [c for c in cols if c not in bars_df.columns]:
            raise ValueError(f"模型 {spec.name} 特征列未物化: {missing}")
        feats = bars_df[cols].astype(np.float64).to_numpy()
        scores = _xs_transform(
            pd.Series(_run_batch(spec, feats), index=bars_df.index), spec.post_transform, True
        )
        scores[np.isnan(feats).mean(axis=1) > 0.5] = np.nan
        bars_df[spec.column] = scores
        logger.debug("模型 %s 物化完成: %d 行 (%s)", spec.name, len(scores), spec.post_transform)


def compute_state_features(names: list[str], bar: dict, holding) -> dict[str, float]:
    """Compute account-state features shared by training replay and live inference."""
    out: dict[str, float] = {}
    for n in names:
        if n == "hold_days":
            out[n] = float(holding.holding_days)
        elif n == "ret_from_entry":
            close, ep = bar_get(bar, "close", 0.0), holding.entry_price
            out[n] = (float(close) / ep - 1.0) if (close and ep > 0) else 0.0
        else:
            raise ValueError(f"未知 state feature: {n!r}")
    return out


def assemble_feature_value(state: dict, bar, name: str) -> tuple[float, bool]:
    """Resolve one feature (state -> bar -> NaN) and return (value, is_missing)."""
    v = state.get(name)
    if v is None:
        v = bar_get(bar, name, None)
    if v is None:
        return np.nan, True
    return (np.nan, True) if (f := float(v)) != f else (f, False)


def _feature_vector(spec: ModelSpec, bar: dict, holding) -> tuple[np.ndarray, int]:
    st = compute_state_features(spec.state_features, bar, holding)
    pairs = [assemble_feature_value(st, bar, n) for n in spec.feature_order]
    return np.array([v for v, _ in pairs], dtype=np.float32), sum(m for _, m in pairs)


def holding_scores_batch(spec: ModelSpec, bars: list[dict], holdings: list) -> list[float | None]:
    """Batch-infer holding-scope scores; rows with >50% missing features return None."""
    if not bars:
        return []
    vecs = [_feature_vector(spec, b, h) for b, h in zip(bars, holdings)]
    scores = _run_batch(spec, np.stack([v for v, _ in vecs]))
    return [None if cnt > len(v) * 0.5 else float(s) for s, (v, cnt) in zip(scores, vecs)]


def holding_score(spec: ModelSpec, bar: dict, holding) -> float | None:
    """Single-holding convenience wrapper around holding_scores_batch."""
    return holding_scores_batch(spec, [bar], [holding])[0]
