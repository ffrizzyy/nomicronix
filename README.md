# Nomicronix

[![CI](https://github.com/ffrizzyy/nomicronix/actions/workflows/ci.yml/badge.svg)](https://github.com/ffrizzyy/nomicronix/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](pyproject.toml)
![spot only](https://img.shields.io/badge/market-spot%20%C2%B7%20long%20only-informational)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](./LICENSE)

Personal AI crypto trading agent, built in strict, auditable modules. It starts as
a signal generator, grows into autonomous execution on a centralized exchange, and
never bypasses its risk layer.

**The core rule: the AI proposes, `risk-engine` decides.** Every signal and every
future order must pass through a deterministic risk check. There is no
"confidence high enough to skip the limits" path.

```mermaid
flowchart LR
  MD["market-data<br/>ccxt OHLCV, gap-checked"] --> SE["strategy-engine<br/>causal signal candidates"]
  SE --> RE{"risk-engine<br/>deterministic gate"}
  RE -->|approved| SD["signal-delivery<br/>alerts + paper-trade ledger"]
  RE -->|rejected| X["dropped — fail closed"]
  SD --> EX["execution<br/>shadow → human-approved spot orders"]
  MD --> BT["backtesting<br/>fees · slippage · walk-forward"]
  BT -.->|validate| SE
```

This repository currently contains the six foundation modules:

| Module | Status | What it does |
|---|---|---|
| `market-data` | Built | Downloads and stores gap-free OHLCV candles from a ccxt exchange |
| `risk-engine` | Built | Sizes positions, enforces daily/drawdown/exposure limits, owns the kill switch |
| `backtesting` | Built | Replays candles through a strategy with fees, slippage and walk-forward validation |
| `strategy-engine` | Built | Turns stored candles into causal, validated signal candidates |
| `signal-delivery` | Built | Risk-gated alerts plus an honest paper-trade ledger |
| `execution` | Built (shadow + human-approved) | Spot order placement, gated on the paper record, four live switches and human approval |

The full capability map lives in [`SPEC.md`](SPEC.md).

## Safety model

- **Spot only, long only.** No leverage, futures, margin or shorting.
- **Fail closed.** Missing state, stale data, unknown symbols and invalid input all
  reject. There is no permissive fallback.
- **Conservative defaults.** 0.5% risk per trade, 3% daily loss limit, 10% peak
  drawdown kill switch, at most 2 positions, 25% position cap, 50% exposure cap,
  2% aggregate open risk, minimum reward/risk 2.0, 5-minute maximum signal age.
- **Kill switch is sticky.** A drawdown breach engages it automatically. It
  survives restarts and clears only with the exact phrase `RESUME TRADING`.
- **Append-only audit.** Every risk decision, approved or rejected, is journaled
  before it is returned.
- **No secrets in git.** Exchange API keys are read from environment variables,
  never from flags or config files. Only `execution` needs trading keys, and only
  for its private commands; market-data uses public endpoints,
  risk/backtesting/strategy are offline, and signal-delivery only reads optional
  Telegram credentials.
- **Four live switches.** A real order needs the exact phrase `PLACE ORDER`,
  `--live`, `dry_run = false` and `allow_live = true` with stage `approved`. The
  committed config keeps `dry_run = true`, so a fresh checkout cannot trade.
- **Backtests are research.** A backtest result is never a live trading signal.
  Out-of-sample walk-forward metrics are the headline, not the best in-sample
  number.

## Quick start

Requirements: Python 3.12+, [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync

# 1. Download candles (public data, safe to re-run)
uv run python -m nomicronix.market_data backfill \
    --symbols BTC/USDT,ETH/USDT --timeframes 1h --since 2025-01-01
# If api.binance.com is blocked but the spot mirror is not, add:
#   --api-url https://data-api.binance.vision/api/v3

# 2. Inspect the risk account (creates data/risk.sqlite with 1,000 USDT paper cash)
uv run python -m nomicronix.risk_engine status

# 3. Scan the stored candles for causal signal candidates
uv run python -m nomicronix.strategy_engine scan \
    --strategy examples.strategy_models:SmaCross \
    --symbol BTC/USDT --timeframe 1h \
    --since 2025-01-01 --until 2025-02-01 \
    --out results/btc-signals.json

# 4. Deliver the approved signals and open paper trades
uv run python -m nomicronix.signal_delivery deliver \
    --signals results/btc-signals.json \
    --sink console --sink jsonl

# 5. Mark open paper trades at a fresh price
uv run python -m nomicronix.signal_delivery tick --price BTC/USDT=94.50

# 6. Check the execution promotion gate (0 ready, 2 not ready)
uv run python -m nomicronix.signal_delivery readiness

# 7. Build execution intents in shadow mode (no private call, no credentials)
uv run python -m nomicronix.execution shadow \
    --signals results/btc-signals.json
uv run python -m nomicronix.execution status

# 8. Generate a fresh proposal and evaluate it against the risk limits
uv run python examples/make_proposal.py
uv run python -m nomicronix.risk_engine check \
    --proposal data/proposal.json --price BTC/USDT=100

# 9. Backtest a strategy over the stored candles
uv run python -m nomicronix.backtesting run \
    --strategy examples.strategies:SmaCross \
    --symbol BTC/USDT --timeframe 1h \
    --since 2025-01-01 --until 2025-02-01 \
    --out results/btc-sma.json
```

`check` exits `0` when approved and `2` when rejected, so scripts can gate on it.

## Repository layout

```
config/risk.toml              committed conservative risk limits
config/strategy.toml          committed scan defaults (confidence, TTL, history)
config/delivery.toml          committed delivery defaults (sinks, filters)
config/execution.toml         committed safe execution defaults (dry_run, shadow)
data/                         local SQLite databases (gitignored)
docs/market-data.md           market-data guide
docs/risk-engine.md           risk-engine guide
docs/backtesting.md           backtesting guide
docs/strategy-engine.md       strategy-engine guide
docs/signal-delivery.md       signal-delivery guide
docs/execution.md             execution guide (gates, reconciliation, panic path)
examples/deliver_signals.py   delivers a candidate on paper and prints the report
examples/make_proposal.py     writes a fresh, valid proposal for a manual check
examples/proposal.json        static proposal schema sample (timestamp is stale)
examples/strategies.py        SmaCross, BuyAndHold and AlwaysFlat examples
examples/strategy_models.py   built-in and custom signal proposers
scripts/paper_cycle.py        one schedulable backfill → mark → scan → deliver → retry → readiness cycle
src/nomicronix/
  market_data/                ccxt adapter, SQLite store, backfill, live updater
  risk_engine/                pure rules, sizing, state, SQLite journal, CLI
  backtesting/                broker, engine, metrics, walk-forward, CLI
  strategy_engine/            causal proposers, scan loop, results, CLI
  signal_delivery/            risk-gated outbox, sinks, paper ledger, CLI
  execution/                  intents, ccxt adapter, submit, reconcile, flatten, CLI
tests/
  market_data/                offline fakes plus an opt-in network contract test
  risk_engine/
  backtesting/
  strategy_engine/
  signal_delivery/
  execution/                  scripted fake exchange plus an opt-in public ticker test
tasks/                        implementation plan and task checklist
SPEC*.md                      approved module specs and capability map
```

## Commands

### market-data

```bash
uv run python -m nomicronix.market_data backfill --symbols BTC/USDT --timeframes 1h,15m --since 2025-01-01
uv run python -m nomicronix.market_data live     --symbols BTC/USDT --timeframes 1h,15m
uv run python -m nomicronix.market_data verify   --symbols BTC/USDT --timeframes 1h --since 2025-01-01
```

See [`docs/market-data.md`](docs/market-data.md).

### risk-engine

```bash
uv run python -m nomicronix.risk_engine status
uv run python -m nomicronix.risk_engine check  --proposal proposal.json --price BTC/USDT=100
uv run python -m nomicronix.risk_engine mark   --prices prices.json
uv run python -m nomicronix.risk_engine kill   --reason "manual stop"
uv run python -m nomicronix.risk_engine resume --confirm "RESUME TRADING"
```

Defaults come from [`config/risk.toml`](config/risk.toml). See
[`docs/risk-engine.md`](docs/risk-engine.md) for the rule order, sizing math and
persistence contract.

### backtesting

```bash
# Single backtest
uv run python -m nomicronix.backtesting run \
    --strategy examples.strategies:SmaCross --param fast=20 --param slow=50 \
    --symbol BTC/USDT --timeframe 1h \
    --since 2025-01-01 --until 2026-01-01 \
    --fee-bps 10 --slippage-bps 5 \
    --out results/btc-sma.json

# Walk-forward parameter selection
uv run python -m nomicronix.backtesting walk-forward \
    --strategy examples.strategies:SmaCross \
    --grid fast=10,20,50 --grid slow=50,100 \
    --symbol BTC/USDT --timeframe 1h \
    --since 2025-01-01 --until 2026-01-01 \
    --train 90d --test 30d --step 30d --objective sharpe \
    --out results/btc-sma-wf.json
```

Results are deterministic JSON. Existing output is never overwritten without
`--force`. See [`docs/backtesting.md`](docs/backtesting.md) for the fill model,
cost assumptions and walk-forward rules.

### strategy-engine

```bash
# Built-in SMA crossover
uv run python -m nomicronix.strategy_engine scan \
    --strategy examples.strategy_models:SmaCross \
    --param fast=20 --param slow=50 \
    --symbol BTC/USDT --timeframe 1h \
    --since 2025-01-01 --until 2025-02-01 \
    --min-confidence 0.5 --ttl 5m \
    --out results/btc-signals.json

# Built-in Donchian breakout
uv run python -m nomicronix.strategy_engine scan \
    --strategy examples.strategy_models:DonchianBreakout \
    --symbol BTC/USDT --timeframe 1h \
    --since 2025-01-01 --until 2025-02-01 \
    --out results/btc-donchian.json
```

Signals are proposals, not orders. Every candidate must still pass
`risk-engine`. See [`docs/strategy-engine.md`](docs/strategy-engine.md) for the
proposer contract, causality rules and output schema.

### signal-delivery

```bash
# Risk-check every signal at its candle close, then alert and paper-fill
uv run python -m nomicronix.signal_delivery deliver \
    --signals results/btc-signals.json \
    --sink console --sink jsonl --jsonl data/deliveries.jsonl

# Optional Telegram sink; credentials are environment-only
export NOMICRONIX_TELEGRAM_BOT_TOKEN=...
export NOMICRONIX_TELEGRAM_CHAT_ID=...
uv run python -m nomicronix.signal_delivery deliver \
    --signals results/btc-signals.json --sink telegram

# Mark open paper trades at a price, then report delivery and P&L
uv run python -m nomicronix.signal_delivery tick --price BTC/USDT=94.50
uv run python -m nomicronix.signal_delivery report

# Retry pending or failed outbox rows with bounded exponential backoff
uv run python -m nomicronix.signal_delivery retry --max-attempts 3 --backoff-ms 1000

# Check whether the paper record is strong enough to build execution
uv run python -m nomicronix.signal_delivery readiness

# Run one full paper cycle and print readiness (schedulable; --dry-run prints only)
uv run python scripts/paper_cycle.py
```

Rejected signals are recorded in the outbox but never sent as trade alerts, and
re-running the same file never duplicates a delivery or a position. Paper fills
are full and fee-free. See
[`docs/signal-delivery.md`](docs/signal-delivery.md) for the outbox, replay and
paper-trade rules. The promotion gate needs 28 days of wall time, so
`scripts/paper_cycle.py` is meant to run from cron or Task Scheduler; it cannot
shortcut the clock. Each cycle also runs bounded outbox `retry` after delivery
and before readiness, so a transient sink failure is retried without manual
intervention. Live cycles hold a single-instance lock (`data/paper-cycle.lock`
by default), so an overlapping run exits `0` as skipped instead of racing on the
ledgers; `--dry-run` never takes the lock.

### execution

```bash
# Stage 1: create intents from an approved signal file (no credentials needed)
uv run python -m nomicronix.execution shadow --signals results/btc-signals.json

# Inspect the order journal
uv run python -m nomicronix.execution status
uv run python -m nomicronix.execution show --intent nx-1b2a5ef73e8f6887c56b0feaa35bddd9

# Stage 2: submit one intent. Needs the exact phrase, --live,
# dry_run = false, allow_live = true with stage = "approved", and a
# passing readiness report from the paper ledger.
export NOMICRONIX_BINANCE_API_KEY=...
export NOMICRONIX_BINANCE_API_SECRET=...
uv run python -m nomicronix.execution submit \
    --intent nx-1b2a5ef73e8f6887c56b0feaa35bddd9 \
    --confirm "PLACE ORDER" --live

# Cancel one order, verify the books, or flatten everything
uv run python -m nomicronix.execution cancel --intent nx-...
uv run python -m nomicronix.execution reconcile
uv run python -m nomicronix.execution preflight
uv run python -m nomicronix.execution flatten --confirm "FLATTEN NOW"
```

`preflight` is a read-only report: live switches, credentials, spot-only, key
permissions and IP restriction, clock skew, risk status (kill switch, fresh
mark, loss limits) and the paper-record gate in one run. The risk and delivery
databases are opened read-only and never created or migrated by preflight. Exit
`0` means everything blocking passed; `2` lists the blockers.

The committed [`config/execution.toml`](config/execution.toml) is safe by
default: `dry_run = true`, stage `shadow`, and `allow_live = false`. Every submit
checks readiness, re-checks risk, re-applies the slippage ceiling, validates the
approved quantity and ask against the exchange symbol filters, and refuses while
reconciliation is unclean. Flatten caps each sell at the real exchange balance,
caps and rounds it down to the exchange step/max, and reports paper-only
positions, dust, missing ticker prices or below-minimum-notional sells (checked
at the live ticker bid) as skipped with journaled reasons instead of inventing a
sell. Each flatten sell attempt uses a unique client order id and fill key, so
re-running flatten after a partial fill closes the rest without colliding with
the earlier fill.
See [`docs/execution.md`](docs/execution.md) for the live switches, the readiness
gate, the trade-only key checks and the panic path.

## Development

```bash
uv sync
uv run pytest -m "not network"                    # full offline suite
uv run pytest tests/risk_engine --cov=nomicronix.risk_engine --cov-fail-under=90
uv run pytest tests/backtesting --cov=nomicronix.backtesting --cov-fail-under=90
uv run pytest tests/strategy_engine --cov=nomicronix.strategy_engine --cov-fail-under=90
uv run pytest tests/signal_delivery --cov=nomicronix.signal_delivery --cov-fail-under=90
uv run pytest tests/execution -m "not network" --cov=nomicronix.execution --cov-fail-under=90
uv run ruff format --check src tests examples scripts
uv run ruff check src tests examples scripts
uv run mypy src/nomicronix scripts/paper_cycle.py
uv run pytest tests/market_data -m network        # opt-in, hits a real exchange
uv run pytest tests/execution -m network          # opt-in, public ticker only
```

CI runs the offline suite on Python 3.12 and 3.13, with formatting, lint, strict
typing and a coverage floor. No CI job needs exchange credentials.

## Known limitations

- All SQLite stores (`market-data`, `risk-engine`, `signal-delivery`, `execution`)
  use WAL mode with a 30-second busy timeout, so readers can read while a writer
  runs; writes still serialize, so use one writer process per database file with
  the `-wal` and `-shm` sidecar files left beside it while open.
- `backtesting` handles one symbol and one timeframe per run, long only, with full
  fills. It does not simulate partial fills or `risk-engine` limits; it uses a
  fixed 25% notional sizer. Out-of-sample results are still research evidence.
- `risk-engine` v1.1 accepts partial fills one piece at a time and consumes an
  approval only when the cumulative quantity reaches the approved size. A
  canceled remainder must be expired with `expire_approval`.
- `strategy-engine` has no portfolio state: a signal can fire while a position is
  already open, and duplicate/exposure rules decide downstream. Its confidences
  are fixed rule scores, not calibrated probabilities, and no AI provider is
  wired yet.
- `signal-delivery` paper fills are full and fee-free at the planned price, with
  stops checked before targets. It has no built-in scheduler or background retry
  daemon; `retry` resends pending/failed outbox rows with bounded exponential
  backoff when invoked, and Telegram is its only remote sink.
  `scripts/paper_cycle.py` runs one cycle behind a single-instance lock and the
  owner schedules it. Its
  `readiness` command is the promotion gate for `execution`: at least 30 closed
  trades over 28 days with positive expectancy after assumed costs. `execution
  submit` enforces the same criteria from the delivery ledger (`--delivery-db`),
  so live trading cannot start on an unproven paper record.
- `execution` supports stages 1 and 2 only: shadow intents and one owner-approved
  spot market order at a time. It is Binance-through-ccxt only, long only, with
  no OCO brackets or exchange-side stops. Stage 3 autonomy is out of scope.
  `submit` validates live exchange symbol filters and rejects rather than
  resizes; startup and `preflight` enforce the key's IP-restriction flag when the
  exchange reports it. Fills carry a durable idempotency key, so a crash replay
  cannot open a position twice; the risk and execution writes are still two
  commits. `signal-delivery readiness` still exits `2` on this checkout, so live
  trading remains an owner decision, not a default.

## License

MIT. See [`LICENSE`](LICENSE). The software is provided "as is": no warranty,
no promise of profit, and no liability for trading losses.
