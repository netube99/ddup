"""策略构造层：YAML 文件加载与程序化 build_strategy 构建。"""

import importlib
import logging
from pathlib import Path

import yaml

from btcore.factors.library import load_library, resolve_closure, resolve_spec
from btcore.filters import resolve_index_universe
from btcore.ml.spec import SCOPE_HOLDING, SCOPE_PANEL, parse_models
from btcore.strategy import Strategy
from btcore.strategy_tools import _CONDITION_KEYS as _CONDITION_KEYS
from btcore.strategy_tools import validate_conditions as _validate_conditions

logger = logging.getLogger(__name__)
_KNOWN_FILTER_KEYS = {
    "exclude_st", "exclude_new_stock", "exclude_boards", "exclude_industries",
    "min_price", "exclude_loss", "index_universe", "factor_universe",
}
_KNOWN_YAML_KEYS = {
    "name", "strategy", "config", "factor_library", "factor_specs",
    "filter_rules", "conditions", "models",
}
_UNIVERSE_HOOKS = (
    ("index_universe", "get_universe",
     "index_universe 已开启但 backend 未提供 get_index_members，白名单规则不生效"),
    ("factor_universe", "get_factor_universe",
     "factor_universe 已配置但 backend 未提供 get_index_members，因子计算域不生效，回退为交易域"),
)


