"""策略编写工具：截面整理、因子加权评分与声明式条件单构建。"""

import pandas as pd

from btcore.types import bar_get

_CONDITION_KEYS = frozenset({"stop_loss_pct", "take_profit_pct", "trailing_pct", "model_exit"})


def _check_unit_float(value, label: str) -> None:
    if not isinstance(value, (int, float)) or not 0 < value < 1:
        raise ValueError(f"{label} 必须是 (0,1) 内的数值: {value!r}")


def validate_conditions(rules: dict) -> dict:
    """校验 conditions 声明式规则顶层键与取值范围，返回浅拷贝。"""
    if not isinstance(rules, dict):
        raise ValueError("conditions 必须是 dict")
    for key, value in rules.items():
        if key not in _CONDITION_KEYS:
            raise ValueError(f"未知 conditions 键 {key!r}，支持: {sorted(_CONDITION_KEYS)}")
        if key == "model_exit":
            if not isinstance(value, list):
                raise ValueError("conditions.model_exit 必须是 list")
            for i, rule in enumerate(value):
                if not isinstance(rule, dict) or "model" not in rule:
                    raise ValueError(f"conditions.model_exit[{i}] 必须是含 model 键的 mapping")
                lbl = f"conditions.model_exit[{i}].threshold"
                _check_unit_float(rule.get("threshold", 0.5), lbl)
        else:
            _check_unit_float(value, f"conditions.{key}")
    return dict(rules)


def bars_to_df(bars: dict) -> pd.DataFrame:
    return pd.DataFrame.from_dict(bars, orient="index") if bars else pd.DataFrame()


def eval_factor_specs(df: pd.DataFrame, factor_specs: list[dict]) -> tuple[pd.DataFrame, pd.Series]:
    """按 FACTOR_SPECS 读取物化因子列并合成加权百分比排名得分。"""
    factor_df = pd.DataFrame(index=df.index)
    score = pd.Series(0.0, index=df.index)
    total_w, has_scoring = 0.0, False
    for spec in factor_specs or []:
        name = spec["name"]
        if name not in df.columns:
            raise ValueError(f"因子列 {name!r} 不在截面数据里——引擎未物化（缺少 FACTOR_NODES？）")
        factor_df[name] = df[name]
        if spec.get("materialize_only"):
            continue
        has_scoring = True
        w = float(spec.get("weight", 1.0))
        rk = df[name].rank(pct=True, ascending=not spec.get("ascending", False))
        score = score + rk.fillna(0.0) * w
        total_w += w
    if total_w > 0:
        return factor_df, score / total_w
    if has_scoring:
        raise ValueError(f"factor_specs 评分因子权重和必须为正（得到 {total_w}）")
    return factor_df, pd.Series(1.0, index=df.index)


class ConditionBuilder:
    """将 YAML conditions 声明翻译为条件单，并跟踪移动止盈最高价。"""

    def __init__(self, rules: dict):
        self._rules = validate_conditions(rules or {})
        self._high: dict[str, float] = {}

    def calc(self, symbol, entry_price, bar, holding_days) -> list[dict]:
        rules = self._rules
        if not rules:
            return []
        conds = []
        if "stop_loss_pct" in rules:
            conds.append({"type": "STOP_LOSS", "price": entry_price * (1 - rules["stop_loss_pct"])})
        if "take_profit_pct" in rules:
            tp = entry_price * (1 + rules["take_profit_pct"])
            conds.append({"type": "TAKE_PROFIT", "price": tp})
        if "trailing_pct" in rules:
            close = bar_get(bar, "close", entry_price) or entry_price
            self._high[symbol] = high = max(self._high.get(symbol, entry_price), close)
            conds.append({"type": "TRAILING_TP", "price": high * (1 - rules["trailing_pct"])})
        for rule in rules.get("model_exit") or []:
            model = rule["model"]
            score = bar_get(bar, f"ml_{model}")
            if score is not None and score >= float(rule.get("threshold", 0.5)):
                conds.append({"type": "ML_EXIT", "model": model, "score": round(float(score), 4)})
        return conds

    def rescale(self, symbol: str, scale: float) -> None:
        if symbol in self._high:
            self._high[symbol] *= scale

    def prune(self, live_symbols) -> None:
        live = set(live_symbols)
        for symbol in list(self._high):
            if symbol not in live:
                del self._high[symbol]
