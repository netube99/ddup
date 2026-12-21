"""Time-ordered ML training with embargo for XGBoost panel and holding models."""
import logging
import warnings
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from btcore.ml import metrics as ml_metrics
from btcore.ml import scaler as ml_scaler

logger = logging.getLogger(__name__)
_XGB_BASE = dict(
    n_estimators=300, learning_rate=0.05, subsample=0.8,
    colsample_bytree=0.8, random_state=42, early_stopping_rounds=30,
)


@dataclass
class TrainResult:
    model: object
    scaler_mean: list[float] = field(default_factory=list)
    scaler_std: list[float] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    n_train: int = 0
    n_test: int = 0


def time_split_masks(
    dates: pd.Series, horizon: int, test_ratio: float = 0.2
) -> tuple[np.ndarray, np.ndarray]:
    """Chronological split with embargo; returns (train_mask, test_mask)."""
    uniq = np.sort(dates.unique())
    boundary = int(len(uniq) * (1 - test_ratio))
    if (cut := boundary - horizon) < 1:
        raise ValueError(f"交易日数 {len(uniq)} 不足以在 horizon={horizon} 下切分")
    return (dates <= uniq[cut - 1]).to_numpy(), (dates >= uniq[boundary]).to_numpy()


def _fit_scaler(x_train: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    x = np.where(np.isinf(x_train), np.nan, x_train)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        mean, std = np.nanmean(x, axis=0), np.nanstd(x, axis=0)
    return np.where(np.isnan(mean), 0.0, mean), np.where(np.isnan(std) | (std < 1e-10), 1.0, std)


def _scale(x: np.ndarray, mean: np.ndarray, std: np.ndarray) -> np.ndarray:
    return ml_scaler.standardize(x, mean, std)


def _split_train_val(dates: pd.Series, val_ratio: float = 0.15) -> tuple[np.ndarray, np.ndarray]:
    uniq = np.sort(dates.unique())
    val_start = uniq[int(len(uniq) * (1 - val_ratio))]
    return (dates < val_start).to_numpy(), (dates >= val_start).to_numpy()


def _fit_pipeline(x_all: np.ndarray, y_all: np.ndarray, dates: pd.Series, horizon: int, mk_model):
    tr_m, te_m = time_split_masks(dates, horizon)
    mean, std = _fit_scaler(x_all[tr_m])
    x_s = _scale(x_all, mean, std)
    x_tr, y_tr = x_s[tr_m], y_all[tr_m]
    fit_m, val_m = _split_train_val(dates[tr_m])
    model = mk_model(y_tr)
    model.fit(x_tr[fit_m], y_tr[fit_m], eval_set=[(x_tr[val_m], y_tr[val_m])], verbose=False)
    logger.info("训练完成: best_iter=%d", model.best_iteration)
    return TrainResult(model, mean.tolist(), std.tolist(), {}, int(tr_m.sum()), int(te_m.sum())), (
        x_s, tr_m, te_m
    )


def train_panel(
    panel: pd.DataFrame, feature_cols: list[str], labels: pd.DataFrame, horizon: int
) -> TrainResult:
    """Train panel-scope XGBRegressor on cross-sectional forward return ranks."""
    from xgboost import XGBRegressor
    df = panel[feature_cols].join(labels).dropna(subset=["label"])
    if len(df) < 500:
        raise ValueError(f"训练样本过少: {len(df)}（需要 >= 500）")
    res, (x_s, _, te_m) = _fit_pipeline(
        df[feature_cols].astype(np.float64).to_numpy(), df["label"].to_numpy(),
        df.index.get_level_values("trade_date").to_series(), horizon,
        lambda _: XGBRegressor(max_depth=4, objective="reg:squarederror", **_XGB_BASE),
    )
    idx_te = df.index[te_m]
    pred = pd.Series(res.model.predict(x_s[te_m]), index=idx_te)
    ic = ml_metrics.daily_rank_ic(pred, pd.Series(df["label"].to_numpy()[te_m], index=idx_te))
    layered = ml_metrics.layered_returns(pred, df["fwd_ret"].loc[idx_te])
    res.metrics = {**ml_metrics.summarize_ic(ic), "layered": layered}
    logger.info(
        "测试集 IC: mean=%.4f icir=%.3f 多空=%.4f",
        res.metrics["ic_mean"], res.metrics["icir"], layered.get("long_short", 0.0),
    )
    return res


def train_guard(samples: pd.DataFrame, feature_cols: list[str], lookahead: int) -> TrainResult:
    """Train holding-scope XGBClassifier for trend-break risk scoring."""
    from sklearn.metrics import precision_score, recall_score, roc_auc_score
    from xgboost import XGBClassifier
    if len(samples) < 100:
        raise ValueError(f"训练样本过少: {len(samples)}（需要 >= 100）")
    if samples["label"].sum() < 20:
        raise ValueError(f"正样本过少: {int(samples['label'].sum())}（需要 >= 20）")
    y_all = samples["label"].to_numpy().astype(int)
    res, (x_s, tr_m, te_m) = _fit_pipeline(
        samples[feature_cols].astype(np.float64).to_numpy(), y_all, samples["trade_date"],
        lookahead, lambda y: XGBClassifier(
            max_depth=3, scale_pos_weight=float((y == 0).sum() / max((y == 1).sum(), 1)),
            eval_metric="logloss", **_XGB_BASE,
        ),
    )
    y_te, prob = y_all[te_m], res.model.predict_proba(x_s[te_m])[:, 1]
    pred_bin = (prob >= 0.5).astype(int)
    res.metrics = {
        "auc": float(roc_auc_score(y_te, prob)) if len(np.unique(y_te)) > 1 else 0.0,
        "precision@0.5": float(precision_score(y_te, pred_bin, zero_division=0)),
        "recall@0.5": float(recall_score(y_te, pred_bin, zero_division=0)),
        "pos_rate_train": float(y_all[tr_m].mean()),
    }
    logger.info(
        "测试集: AUC=%.3f precision=%.3f recall=%.3f",
        res.metrics["auc"], res.metrics["precision@0.5"], res.metrics["recall@0.5"],
    )
    return res