def _chk(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


def build_strategy(
    cls: type[Strategy], config: dict, *,
    factor_specs: list[dict] | None = None, filter_rules: dict | None = None,
    factor_library: str | dict | None = None, models: dict | None = None,
    strategy_dir: str = "",
) -> Strategy:
    """用 Python dict 构造策略实例并挂接因子闭包、ML 模型与宇宙钩子。"""
    config = dict(config)
    if config.get("conditions"):
        config["conditions"] = _validate_conditions(config["conditions"])
    lib = (factor_library if isinstance(factor_library, dict)
           else load_library() if factor_library is None else load_library(factor_library))
    model_specs = parse_models(models, strategy_dir) if models else []
    holding_cols = {m.column for m in model_specs if m.scope == SCOPE_HOLDING}
    all_cols = holding_cols | {m.column for m in model_specs if m.scope == SCOPE_PANEL}
    by_name = {m.name: m for m in model_specs}
    for rule in (config.get("conditions") or {}).get("model_exit") or []:
        m = by_name.get(rule["model"])
        _chk(m is not None,
             f"conditions.model_exit 引用未声明的模型 {rule['model']!r}: 已声明 {sorted(by_name)}")
        if m.post_transform != "none":
            logger.warning("conditions.model_exit 引用模型 %s 的 post_transform=%s，建议 none",
                           m.name, m.post_transform)
    factor_specs = (list(getattr(cls, "FACTOR_SPECS", None) or [])
                    if factor_specs is None else factor_specs)
    filter_rules = (dict(getattr(cls, "FILTER_RULES", None) or {})
                    if filter_rules is None else filter_rules)
    specs = _resolve_factor_specs(factor_specs or [], lib, all_cols)
    bad = {s["name"] for s in specs if s["name"].startswith("ml_")} & holding_cols
    _chk(not bad, f"factor_specs 引用了 holding scope 模型列 {sorted(bad)}，不能参与评分")
    seen = {s["name"] for s in specs}
    for fn in dict.fromkeys(fn for m in model_specs for fn in m.features if fn not in seen):
        specs.append(resolve_spec({"factor": fn, "materialize_only": True}, lib))
    closure = [s["name"] for s in specs if not s["name"].startswith("ml_")]
    nodes = (resolve_closure(closure, lib) if closure else {}) if specs else None
    _check_factor_conflicts(specs, cls)
    rules = _validate_filter_rules(filter_rules or {})
    if model_specs:
        config["models_meta"] = [m.run_summary() for m in model_specs]
    strategy = cls(config=config, factor_specs=specs, filter_rules=rules)
    if nodes is not None:
        strategy.FACTOR_NODES = nodes
    if model_specs:
        strategy.MODEL_SPECS = model_specs
        if raw_feats := {f for m in model_specs for f in m.raw_features}:
            strategy.REQUIRED_FIELDS = sorted(set(strategy.REQUIRED_FIELDS) | raw_feats)
        from btcore.ml import conditions as ml_conditions
        ml_conditions.register()
    for rule_key, hook_name, warn_text in _UNIVERSE_HOOKS:
        _attach_universe(strategy, rules, rule_key, hook_name, warn_text)
    return strategy


def load_strategy(path: str) -> Strategy:
    """加载 YAML 策略文件并委托 build_strategy 构造 Strategy 实例。"""
    with open(path, encoding="utf-8") as f:
        doc = yaml.safe_load(f)
    _chk(isinstance(doc, dict), f"策略 YAML 必须是 mapping: {path}")
    for key in doc:
        if key not in _KNOWN_YAML_KEYS:
            logger.warning("YAML 顶层未知键 %r（已忽略）：%s", key, path)
    parent, lib = Path(path).parent, doc.get("factor_library")
    lib_path = str(parent / lib) if lib and not Path(lib).is_absolute() else (lib or None)
    config = dict(doc.get("config") or {})
    if doc.get("conditions"):
        config["conditions"] = doc["conditions"]
    return build_strategy(
        _resolve_class(doc.get("strategy"), path), config,
        factor_specs=doc.get("factor_specs"), filter_rules=doc.get("filter_rules"),
        factor_library=lib_path, models=doc.get("models"), strategy_dir=str(parent),
    )


def _attach_universe(strategy: Strategy, filter_rules: dict, rule_key: str,
                     hook_name: str, warn_text: str) -> None:
    codes = filter_rules.get(rule_key)
    if not codes or getattr(type(strategy), hook_name) is not getattr(Strategy, hook_name):
        return
    codes, warned = list(codes), False

    def universe_hook(provider, start: str, end: str) -> list[str] | None:
        nonlocal warned
        if not hasattr(provider.backend, "get_index_members"):
            if not warned:
                warned = True
                logger.warning(warn_text)
            return None
        return resolve_index_universe(provider.backend, codes, start, end)

    setattr(strategy, hook_name, universe_hook)


def _resolve_class(spec, path: str) -> type:
    _chk(bool(spec) and isinstance(spec, str) and ":" in spec,
         f"策略 YAML 缺少必填键 strategy（格式 module:Class）: {path}")
    mod_name, cls_name = spec.split(":", 1)
    try:
        cls = getattr(importlib.import_module(mod_name), cls_name)
    except (ImportError, AttributeError) as exc:
        raise ValueError(f"无法导入策略类 {spec}: {exc}") from exc
    _chk(isinstance(cls, type) and issubclass(cls, Strategy),
         f"{spec} 不是 btcore.strategy.Strategy 的子类")
    return cls


def _resolve_factor_specs(specs: list, library: dict,
                          ml_columns: frozenset | set = frozenset()) -> list[dict]:
    _chk(isinstance(specs, list), "factor_specs 必须是 list")
    resolved = []
    for i, spec in enumerate(specs):
        _chk(isinstance(spec, dict), f"factor_specs[{i}] 必须是 mapping: {spec!r}")
        try:
            raw = dict(spec)
            if "name" in raw and "factor" not in raw:
                raw["factor"] = raw.pop("name")
            name = raw.get("factor", "")
            if isinstance(name, str) and name.startswith("ml_"):
                _chk(name in ml_columns,
                     f"引用了未声明的模型列 {name!r}——models 节中没有对应的 panel 模型")
                for flag in ("ascending", "materialize_only"):
                    _chk(isinstance(raw.get(flag, False), bool),
                         f"factor_specs 条目 {flag} 必须是 bool: {raw.get(flag)!r}")
                resolved.append({"name": name, "weight": float(raw.get("weight", 1.0)),
                                 "ascending": raw.get("ascending", False),
                                 "materialize_only": raw.get("materialize_only", False)})
            else:
                resolved.append(resolve_spec(raw, library))
        except ValueError as exc:
            raise ValueError(f"factor_specs[{i}]: {exc}") from exc
    scoring = [s for s in resolved if not s.get("materialize_only")]
    _chk(not scoring or sum(s["weight"] for s in scoring) > 0,
         f"factor_specs 评分因子权重和必须为正: {[(s['name'], s['weight']) for s in scoring]}")
    return resolved


def _validate_filter_rules(rules: dict) -> dict:
    _chk(isinstance(rules, dict), "filter_rules 必须是 dict")
    for key in rules:
        if key not in _KNOWN_FILTER_KEYS:
            logger.warning("filter_rules 含未知键 %r，StockFilter 将忽略", key)
    for key in ("index_universe", "factor_universe"):
        codes = rules.get(key)
        _chk(codes is None or (isinstance(codes, list)
                               and all(isinstance(c, str) and c.strip() for c in codes)),
             f"filter_rules.{key} 必须是非空字符串列表: {codes!r}")
    return dict(rules)


def _check_factor_conflicts(specs: list[dict], strategy_cls: type) -> None:
    scoring = {s["name"] for s in specs if not s.get("materialize_only")}
    if both := scoring & {s["name"] for s in specs if s.get("materialize_only")}:
        logger.warning("因子交叉冲突: %s 同时标记为评分因子和仅物化因子", sorted(both))
    if (cf := getattr(strategy_cls, "CONDITION_FACTORS", None)) is None:
        return
    cf = set(cf)
    if overlap := scoring & cf:
        logger.warning("entry/exit 因子冲突: %s 同时用于评分和退出条件判断", sorted(overlap))
    if unreg := cf - {s["name"] for s in specs}:
        logger.warning("CONDITION_FACTORS 引用未登记因子: %s 不在 factor_specs 中", sorted(unreg))
