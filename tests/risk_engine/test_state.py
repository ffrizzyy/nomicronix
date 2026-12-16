from decimal import Decimal

import pytest

from nomicronix.risk_engine.models import Fill, FillAction, KillSwitch, RiskLimits
from nomicronix.risk_engine.state import RESUME_PHRASE, PortfolioState, utc_day
from tests.risk_engine.fakes import NOW_MS


def open_fill(price: str = "100", quantity: str = "1", fee: str = "0", base_fee: str = "0") -> Fill:
    return Fill(
        FillAction.OPEN,
        "BTC/USDT",
        Decimal(quantity),
        Decimal(price),
        Decimal(fee),
        NOW_MS,
        Decimal(base_fee),
    )


def close_fill(
    price: str = "110", quantity: str = "1", fee: str = "0", base_fee: str = "0"
) -> Fill:
    return Fill(
        FillAction.CLOSE,
        "BTC/USDT",
        Decimal(quantity),
        Decimal(price),
        Decimal(fee),
        NOW_MS,
        Decimal(base_fee),
    )


def test_new_state_starts_flat_at_cash() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    assert state.equity == Decimal("1000")
    assert state.peak_equity == Decimal("1000")
    assert state.day_start_equity == Decimal("1000")
    assert state.positions == {}
    assert state.kill_switch is None


def test_mark_updates_equity_peak_and_timestamp() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    state.apply_open("sig-1", open_fill(), stop_price=Decimal("95"), target_price=Decimal("115"))
    snapshot = state.mark({"BTC/USDT": Decimal("110")}, NOW_MS + 1, RiskLimits())
    assert snapshot.equity == Decimal("1010")
    assert state.peak_equity == Decimal("1010")
    assert state.last_mark_ms == NOW_MS + 1


def test_drawdown_engages_kill_switch() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    state.cash = Decimal("900")
    snapshot = state.mark({}, NOW_MS + 1, RiskLimits())
    assert snapshot.kill_switch is not None
    assert snapshot.kill_switch.reason == "max drawdown reached"
    assert snapshot.kill_switch.engaged_by == "risk-engine"


def test_mark_rejects_a_backward_timestamp_without_changing_state() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    state.apply_open("sig-1", open_fill(), stop_price=Decimal("95"), target_price=Decimal("115"))
    snapshot = state.mark({"BTC/USDT": Decimal("110")}, NOW_MS + 10, RiskLimits())
    assert snapshot.equity == Decimal("1010")
    marked_price = state.positions["BTC/USDT"].current_price

    with pytest.raises(ValueError, match="earlier than the last mark"):
        state.mark({"BTC/USDT": Decimal("90")}, NOW_MS + 5, RiskLimits())

    assert state.last_mark_ms == NOW_MS + 10
    assert state.peak_equity == Decimal("1010")
    assert state.positions["BTC/USDT"].current_price == marked_price
    assert state.kill_switch is None


def test_base_asset_open_and_close_fees_reduce_the_position_and_cash() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    state.apply_open(
        "sig-1",
        open_fill(fee="0.1", base_fee="0.01"),
        stop_price=Decimal("95"),
        target_price=Decimal("115"),
    )
    position = state.positions["BTC/USDT"]
    assert position.quantity == Decimal("0.99")
    assert position.entry_price == Decimal("100")
    assert position.entry_fee == Decimal("1.1")
    assert state.cash == Decimal("899.9")

    state.apply_close("sig-1", close_fill(quantity="0.98", fee="0.1", base_fee="0.01"))
    assert state.positions == {}
    assert state.cash == Decimal("1007.6")
    assert state.realized_pnl_today == Decimal("7.6")


def test_base_asset_fee_partial_open_accumulates_net_quantity_and_fees() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    state.apply_open(
        "sig-1",
        open_fill(quantity="0.5", fee="0.05", base_fee="0.005"),
        stop_price=Decimal("95"),
        target_price=Decimal("115"),
    )
    state.apply_open(
        "sig-1",
        open_fill(price="120", quantity="0.5", fee="0.06", base_fee="0.005"),
        stop_price=Decimal("95"),
        target_price=Decimal("115"),
    )
    position = state.positions["BTC/USDT"]
    assert position.quantity == Decimal("0.99")
    assert position.entry_price == Decimal("110")
    assert position.entry_fee == Decimal("1.21")


def test_open_base_fee_at_or_above_quantity_is_rejected() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    with pytest.raises(ValueError, match="base fee"):
        state.apply_open(
            "sig-1",
            open_fill(base_fee="1"),
            stop_price=Decimal("95"),
            target_price=Decimal("115"),
        )
    with pytest.raises(ValueError, match="fees must not be negative"):
        state.apply_open(
            "sig-1",
            open_fill(base_fee="-0.01"),
            stop_price=Decimal("95"),
            target_price=Decimal("115"),
        )
    assert state.positions == {}


def test_close_base_fee_counts_toward_the_position_reduction() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    state.apply_open("sig-1", open_fill(), stop_price=Decimal("95"), target_price=Decimal("115"))
    with pytest.raises(ValueError, match="exceeds the open position"):
        state.apply_close("sig-1", close_fill(quantity="1", base_fee="0.01"))
    with pytest.raises(ValueError, match="fees must not be negative"):
        state.apply_close("sig-1", close_fill(quantity="0.5", base_fee="-0.01"))
    assert state.positions["BTC/USDT"].quantity == Decimal("1")


