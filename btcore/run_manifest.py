"""Build a bounded, versioned identity record for a backtest run."""

import dataclasses
import hashlib
import importlib.metadata
import inspect
import json
import logging
import math
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

from btcore.constants import COMMISSION_RATE, MIN_COMMISSION, STAMP_TAX_RATE, TRANSFER_FEE_RATE

logger = logging.getLogger(__name__)
MANIFEST_KEY, MANIFEST_VERSION = "_run_manifest", 1
_DEFAULTS = {
    "execution_price": "open", "slippage_ticks": 2, "condition_slippage_ticks": None,
    "order_volume_ratio": None, "quiet_skips": False, "ml_log": None,
    "commission_rate": COMMISSION_RATE, "min_commission": MIN_COMMISSION,
    "stamp_tax_rate": STAMP_TAX_RATE, "transfer_fee_rate": TRANSFER_FEE_RATE,
}
_DEPS = ("ddup", "numpy", "pandas", "duckdb", "PyYAML", "numexpr", "onnxruntime")
_SOURCE_ATTRS = ("db_path", "database_path", "data_path", "path")
_JSON_KW = {"ensure_ascii": False, "sort_keys": True, "separators": (",", ":")}


def build_run_manifest(strategy, *, initial_capital: float, max_positions: int,
                       benchmark: str | None, backend,
                       effective_config: dict | None = None) -> dict:
    """Capture effective declarations and content identities before strategy hooks run."""
    config = {**_DEFAULTS, **_normalize(strategy.config), "initial_capital": initial_capital,
              "max_positions": max_positions, "benchmark": benchmark,
              **_normalize(effective_config or {})}
    models = [{
        "name": s.name, "scope": s.scope,
        "artifact": {"path": str(p := Path(s.artifact)), "sha256": _sha256_file(p)},
        "features": _normalize(s.features), "raw_features": _normalize(s.raw_features),
        "state_features": _normalize(s.state_features), "post_transform": s.post_transform,
        "scaler_mean": _normalize(s.scaler_mean), "scaler_std": _normalize(s.scaler_std),
        "meta": _normalize(s.meta), "meta_sha256": _sha256_json(s.meta),
    } for s in (getattr(strategy, "MODEL_SPECS", None) or [])]
    cls = strategy.__class__
    try:
        src = Path(s).resolve() if (s := inspect.getsourcefile(cls)) else None
    except (TypeError, OSError):
        src = None
    nodes = _normalize(getattr(strategy, "FACTOR_NODES", None))
    manifest = {
        "schema_version": MANIFEST_VERSION, "effective_config": config,
        "factor_specs": _normalize(getattr(strategy, "FACTOR_SPECS", [])),
        "filter_rules": _normalize(getattr(strategy, "FILTER_RULES", {})),
        "factor_nodes": nodes, "factor_nodes_sha256": _sha256_json(nodes),
        "strategy": {"class": f"{cls.__module__}:{cls.__qualname__}",
                     "source": {"path": str(src), "sha256": _sha256_file(src)} if src else None},
        "code": {"git_commit": _git_commit(),
                 "engine_sha256": _sha256_file(Path(__file__).with_name("engine.py")),
                 "dependencies": _dependency_versions()},
        "models": models, "data_source": _data_source_identity(backend),
    }
    manifest["manifest_sha256"] = _sha256_json(manifest)
    return manifest


def serialize_run_config(strategy, initial_capital: float, max_positions: int,
                         benchmark: str | None, backend,
                         effective_config: dict | None = None) -> str:
    """Preserve legacy flat config fields and embed the versioned run manifest."""
    legacy = _normalize(strategy.config)
    if MANIFEST_KEY in legacy:
        raise ValueError(f"策略 config 保留键冲突: {MANIFEST_KEY}")
    legacy.update(initial_capital=initial_capital, max_positions=max_positions)
    legacy[MANIFEST_KEY] = build_run_manifest(
        strategy, initial_capital=initial_capital, max_positions=max_positions,
        benchmark=benchmark, backend=backend, effective_config=effective_config)
    try:
        return json.dumps(legacy, **_JSON_KW)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"运行配置不能序列化为 JSON: {exc}") from exc


def _normalize(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"运行配置包含非有限数值: {value!r}")
        return value
    if isinstance(value, (Path, date, datetime)):
        return value.isoformat() if isinstance(value, (date, datetime)) else str(value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _normalize(dataclasses.asdict(value))
    if callable(getattr(value, "item", None)):
        try:
            return _normalize(value.item())
        except (TypeError, ValueError):
            pass
    if isinstance(value, dict):
        if any(not isinstance(k, str) for k in value):
            raise ValueError("运行配置 mapping 的键必须是字符串")
        return {k: _normalize(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_normalize(v) for v in value]
    raise ValueError(f"运行配置包含不支持的值类型: {type(value).__name__}")


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _sha256_json(value: Any) -> str:
    return hashlib.sha256(json.dumps(_normalize(value), **_JSON_KW).encode("utf-8")).hexdigest()


def _git_commit() -> str | None:
    try:
        res = subprocess.run(["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parents[1],
                             capture_output=True, text=True, check=False, timeout=2)
        return res.stdout.strip() if res.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("无法读取 Git commit，运行清单将记录 null: %s", exc)
        return None


def _pkg_version(pkg: str) -> str | None:
    try:
        return importlib.metadata.version(pkg)
    except importlib.metadata.PackageNotFoundError:
        return None


def _dependency_versions() -> dict[str, str | None]:
    return {**{p: _pkg_version(p) for p in _DEPS}, "python": sys.version.split()[0]}


def _data_source_identity(backend) -> dict:
    src = next((v for a in _SOURCE_ATTRS
                if isinstance(v := getattr(backend, a, None), (str, Path))), None)
    snap, info = getattr(backend, "snapshot_id", None), None
    if src is not None:
        path = Path(src)
        try:
            stat = path.stat() if path.is_file() else None
        except OSError:
            stat = None
        info = {"path": str(path), "size_bytes": stat.st_size if stat else None,
                "mtime_ns": stat.st_mtime_ns if stat else None}
    strength = (("provider_snapshot" if snap else "unknown") if snap is not None
                else ("weak" if info is not None else "unknown"))
    return {"backend": f"{type(backend).__module__}:{type(backend).__qualname__}",
            "source": info, "snapshot_id": _normalize(snap) if snap is not None else None,
            "identity_strength": strength}
