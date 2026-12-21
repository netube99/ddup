#!/usr/bin/env python3
"""Parameter sweep CLI: batch backtests written into a shared result DuckDB."""
import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

from btcore import database
from research.cli_common import latest_run_id
from research.sweep import expand_params, nested_set


def _tail_error(text: str, max_lines: int = 8) -> str:
    lines = [ln for ln in (text or "").rstrip().splitlines() if ln.strip()]
    return "\n".join(lines[-max_lines:]) if lines else "(无错误输出)"
def _record_row(out_path: Path, label: str, params: dict) -> None:
    with database.connect_result_db(str(out_path), read_only=True) as conn:
        rid = latest_run_id(conn)
        row = conn.execute("SELECT stats_json FROM runs WHERE run_id = ?",
                           [rid]).fetchone() if rid is not None else None
    if not (row and row[0]):
        return
    stats = {**json.loads(row[0]), "label": label, "params": {str(k): v for k, v in params.items()}}
    with database.connect_result_db(str(out_path)) as conn:
        conn.execute(
            "CREATE SEQUENCE IF NOT EXISTS sweep_results_id_seq;"
            "CREATE TABLE IF NOT EXISTS sweep_results (id BIGINT PRIMARY KEY "
            "DEFAULT nextval('sweep_results_id_seq'), label VARCHAR, "
            "params_json VARCHAR, stats_json VARCHAR);")
        conn.execute("INSERT INTO sweep_results (label, params_json, stats_json) VALUES (?, ?, ?)",
                     (label, json.dumps(params, default=str), json.dumps(stats, default=str)))
        conn.commit()
    print(f"  OK: return={stats.get('total_return', 0):.1%} "
          f"sharpe={stats.get('sharpe', 0):.2f} mdd={stats.get('max_drawdown', 0):.1%}")
def main() -> int:
    p = argparse.ArgumentParser(description="参数扫描回测")
    p.add_argument("sweep_config")
    for flag, kw in (("--start", {"required": True}), ("--end", {"required": True}),
                     ("--out", {"default": "sweep_result.duckdb"}),
                     ("--capital", {"type": float, "default": None}),
                     ("--dry-run", {"action": "store_true"})):
        p.add_argument(flag, **kw)
    args = p.parse_args()
    try:
        cfg = yaml.safe_load(Path(args.sweep_config).read_text("utf-8"))
    except yaml.YAMLError as e:
        p.error(f"sweep 配置 YAML 非法: {e}")
    if not isinstance(cfg, dict) or not isinstance(cfg.get("base"), str):
        p.error(f"sweep 配置顶层必须是含 base 键的 mapping: {args.sweep_config}")
    base_path, params_def = cfg["base"], cfg.get("params")
    if not Path(base_path).exists():
        print(f"错误: base 策略配置不存在: {base_path}", file=sys.stderr)
        return 1
    if not isinstance(params_def, dict) or not params_def:
        p.error("sweep 配置的 params 为空")
    try:
        combos = expand_params(params_def)
    except ValueError as e:
        p.error(str(e))
    print(f"参数组合数: {len(combos)}")
    if args.dry_run:
        print("\n".join(f"  {lbl}" for lbl, _ in combos))
        return 0
    out_path, n_failed = Path(args.out), 0
    if out_path.exists():
        database.assert_duckdb_file(str(out_path), "结果库")
    with tempfile.TemporaryDirectory() as tmpdir:
        for i, (label, params) in enumerate(combos, 1):
            print(f"\n[{i}/{len(combos)}] {label}")
            base_cfg = yaml.safe_load(Path(base_path).read_text("utf-8"))
            for key_path, val in params.items():
                nested_set(base_cfg, key_path, val)
            if (lib := base_cfg.get("factor_library")) and not Path(lib).is_absolute():
                base_cfg["factor_library"] = str((Path(base_path).resolve().parent / lib).resolve())
            tmp_cfg = Path(tmpdir) / f"config_{i}.yaml"
            tmp_cfg.write_text(yaml.dump(base_cfg, allow_unicode=True), "utf-8")
            cmd = [sys.executable, "scripts/run.py", str(tmp_cfg), "--start", args.start,
                   "--end", args.end, "--out", str(out_path), "--no-report",
                   *(["--capital", str(args.capital)] if args.capital is not None else [])]
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode != 0:
                print(f"  FAIL:\n{_tail_error(res.stderr or res.stdout)}")
                n_failed += 1
                continue
            try:
                _record_row(out_path, label, params)
            except Exception as e:
                print(f"  ERROR aggregating: {e}")
    if n_failed == len(combos) or not out_path.exists():
        print("所有参数组合均失败，未产出有效结果", file=sys.stderr)
        return 1
    print(f"\n结果已保存到: {out_path}")
    with database.connect_result_db(str(out_path), read_only=True) as conn:
        rows = conn.execute("SELECT label, stats_json FROM sweep_results ORDER BY id").fetchall()
    if rows:
        print(f"\n{'参数组合':<50} {'收益':>8} {'Sharpe':>7} {'MDD':>8}\n" + "-" * 80)
        for label, sjson in rows:
            s = json.loads(sjson)
            print(f"{label:<50} {s.get('total_return', 0):>7.1%} "
                  f"{s.get('sharpe', 0):>7.2f} {s.get('max_drawdown', 0):>7.1%}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