def test_day_rollover_resets_loss_budget_but_not_kill_switch() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    state.cash = Decimal("950")
    state.day_start_equity = Decimal("1000")
    state.engage_kill("manual", NOW_MS, "owner")
    next_day = NOW_MS + 24 * 3_600_000

    state.mark({}, next_day, RiskLimits())

    assert state.day_utc == utc_day(next_day)
    assert state.day_start_equity == Decimal("950")
    assert state.realized_pnl_today == Decimal(0)
    assert state.kill_switch is not None


def test_day_rollover_does_not_retrigger_a_new_day_start_on_the_same_day() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    state.cash = Decimal("900")
    state.mark({}, NOW_MS + 1, RiskLimits())
    day_after_mark = state.day_start_equity
    state.mark({}, NOW_MS + 2, RiskLimits())
    assert state.day_start_equity == day_after_mark


def test_open_and_close_fill_accounting_includes_fees() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    state.apply_open(
        "sig-1",
        open_fill(fee="0.1"),
        stop_price=Decimal("95"),
        target_price=Decimal("115"),
    )
    assert state.cash == Decimal("899.9")
    assert "BTC/USDT" in state.positions

    state.apply_close("sig-1", close_fill(fee="0.11"))

    assert state.cash == Decimal("1009.79")
    assert state.realized_pnl_today == Decimal("9.79")
    assert state.positions == {}


def test_open_rejects_duplicate_symbol() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    state.apply_open("sig-1", open_fill(), stop_price=Decimal("95"), target_price=Decimal("115"))
    with pytest.raises(ValueError):
        state.apply_open(
            "sig-2", open_fill(), stop_price=Decimal("95"), target_price=Decimal("115")
        )


def test_open_requires_stop_below_fill_price() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    with pytest.raises(ValueError):
        state.apply_open(
            "sig-1",
            open_fill(price="100"),
            stop_price=Decimal("101"),
            target_price=Decimal("115"),
        )


def test_close_rejects_more_than_the_open_position() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    state.apply_open("sig-1", open_fill(), stop_price=Decimal("95"), target_price=Decimal("115"))
    with pytest.raises(ValueError):
        state.apply_close("sig-1", close_fill(quantity="1.5"))


def test_resume_requires_exact_phrase() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    state.engage_kill("manual", NOW_MS, "owner")
    with pytest.raises(ValueError):
        state.resume("resume trading")
    state.resume(RESUME_PHRASE)
    assert state.kill_switch is None


def test_manual_kill_does_not_replace_an_existing_reason() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    state.engage_kill("first", NOW_MS, "owner")
    state.engage_kill("second", NOW_MS + 1, "owner")
    assert state.kill_switch is not None
    assert state.kill_switch.reason == "first"


def test_kill_switch_dataclass_can_be_compared() -> None:
    kill = KillSwitch("manual", NOW_MS, "owner")
    assert kill == KillSwitch("manual", NOW_MS, "owner")


def test_mark_validates_all_prices_before_mutating_any_position() -> None:
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    state.apply_open("sig-1", open_fill(), stop_price=Decimal("95"), target_price=Decimal("115"))

    with pytest.raises(ValueError, match="finite"):
        state.mark(
            {"BTC/USDT": Decimal("110"), "ETH/USDT": Decimal("nan")},
            NOW_MS + 1,
            RiskLimits(),
        )

    assert state.positions["BTC/USDT"].current_price == Decimal("100")
    assert state.last_mark_ms == NOW_MS


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_new_state_and_fills_reject_non_finite_decimals(value: str) -> None:
    with pytest.raises(ValueError, match="finite"):
        PortfolioState.new(Decimal(value), NOW_MS)
    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    with pytest.raises(ValueError, match="finite"):
        state.apply_open(
            "sig-1",
            open_fill(price=value),
            stop_price=Decimal("95"),
            target_price=Decimal("115"),
        )
    with pytest.raises(ValueError, match="finite"):
        state.apply_open(
            "sig-1",
            open_fill(base_fee=value),
            stop_price=Decimal("95"),
            target_price=Decimal("115"),
        )


def test_state_rejects_loosely_typed_cash_prices_and_fills() -> None:
    with pytest.raises(ValueError, match="Decimal"):
        PortfolioState.new("1000", NOW_MS)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="positive integer"):
        PortfolioState.new(Decimal("1000"), True)

    state = PortfolioState.new(Decimal("1000"), NOW_MS)
    with pytest.raises(ValueError, match="Decimal"):
        state.mark({"BTC/USDT": "100"}, NOW_MS + 1, RiskLimits())  # type: ignore[dict-item]
    with pytest.raises(ValueError, match="string"):
        state.mark({1: Decimal("100")}, NOW_MS + 1, RiskLimits())  # type: ignore[dict-item]

    bad_fill = Fill(
        FillAction.OPEN,
        "BTC/USDT",
        "1",  # type: ignore[arg-type]
        Decimal("100"),
        Decimal("0"),
        NOW_MS,
    )
    with pytest.raises(ValueError, match="Decimal"):
        state.apply_open("sig-1", bad_fill, stop_price=Decimal("95"), target_price=Decimal("115"))
    with pytest.raises(ValueError, match="must not be empty"):
        state.apply_open(" ", open_fill(), stop_price=Decimal("95"), target_price=Decimal("115"))
    with pytest.raises(ValueError, match="reason"):
        state.engage_kill(" ", NOW_MS, "owner")
