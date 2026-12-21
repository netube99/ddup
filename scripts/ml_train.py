"""ML model training CLI — shares engine materialization path, outputs ONNX + meta v3."""
import argparse
import logging
import sys
from pathlib import Path

import yaml

from btcore.factors.library import load_library
from btcore.filters import resolve_index_snapshots
from btcore.ml import dataset, labels
from btcore.ml.export import export_model
from btcore.ml.spec import SCOPE_HOLDING, ModelSpec
from btcore.ml.trainer import train_guard, train_panel
from research import cli_common


def parse_args():
    p = argparse.ArgumentParser(description="ML 模型训练")
    p.add_argument("yaml")
    for flag, kw in (
        ("--model", {"required": True}), ("--start", {"required": True}),
        ("--end", {"required": True}), ("--horizon", {"type": int, "default": 5}),
        ("--db", {}), ("--run-id", {"type": int, "default": None}),
        ("--lookahead", {"type": int, "default": 3}),
        ("--post-transform", {"choices": ["none", "xs_rank", "xs_zscore"]}),
    ):
        p.add_argument(flag, **kw)
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args()
def _export(res, spec, frame, label: dict, args) -> int:
    onnx_p, meta_p = export_model(
        res, spec, spec.artifact, label=label, train_window=[args.start, args.end],
        verify_rows=frame[spec.feature_order].astype(float).to_numpy()[:32])
    print(f"导出: {onnx_p}\n      {meta_p}")
    return 0
def _train_panel(args, spec, backend, symbols, library, benchmark, pit_members=None) -> int:
    print(f"panel 模型: {len(spec.features)} 因子 + {len(spec.raw_features)} raw, "
          f"horizon={args.horizon}, post_transform={spec.post_transform}")
    panel = dataset.apply_pit_membership(dataset.build_panel(
        backend, symbols, args.start, args.end, spec, library, benchmark), pit_members)
    res = train_panel(panel, spec.feature_order,
                      labels.xs_forward_return(panel, args.horizon), args.horizon)
    m, lay = res.metrics, res.metrics.get("layered", {})
    print(f"样本: train={res.n_train} test={res.n_test}\nIC: mean={m['ic_mean']:.4f} "
          f"icir={m['icir']:.3f} pos_ratio={m['ic_pos_ratio']:.2%} days={m['n_days']}\n"
          f"分层: 多空={lay.get('long_short', 0):.4f} 单调={lay.get('monotonic')}")
    return _export(res, spec, panel, {"type": "xs_fwdret", "horizon": args.horizon}, args)
def _train_holding(args, spec, backend, symbols, library, benchmark, pit_members=None) -> int:
    if (pairs := labels.extract_trade_pairs(args.db, run_id=args.run_id)).empty:
        return cli_common.fail("trade_log 中没有可配对的交易回合")
    tb_loss = ((pairs["trigger"] == "TREND_BREAK") & (pairs["pnl"] < 0)).sum()
    print(f"交易回合: {len(pairs)} 条, TB+亏损: {tb_loss}")
    trade_syms = sorted(pairs["symbol"].unique())
    if symbols is not None:
        if not (inter := set(trade_syms) & set(symbols)):
            return cli_common.fail(f"交易回合标的({len(trade_syms)})与训练域({len(symbols)})无交集")
        trade_syms = sorted(inter)
    print(f"holding 模型: {len(spec.features)} 因子 + {len(spec.raw_features)} raw + "
          f"{len(spec.state_features)} 账户态, lookahead={args.lookahead}")
    panel = dataset.apply_pit_membership(dataset.build_panel(
        backend, trade_syms, args.start, args.end, spec, library, benchmark), pit_members)
    if (samples := labels.build_guard_samples(panel, pairs, spec, args.lookahead)).empty:
        return cli_common.fail("样本构建为空")
    print(f"样本: {len(samples)}, pos={int(samples['label'].sum())} "
          f"({samples['label'].mean():.2%})")
    res = train_guard(samples, spec.feature_order, args.lookahead)
    m = res.metrics
    print(f"train={res.n_train} test={res.n_test}, AUC={m['auc']:.3f} "
          f"precision={m['precision@0.5']:.3f} recall={m['recall@0.5']:.3f}")
    return _export(res, spec, samples, {"type": "trend_break", "lookahead": args.lookahead}, args)
def _fail_yaml(msg: str) -> int:
    print(msg, file=sys.stderr)
    return 2
def main() -> int:
    args = parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(message)s")
    yp = Path(args.yaml)
    try:
        doc = yaml.safe_load(yp.read_text("utf-8"))
    except yaml.YAMLError as e:
        return _fail_yaml(f"错误: 策略 YAML 解析失败: {e}")
    if not isinstance(doc, dict):
        return _fail_yaml(f"错误: 策略 YAML 顶层必须是 mapping: {args.yaml}")
    if args.model not in (models_raw := doc.get("models") or {}):
        return cli_common.fail(f"models 节中没有 {args.model!r}")
    try:
        spec = ModelSpec.from_dict(args.model, models_raw[args.model], str(yp.parent),
                                   require_meta=False)
    except ValueError as e:
        return cli_common.fail(str(e))
    spec.post_transform = args.post_transform or spec.post_transform
    print(f"artifact 输出: {spec.artifact}")
    if (is_holding := spec.scope == SCOPE_HOLDING) and not args.db:
        return cli_common.fail("holding scope 模型训练需要 --db")
    lib_p = doc.get("factor_library")
    library = load_library(str(yp.parent / lib_p) if lib_p and not Path(lib_p).is_absolute()
                           else lib_p)
    if missing := [n for n in spec.features if n not in library]:
        return cli_common.fail(f"因子库缺少特征因子: {missing}")
    try:
        backend = cli_common.make_provider().backend
    except ImportError:
        return cli_common.fail("无法导入 adapters.tushare.TushareBackend")
    print(f"后端: {type(backend).__name__}")
    try:
        symbols = pit_members = None
        if codes := (doc.get("filter_rules") or {}).get("index_universe", []):
            if snaps := resolve_index_snapshots(backend, codes, args.start, args.end):
                symbols, pit_members = sorted(set().union(*snaps.values())), snaps
                print(f"训练域: {len(symbols)} 只（index_universe 并集，PIT 过滤）")
            else:
                print(f"警告: index_universe={codes} 未解析到快照，回退全市场")
        bench = (doc.get("config") or {}).get("benchmark")
        bench = (codes[0] if len(codes) == 1 else "000300.SH") if bench is None else bench
        return (_train_holding if is_holding else _train_panel)(
            args, spec, backend, symbols, library, bench or None, pit_members)
    except (ValueError, RuntimeError) as e:
        return cli_common.fail(str(e))
    finally:
        backend.close()

if __name__ == "__main__":
    sys.exit(main())
