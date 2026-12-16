"""RiskService: the only public API consumers should use."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from decimal import Decimal

from nomicronix.risk_engine.engine import evaluate
from nomicronix.risk_engine.models import (
    Approval,
    Fill,
    FillAction,
    Instrument,
    Position,
    RejectReason,
    RiskDecision,
    RiskLimits,
    RiskStatus,
    TradeProposal,
    utc_now_ms,
)
from nomicronix.risk_engine.state import PortfolioState
from nomicronix.risk_engine.store import ApprovalError, RiskStateStore, StoreError


def _decision_decimal(raw: Mapping[str, object], name: str) -> Decimal:
    stored = raw[name]
    if not isinstance(stored, str):
        raise ValueError(f"{name} must be a decimal string")
    try:
        value = Decimal(stored)
    except ArithmeticError as exc:
        raise ValueError(f"{name} must be a decimal number") from exc
    if not value.is_finite():
        raise ValueError(f"{name} must be finite")
    return value


def _decision_strings(raw: Mapping[str, object], name: str) -> tuple[str, ...]:
    stored = raw.get(name, [])
    if not isinstance(stored, list) or not all(isinstance(item, str) for item in stored):
        raise ValueError(f"{name} must be a list of strings")
    return tuple(stored)


class RiskService:
    def __init__(
        self,
        store: RiskStateStore,
        limits: RiskLimits,
        *,
        initial_cash: Decimal = Decimal("1000"),
        clock: Callable[[], int] = utc_now_ms,
    ) -> None:
        if not isinstance(initial_cash, Decimal):
            raise ValueError("initial_cash must be a Decimal")
        if not initial_cash.is_finite():
            raise ValueError("initial_cash must be finite")
        if initial_cash <= 0:
            raise ValueError("initial_cash must be positive")
        if not isinstance(limits, RiskLimits):
            raise ValueError("limits must be a RiskLimits")
        if not callable(clock):
            raise ValueError("clock must be callable")
        self._store = store
        self._limits = limits
        self._initial_cash = initial_cash
        self._clock = clock

    def _now(self, now_ms: int | None) -> int:
        now = self._clock() if now_ms is None else now_ms
        if isinstance(now, bool) or not isinstance(now, int):
            raise ValueError("now_ms must be an integer")
        if now <= 0:
            raise ValueError("now_ms must be positive")
        return now

    def _load(self, now_ms: int) -> PortfolioState:
        return self._store.load_state(now_ms, self._initial_cash)

    def status(self, now_ms: int | None = None) -> RiskStatus:
        now = self._now(now_ms)
        state = self._load(now)
        snapshot = state.snapshot(state.last_mark_ms)
        age_ms = now - state.last_mark_ms
        fresh = 0 <= age_ms <= self._limits.max_signal_age_ms
        allowed = (
            snapshot.kill_switch is None
            and fresh
            and snapshot.daily_loss_pct < self._limits.max_daily_loss_pct
            and snapshot.drawdown_pct < self._limits.max_drawdown_pct
        )
        return RiskStatus(
            equity=snapshot.equity,
            peak_equity=snapshot.peak_equity,
            drawdown_pct=snapshot.drawdown_pct,
            day_start_equity=snapshot.day_start_equity,
            daily_pnl=snapshot.equity - snapshot.day_start_equity,
            daily_loss_pct=snapshot.daily_loss_pct,
            open_positions=snapshot.position_count,
            open_risk=snapshot.open_risk,
            exposure=snapshot.exposure,
            trading_allowed=allowed,
            kill_switch=snapshot.kill_switch,
            last_mark_ms=state.last_mark_ms,
        )

    def positions(self, now_ms: int | None = None) -> tuple[Position, ...]:
        """Read-only view of the open positions, sorted by symbol.

        Execution uses this to refuse a second order for a symbol it already
        holds, and to reconcile the local book with the exchange. It never
        mutates the risk state.
        """
        state = self._load(self._now(now_ms))
        return tuple(state.positions[symbol] for symbol in sorted(state.positions))

    def approval(self, signal_id: str) -> Approval | None:
        """Read-only approval lookup for replay-safe callers."""
        return self._store.load_approval(signal_id)

    def decision(self, signal_id: str) -> RiskDecision | None:
        """Read-only lookup of the last persisted decision for a signal."""
        rows = self._store.decisions_for(signal_id)
        if not rows:
            return None
        try:
            raw = json.loads(str(rows[-1]["decision_json"]))
            if not isinstance(raw, dict):
                raise ValueError("decision must be an object")
            approved = raw["approved"]
            if not isinstance(approved, bool):
                raise ValueError("approved must be a boolean")
            stored_signal_id = raw["signal_id"]
            if not isinstance(stored_signal_id, str):
                raise ValueError("signal_id must be a string")
            if stored_signal_id != signal_id:
                raise ValueError("signal_id does not match the requested signal")
            reasons = tuple(RejectReason(reason) for reason in _decision_strings(raw, "reasons"))
            rule_trace = _decision_strings(raw, "rule_trace")
            return RiskDecision(
                approved=approved,
                signal_id=stored_signal_id,
                approved_quantity=_decision_decimal(raw, "approved_quantity"),
                approved_notional=_decision_decimal(raw, "approved_notional"),
                risk_amount=_decision_decimal(raw, "risk_amount"),
                reward_risk=_decision_decimal(raw, "reward_risk"),
                reasons=reasons,
                rule_trace=rule_trace,
            )
        except (KeyError, TypeError, ValueError, ArithmeticError, json.JSONDecodeError) as exc:
            raise StoreError(f"decision for signal {signal_id} is corrupt: {exc}") from exc

    def has_open_position(self, symbol: str, now_ms: int | None = None) -> bool:
        return any(position.symbol == symbol for position in self.positions(now_ms))

    def mark(self, prices: Mapping[str, Decimal], now_ms: int | None = None) -> RiskStatus:
        if not prices:
            raise ValueError("at least one price is required")
        for symbol, price in prices.items():
            if not isinstance(symbol, str):
                raise ValueError("mark symbol must be a string")
            if not symbol.strip():
                raise ValueError("mark symbol must not be empty")
            if not isinstance(price, Decimal):
                raise ValueError(f"price for {symbol} must be a Decimal")
            if not price.is_finite():
                raise ValueError(f"price for {symbol} must be finite")
            if price <= 0:
                raise ValueError(f"price for {symbol} must be positive")
        now = self._now(now_ms)
        state = self._load(now)
        state.mark(prices, now, self._limits)
        self._store.save_state(state, now)
        return self.status(now)

    def check(
        self,
        proposal: TradeProposal,
        instrument: Instrument,
        now_ms: int | None = None,
    ) -> RiskDecision:
        if not isinstance(proposal, TradeProposal):
            raise ValueError("proposal must be a TradeProposal")
        if not isinstance(instrument, Instrument):
            raise ValueError("instrument must be an Instrument")
        if self._store.load_approval(proposal.signal_id) is not None:
            raise ApprovalError(
                f"signal {proposal.signal_id} already has an approval; use a new signal_id"
            )
        now = self._now(now_ms)
        state = self._load(now)
        snapshot = state.snapshot(state.last_mark_ms)
        decision = evaluate(proposal, snapshot, instrument, self._limits, now)
        if RejectReason.MAX_DRAWDOWN in decision.reasons and state.kill_switch is None:
            state.engage_kill("max drawdown reached", now, "risk-engine")
        self._store.persist_check(state, decision, proposal, now)
        return decision

    def record_fill(
        self,
        signal_id: str,
        fill: Fill,
        now_ms: int | None = None,
        *,
        fill_key: str | None = None,
    ) -> PortfolioState:
        if not isinstance(signal_id, str) or not signal_id.strip():
            raise ApprovalError("signal_id must not be empty")
        if not isinstance(fill, Fill):
            raise ApprovalError("fill must be a Fill")
        if not isinstance(fill.symbol, str) or not fill.symbol.strip():
            raise ApprovalError("fill symbol must not be empty")
        if not isinstance(fill.action, FillAction):
            raise ApprovalError("fill action must be OPEN or CLOSE")
        if isinstance(fill.filled_at_ms, bool) or not isinstance(fill.filled_at_ms, int):
            raise ApprovalError("fill timestamp must be an integer")
        if fill.filled_at_ms <= 0:
            raise ApprovalError("fill timestamp must be positive")
        now = self._now(now_ms)
        for name, value in (
            ("quantity", fill.quantity),
            ("price", fill.price),
            ("fee", fill.fee),
            ("base_fee", fill.base_fee),
        ):
            if not isinstance(value, Decimal):
                raise ApprovalError(f"fill {name} must be a Decimal")
            if not value.is_finite():
                raise ApprovalError(f"fill {name} must be finite")
        if fill.quantity <= 0:
            raise ApprovalError("fill quantity must be positive")
        if fill.price <= 0:
            raise ApprovalError("fill price must be positive")
        if fill.fee < 0 or fill.base_fee < 0:
            raise ApprovalError("fill fees must not be negative")
        if fill_key is not None and self._store.verify_fill_key(fill_key, signal_id, fill):
            # The same exchange increment was already committed. Returning the
            # current state makes a crash between the risk and execution writes
            # safe to replay.
            return self._load(now)

        state = self._load(now)
        approval: Approval | None = None
        if fill.action is FillAction.OPEN:
            approval = self._store.load_approval(signal_id)
            if approval is None:
                raise ApprovalError(f"no approval for signal {signal_id}")
            if approval.consumed_at_ms is not None:
                raise ApprovalError(f"approval {signal_id} was already consumed")
            if approval.symbol != fill.symbol:
                raise ApprovalError("open fill symbol does not match the approval")
            if (
                approval.filled_notional is None
                or approval.filled_quote_fee is None
                or approval.filled_base_fee is None
            ):
                raise ApprovalError(f"approval {signal_id} has incomplete legacy fill accounting")
            remaining = approval.quantity - approval.filled_quantity
            if fill.quantity > remaining:
                raise ApprovalError(
                    f"open fill quantity {fill.quantity} exceeds the remaining {remaining}"
                )
            state.apply_open(
                signal_id,
                fill,
                stop_price=approval.stop_price,
                target_price=approval.target_price,
            )
        else:
            state.apply_close(signal_id, fill)
        persisted = self._store.persist_fill(
            state, signal_id, fill, now, approval=approval, fill_key=fill_key
        )
        if not persisted:
            return self._load(now)
        return state

    def fill_recorded(self, fill_key: str, signal_id: str, fill: Fill) -> bool:
        """Read-only check whether an exact fill was already committed."""
        if not isinstance(fill_key, str) or not fill_key.strip():
            raise ApprovalError("fill_key must not be empty")
        if not isinstance(signal_id, str) or not signal_id.strip():
            raise ApprovalError("signal_id must not be empty")
        if not isinstance(fill, Fill):
            raise ApprovalError("fill must be a Fill")
        return self._store.verify_fill_key(fill_key, signal_id, fill)

    def expire_approval(self, signal_id: str, now_ms: int | None = None) -> None:
        """Void an approval's unfilled remainder after an order is canceled."""
        self._store.expire_approval(signal_id, self._now(now_ms))

    def engage_kill_switch(
        self,
        reason: str,
        *,
        by: str = "owner",
        now_ms: int | None = None,
    ) -> None:
        now = self._now(now_ms)
        state = self._load(now)
        state.engage_kill(reason, now, by)
        self._store.save_state(state, now)

    def resume(self, confirmation: str, now_ms: int | None = None) -> None:
        if not isinstance(confirmation, str):
            raise ValueError("confirmation must be a string")
        now = self._now(now_ms)
        state = self._load(now)
        state.resume(confirmation)
        self._store.save_state(state, now)
