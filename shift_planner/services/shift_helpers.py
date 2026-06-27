from __future__ import annotations

from typing import Protocol


EXTRA_EARLY_SHIFT_CODE = "SHIFT_EXTRA_EARLY"
EXTRA_EARLY_SHIFT_SYMBOL = "バ早"


class ShiftLike(Protocol):
    code: str
    symbol: str


def is_extra_early_shift(shift: ShiftLike) -> bool:
    return shift.code == EXTRA_EARLY_SHIFT_CODE or shift.symbol == EXTRA_EARLY_SHIFT_SYMBOL
