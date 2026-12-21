"""Strategy layer backlog regressions (F-RSR-04/05/08/09/11/12)."""
import importlib
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
import yaml

from tests.conftest import make_account, make_bar

_SDIR = Path(__file__).resolve().parents[1] / "strategies"
ALL_CONFIGS = sorted(p for sub in ("examples", "selected", "exploring")
                     for p in (_SDIR / sub).glob("*/config.yaml"))


def test_no_duplicate_top_level_keys():
    for path in ALL_CONFIGS:
        with open(path, encoding="utf-8") as f:
            keys = [k.value for k, _ in yaml.compose(f).value]
        assert len(keys) == len(set(keys)), (
            f"{path}: 顶层键重复 {sorted({k for k in keys if keys.count(k) > 1})}")


@pytest.mark.parametrize("mod, cls", [
    ("strategies.examples.rolling_ranker.strategy", "RollingRanker"),
    ("strategies.examples.multi_model.strategy", "MultiModel"),
])
def test_take_profit_removal_keeps_stop_loss_adaptation(mod, cls):
    s = getattr(importlib.import_module(mod), cls)(config={})
    s._cond = SimpleNamespace(calc=lambda *a: [
        {"type": "TAKE_PROFIT", "price": 12.0}, {"type": "STOP_LOSS", "price": 9.4}])
    conds = s.calc_conditions("S1", 10.0, make_bar(pct_chg=0.01, turnover_rate=0.01), 1)
    assert not any(c["type"] == "TAKE_PROFIT" for c in conds)
    assert next(c for c in conds if c["type"] == "STOP_LOSS")["price"] == pytest.approx(9.7)


@pytest.mark.parametrize("mod, cls, attr, extra", [
    ("strategies.exploring.defensive_vol_gate.strategy", "DefensiveVolGate",
     "_interval", {"_use_gate": False, "_band_ratio": 1.0}),
    ("strategies.exploring.loss_contrarian_300.strategy", "LossContrarian300",
     "_rebalance_interval", {}),
    ("strategies.exploring.ml_lowcrowd.strategy", "MLowcrowd", "_rebalance_interval", {}),
    ("strategies.exploring.pension_track.strategy", "PensionTrack",
     "_rebalance_interval", {"_pool_mode": "tilt", "_band_ratio": 1.0}),
])
def test_rebalance_interval_counts_trading_days(mod, cls, attr, extra, monkeypatch):
    m, dates_hit = importlib.import_module(mod), []
    monkeypatch.setattr(m, "eval_factor_specs", lambda df, sp: (
        dates_hit.append(df["trade_date"].iloc[0]), pd.Series(1.0, index=df.index)))
    s = getattr(m, cls)(config={})
    s.__dict__.update(_top_k=5, _last_rebalance=0, _days_since_rebalance=999, **{attr: 20}, **extra)
    dates = [d.strftime("%Y%m%d") for d in pd.bdate_range("2024-01-31", periods=22)]
    acc = make_account()
    for d in dates:
        s.select({"S1": make_bar(date=d), "S2": make_bar(date=d, open=20.0)}, acc, None)
    assert dates_hit == [dates[0], dates[20]]


@pytest.mark.parametrize("mod, days", [
    ("strategies.exploring.re_attack_500.strategy", 3),
    ("strategies.exploring.dv_tg_barbell.strategy", 30),
])
def test_cooldown_counts_trading_days(mod, days):
    m, is_re = importlib.import_module(mod), mod.endswith("re_attack_500.strategy")
    s = (m.ReAttack500 if is_re else m.DvTgBarbell)(config={})
    trig, attr = ("STOP_LOSS", "_cooldown_days") if is_re else ("TREND_BREAK", "_tg_cooldown")
    s.__dict__.update(_cooldown={}, _book={}, _pending_book={}, _days_since_rebalance=0,
                      **{attr: days})
    s.on_fills([SimpleNamespace(
        side="SELL", trigger=trig, date="20240131", symbol="S1", price=10.0)], None)
    assert "S1" in s._cooldown
    for i, d in enumerate(pd.bdate_range("2024-02-01", periods=days + 4), start=1):
        s.on_tick({"S1": make_bar(date=d.strftime("%Y%m%d"))}, None, None)
        assert ("S1" in s._cooldown) is (i <= days)


def test_trend_guard_closure_includes_breadth_column():
    from btcore.strategy_loader import load_strategy
    s = load_strategy(str(_SDIR / "selected" / "trend_guard_bw_300" / "config.yaml"))
    assert "pct_above_ma20" in s.FACTOR_NODES


def test_trend_guard_bear_regime_activates_with_breadth():
    from strategies.selected.trend_guard_bw_300.strategy import TrendGuard
    s = TrendGuard(config={})
    s.__dict__.update(_gating_enabled=True, _bear_regime=False, _bear_counter=0, _bull_counter=0,
                      _bear_threshold=TrendGuard.BEAR_BREADTH_THRESHOLD,
                      _bull_threshold=TrendGuard.BULL_RECOVERY_THRESHOLD)
    for _ in range(TrendGuard.BEAR_CONFIRM_DAYS):
        s._update_regime({"S1": {"pct_above_ma20": 0.10}})
    assert s._bear_regime is True


def test_condition_hunter_declares_turnover_rate():
    from strategies.examples.condition_hunter.strategy import ConditionHunter
    assert "turnover_rate" in ConditionHunter.REQUIRED_FIELDS


def test_gate_history_retains_window_history_plus_today():
    from strategies.selected.core_lowvol_500.strategy import CoreLowVol500, gate_triggered
    s = CoreLowVol500(config={"timing_gate": True})
    s.__dict__.update(_gate_on=True, _gate_window=60, _sealed_hist=[], _cooldown={})
    for v in [0.01] * 30 + [0.03] * 30 + [0.025]:
        s.on_tick({"S1": make_bar(pct_sealed=v)}, None, None)
    assert len(s._sealed_hist) == 61 and gate_triggered(s._sealed_hist, 60) is False
