"""照会の一時的不整合を再確認する。"""

from __future__ import annotations

from collections.abc import Callable

from src.domain.swing.reconciliation import ReconciliationMismatch


def reconcile_with_retries(
    inspect: Callable[[], ReconciliationMismatch], sleep: Callable[[float], None],
) -> ReconciliationMismatch:
    """最初の照会と最大2回の取り直しで、不一致がなくなるまで確認する。"""
    result = inspect()
    for _ in range(2):
        if result.is_clear:
            break
        sleep(30.0)
        result = inspect()
    return result
