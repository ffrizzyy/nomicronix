"""Position sizing policies for the simulator."""

from __future__ import annotations

from decimal import Decimal
from typing import Protocol


class SizingPolicy(Protocol):
    def notional(self, equity: Decimal, cash: Decimal) -> Decimal:
        """Return the desired notional for a new position, capped by the caller."""
        ...


class FixedFractionSizer:
    """Spend a fixed fraction of current equity per trade."""

    def __init__(self, fraction: Decimal = Decimal("0.25")) -> None:
        if not isinstance(fraction, Decimal):
            raise ValueError("fraction must be a Decimal")
        if not fraction.is_finite():
            raise ValueError("fraction must be finite")
        if not Decimal(0) < fraction <= Decimal(1):
            raise ValueError("fraction must be in (0, 1]")
        self.fraction = fraction

    def notional(self, equity: Decimal, cash: Decimal) -> Decimal:
        for name, value in (("equity", equity), ("cash", cash)):
            if not isinstance(value, Decimal):
                raise ValueError(f"{name} must be a Decimal")
            if not value.is_finite():
                raise ValueError(f"{name} must be finite")
            if value < 0:
                raise ValueError(f"{name} must not be negative")
        return min(equity * self.fraction, cash)
