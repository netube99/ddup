"""Factor evaluation CLI (thin wrapper over research/factor_eval.py)."""

import argparse
import sys

from research import cli_common
from research.factor_eval import run_eval


def main() -> int:
    p = argparse.ArgumentParser(description="因子评估 — IC / 分层回测 / 相关性矩阵")
    p.add_argument("factors", nargs="?", default="", help="逗号分隔因子名")
    p.add_argument("--model", default=None, help="ML 模型 ONNX 路径")
    p.add_argument("--start", required=True, help="开始日期 YYYYMMDD")
    p.add_argument("--end", required=True, help="结束日期 YYYYMMDD")
    p.add_argument("--universe", default=None, help="指数代码或简称")
    p.add_argument("--forward", type=int, default=5, help="前瞻收益天数")
    p.add_argument("--decay", type=str, default=None, help="IC 衰减前瞻期（如 1,3,5,10,20）")
    p.add_argument("--n-quantiles", type=int, default=5, help="分层档数")
    p.add_argument("--exec-price", choices=["close", "next-open"], default="close")
    p.add_argument("--benchmark", default=None, help="基准指数代码")
    p.add_argument("--factor-library", default=None, help="因子库 YAML 路径")
    args = p.parse_args()

    if args.decay and args.forward != 5:
        return cli_common.fail("--decay 与 --forward 不能同时指定")

    names = [n.strip() for n in args.factors.split(",") if n.strip()]
    provider = cli_common.make_provider()
    try:
        return run_eval(
            provider.backend, names, args.start, args.end,
            model_path=args.model, universe=args.universe, forward=args.forward,
            decay=args.decay, n_quantiles=args.n_quantiles, benchmark=args.benchmark,
            exec_price=args.exec_price, library_path=args.factor_library,
        )
    except ValueError as e:
        return cli_common.fail(str(e))
    finally:
        provider.backend.close()


if __name__ == "__main__":
    sys.exit(main())
