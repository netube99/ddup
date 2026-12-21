"""ModelSpec: parse and validate strategy YAML `models` entries and meta v3."""
import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)
META_VERSION = 3
SCOPE_PANEL, SCOPE_HOLDING = "panel", "holding"
SUPPORTED_STATE_FEATURES = ("hold_days", "ret_from_entry")
POST_TRANSFORMS = ("none", "xs_rank", "xs_zscore")


def _resolve_path(raw: str, base: str) -> Path:
    p = Path(raw)
    return (Path(base) / p) if (not p.is_absolute() and base) else p


def _validate_features(name: str, d: dict, meta: dict) -> tuple[list, list, list]:
    mf, yf = meta.get("features") or {}, d.get("features") or {}
    if mf:
        feats, raw = list(mf.get("factors", [])), list(mf.get("raw", []))
        if yf and (list(yf.get("factors", [])) != feats or list(yf.get("raw", [])) != raw):
            raise ValueError(f"models.{name} YAML 内联 features 与 meta 不一致（以 meta 为准）")
    elif yf:
        feats, raw = list(yf.get("factors", [])), list(yf.get("raw", []))
    else:
        raise ValueError(f"models.{name} 无特征契约（meta 缺失且 YAML 未内联 features）")
    if not feats and not raw:
        raise ValueError(f"models.{name} 特征列表为空")
    state = list(meta.get("state_features", yf.get("state", [])))
    if bad := [s for s in state if s not in SUPPORTED_STATE_FEATURES]:
        raise ValueError(f"models.{name} 不支持的 state_features: {bad}")
    return feats, raw, state


@dataclass
class ModelSpec:
    """Intent-neutral runtime contract for a single ML model."""
    name: str
    artifact: str
    features: list[str]
    raw_features: list[str] = field(default_factory=list)
    state_features: list[str] = field(default_factory=list)
    post_transform: str = "none"
    scaler_mean: list[float] = field(default_factory=list)
    scaler_std: list[float] = field(default_factory=list)
    meta: dict = field(default_factory=dict, repr=False)

    @property
    def column(self) -> str:
        return f"ml_{self.name}"

    @property
    def scope(self) -> str:
        return SCOPE_HOLDING if self.state_features else SCOPE_PANEL

    @property
    def feature_order(self) -> list[str]:
        return self.features + self.raw_features + self.state_features

    @classmethod
    def from_dict(
        cls, name: str, d: dict, strategy_dir: str = "", *, require_meta: bool = True
    ) -> "ModelSpec":
        """Build and validate a ModelSpec from YAML config and meta JSON."""
        if not isinstance(d, dict):
            raise ValueError(f"models.{name} 必须是 mapping: {d!r}")
        if not d.get("artifact"):
            raise ValueError(f"models.{name} 缺少必填键 artifact")
        p = _resolve_path(d["artifact"], strategy_dir).resolve()
        yf = d.get("features") or {}
        inline = any(yf.get(k) for k in ("factors", "raw", "state"))
        if not p.exists() and (require_meta or not inline):
            raise ValueError(f"models.{name} artifact 不存在: {p}")
        if p.suffix != ".onnx":
            raise ValueError(f"models.{name} artifact 必须是 .onnx 文件: {p}")
        meta_arg = d.get("meta")
        mp = _resolve_path(meta_arg, strategy_dir) if meta_arg else p.with_suffix(".meta.json")
        meta: dict = {}
        if mp.exists():
            meta = json.loads(mp.read_text(encoding="utf-8"))
            if (ver := meta.get("version")) != META_VERSION:
                raise ValueError(
                    f"models.{name} meta 版本 {ver!r} 不受支持，需要 version={META_VERSION}: {mp}"
                )
        elif require_meta:
            raise ValueError(f"models.{name} 缺少 meta 文件: {mp}")
        if (exp_sha := meta.get("artifact_sha256")) and p.exists():
            with open(p, "rb") as f:
                act_sha = hashlib.file_digest(f, "sha256").hexdigest()
            if act_sha != exp_sha:
                raise ValueError(
                    f"models.{name} artifact_sha256 不一致"
                    f"（meta={str(exp_sha)[:12]}…, 文件={act_sha[:12]}…）: {p}"
                )
        if "role" in d:
            logger.warning("models.%s 的 role 键已废弃（scope 自动推导），忽略", name)
        feats, raw, state = _validate_features(name, d, meta)
        if (pt := meta.get("post_transform", "none")) not in POST_TRANSFORMS:
            raise ValueError(f"models.{name} 未知 post_transform {pt!r}")
        s_mean, s_std = list(meta.get("scaler_mean", [])), list(meta.get("scaler_std", []))
        n_feat = len(feats) + len(raw) + len(state)
        if meta and (not s_mean or not s_std):
            raise ValueError(f"models.{name} meta 缺少 scaler_mean/scaler_std")
        for key, arr in (("scaler_mean", s_mean), ("scaler_std", s_std)):
            if arr and len(arr) != n_feat:
                raise ValueError(f"models.{name} {key} 维度 {len(arr)} != {n_feat}")
        return cls(name, str(p), feats, raw, state, pt, s_mean, s_std, meta)

    def run_summary(self) -> dict:
        """Compact metadata summary written to runs.config_json."""
        return {"name": self.name, "scope": self.scope, "label": self.meta.get("label"),
                "train_window": self.meta.get("train_window"),
                "artifact_sha256": self.meta.get("artifact_sha256")}


def parse_models(models_raw: dict | None, strategy_dir: str = "") -> list[ModelSpec]:
    """Parse strategy YAML `models` mapping into validated ModelSpec objects."""
    if not models_raw:
        return []
    if not isinstance(models_raw, dict):
        raise ValueError(f"models 必须是 mapping: {models_raw!r}")
    return [ModelSpec.from_dict(n, d, strategy_dir) for n, d in models_raw.items()]
