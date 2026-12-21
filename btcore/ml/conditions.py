"""ML_EXIT condition handler: execute at next-day open with standard guards."""
from btcore.match.conditions import register_condition_handler
from btcore.match.core import is_valid_price
from btcore.types import bar_get

ML_EXIT = "ML_EXIT"


def handle_ml_exit(holding, cond: dict, bar) -> tuple:
    """Trigger ML exit at open price; defer if open is invalid."""
    px = bar_get(bar, "open", 0.0)
    log = {"model": cond.get("model"), "score": cond.get("score")}
    return (True, px, log) if is_valid_price(px) else (False, 0.0, log)


def register() -> None:
    """Idempotently register the ML_EXIT condition handler."""
    register_condition_handler(ML_EXIT, handle_ml_exit)
