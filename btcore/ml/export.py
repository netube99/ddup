"""ONNX export with atomic swap, meta v3 contract, and sklearn parity check."""
import hashlib
import json
import logging
import os
from pathlib import Path

import numpy as np

from btcore.ml import runtime as ml_runtime
from btcore.ml.spec import META_VERSION, ModelSpec
from btcore.ml.trainer import TrainResult

logger = logging.getLogger(__name__)


def _tree_meta(model) -> dict:
    if (best_it := getattr(model, "best_iteration", None)) is not None:
        return {"best_iteration": int(best_it), "n_trees": int(best_it) + 1}
    booster = getattr(model, "get_booster", None)
    rounds = getattr(booster(), "num_boosted_rounds", None) if callable(booster) else None
    return {"n_trees": int(rounds())} if callable(rounds) else {}


def export_model(
    result: TrainResult, spec: ModelSpec, out_path: str, *,
    label: dict, train_window: list[str], verify_rows: np.ndarray | None = None,
) -> tuple[str, str]:
    """Export trained model and meta v3 atomically; return (onnx_path, meta_path)."""
    from onnxmltools import convert_xgboost
    from onnxmltools.convert.common.data_types import FloatTensorType

    init_t = [("float_input", FloatTensorType([None, len(spec.feature_order)]))]
    blob = convert_xgboost(result.model, initial_types=init_t, target_opset=15).SerializeToString()
    out, meta_path = Path(out_path), Path(out_path).with_suffix(".meta.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "version": META_VERSION, "name": spec.name, "scope": spec.scope,
        "features": {"factors": list(spec.features), "raw": list(spec.raw_features)},
        "state_features": list(spec.state_features), "post_transform": spec.post_transform,
        "label": label, "train_window": list(train_window),
        "scaler_mean": list(result.scaler_mean), "scaler_std": list(result.scaler_std),
        "metrics": result.metrics, "n_train": result.n_train, "n_test": result.n_test,
        "artifact_sha256": hashlib.sha256(blob).hexdigest(), **_tree_meta(result.model),
    }
    tmp_onnx = out.with_name(f"{out.name}.tmp")
    tmp_meta = meta_path.with_name(f"{meta_path.name}.tmp")
    try:
        tmp_onnx.write_bytes(blob)
        tmp_meta.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
        if verify_rows is not None and len(verify_rows) > 0:
            ml_runtime._sessions.pop(str(tmp_onnx), None)
            _verify(spec, result, tmp_onnx, meta, verify_rows)
        os.replace(tmp_onnx, out)
        os.replace(tmp_meta, meta_path)
    except BaseException:
        tmp_onnx.unlink(missing_ok=True)
        tmp_meta.unlink(missing_ok=True)
        raise
    finally:
        ml_runtime._sessions.pop(str(tmp_onnx), None)
    ml_runtime._sessions.pop(str(out), None)
    logger.info("导出完成: %s (%d bytes)", out.name, out.stat().st_size)
    return str(out), str(meta_path)


def _verify(spec, result: TrainResult, path: Path, meta: dict, verify_rows: np.ndarray) -> None:
    rows = verify_rows[: min(32, len(verify_rows))].astype(np.float32)
    rs = ModelSpec(
        spec.name, str(path), list(spec.features), list(spec.raw_features),
        list(spec.state_features), "none", meta["scaler_mean"], meta["scaler_std"],
    )
    onnx_out, x = ml_runtime._run_batch(rs, rows), ml_runtime._apply_scaler(rs, rows)
    sk_out = result.model.predict_proba(x)[:, 1] if spec.state_features else result.model.predict(x)
    diff = float(np.max(np.abs(sk_out - onnx_out)))
    logger.info("ONNX 一致性校验: max diff=%.2e", diff)
    if diff > 1e-4:
        raise RuntimeError(f"ONNX 输出与 sklearn 不一致 (max diff={diff:.2e})——导出失败")
