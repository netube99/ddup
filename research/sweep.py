"""参数扫描工具函数 — 参数空间展开与嵌套键写入。"""

import itertools


def nested_set(d, key_path: str, value) -> None:
    """按 '.' 分割路径设置嵌套值，支持列表整数下标。"""
    keys = key_path.split(".")
    for k in keys[:-1]:
        d = d[int(k)] if isinstance(d, list) else d.setdefault(k, {})
    d[int(keys[-1]) if isinstance(d, list) else keys[-1]] = value


def expand_params(params_def: dict) -> list[tuple[str, dict]]:
    """展开参数空间为笛卡尔积，返回 (param_label, param_dict) 列表。"""
    if not params_def:
        raise ValueError("params 为空：没有可扫描的参数组合（至少需要一个参数路径）")
    for key, cand in params_def.items():
        if not isinstance(cand, (list, tuple)):
            raise ValueError(
                f"参数 {key} 的候选值必须是列表，实际 {cand!r}：标量无法展开组合，写法如 [5, 10]"
            )
    keys = list(params_def)
    out = []
    for combo in itertools.product(*(params_def[k] for k in keys)):
        pdict = dict(zip(keys, combo))
        lbl = ", ".join(
            f"{k.split('.')[-1]}={v:.2f}" if isinstance(v, float) else f"{k.split('.')[-1]}={v}"
            for k, v in pdict.items()
        )
        out.append((lbl, pdict))
    return out
