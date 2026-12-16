# Spec: signal-delivery

Module id: `signal-delivery` (depends on: strategy-engine, risk-engine)

## Objective

Carry an approved signal candidate to a human channel and keep an honest paper
record of what happened next. The module is the bridge between
`strategy-engine` (proposes) and `risk-engine` (decides): it never approves a
signal itself and never invents prices.

It answers two questions:

1. *Which signal candidates passed risk, and how do I see them?*
2. *If each approved candidate had been taken on paper, what is the P&L?*

**Consumers:** the owner via the CLI and Telegram. `execution` will later read
the same approval path instead of paper-filling it.

## Non-responsibilities

- No signal generation. It consumes `SignalBatch` output or `SignalCandidate`
  objects from `strategy-engine`.
- No position sizing, limit checks or kill switch. Only `RiskService.check`
  decides, and only `RiskService.record_fill` opens or closes a position.
- No order placement, exchange client, API key for trading, or leverage.
- No scheduler and no long-running daemon in v1. The CLI is invoked by cron, a
  systemd timer or the owner.

## Scope of v1

- Deliver a `strategy-engine` result JSON file (`kind = "signals"`).
- Risk-check every signal at its candle-close time, so replay is deterministic.
- Persist an outbox row per signal and send it to one or more sinks:
  `console` (stdout), `jsonl` (append-only file) and `telegram` (optional,
  environment credentials).
- Skip a signal id that was already delivered; retry a `pending` or `failed`
  outbox row without re-checking risk, including a bounded exponential-backoff
  `retry` command.
- Paper-track approved signals: open at entry, close at stop or target on
  `tick`, and report realized P&L.
- Deterministic text and JSON. No wall clock in a notification; the signal's
  candle close is the event time.

## Domain model

All prices and money are `Decimal`; times are UTC epoch milliseconds. Confidence
is the only `float`.

**`Notification`** — the stable thing a sink receives:

| Field | Type | Meaning |
|---|---|---|
| `signal_id` | `str` | `strategy:symbol:timeframe:candle_open_ms` |
| `strategy_id` | `str` | Proposal source |
| `symbol`, `timeframe` | `str` | Market identity |
| `side` | `str` | `buy` in v1 |
| `entry_price`, `stop_price`, `target_price` | `Decimal` | Trade levels |
| `confidence` | `float` | Copied from the signal |
| `rationale` | `str` | Copied from the signal |
| `created_at_ms` | `int` | Candle close |
| `expires_at_ms` | `int` | Signal expiry |
| `approved` | `bool` | Risk decision |
| `approved_quantity`, `approved_notional` | `Decimal` | Zero when rejected |
| `risk_amount`, `reward_risk` | `Decimal` | Zero when rejected |
| `reasons` | `tuple[str, ...]` | Stable rejection reasons; empty on approval |

**`PaperTrade`** — one approved signal tracked on paper:

| Field | Type | Meaning |
|---|---|---|
| `signal_id` | `str` | Primary key; one trade per signal |
| `symbol` | `str` | Market |
| `quantity` | `Decimal` | Approved quantity |
| `entry_price`, `stop_price`, `target_price` | `Decimal` | Trade levels |
| `opened_at_ms` | `int` | Signal candle close |
| `closed_at_ms` | `int \| None` | Close time, `None` while open |
| `exit_price` | `Decimal \| None` | Fill price, `None` while open |
| `exit_reason` | `str \| None` | `stop` or `target` |
| `realized_pnl` | `Decimal \| None` | Net of zero fees in v1 |

**`DeliveryRecord`** — outbox and audit row: signal id, status (`pending`,
`delivered`, `rejected`, `failed`), notification payload and error text.

**`RetryOutcome`** — result of retrying one outbox row: signal id, terminal
status (`delivered` or `failed`), attempt count and optional error.

## Delivery flow

For each signal in file order:

1. If a delivery row exists for `signal_id`:
   - `delivered` or `rejected`: skip and report as such.
   - `pending` or `failed`: resend the stored payload; do not re-check risk.
2. If an approval for `signal_id` already exists, recover from the stored
   decision instead of marking and checking again; otherwise mark the risk
   account at the signal's candle close with the signal entry price and build a
   `TradeProposal`. A future-dated signal (created after the local clock) is
   evaluated at the local clock so risk rejects it as `stale_signal` instead of
   accepting future state.
3. Call `RiskService.check` with `now_ms = signal.created_at_ms`.
4. If rejected: store a `rejected` outbox row and do not send a trade alert.
5. If approved: persist a `pending_opens` intent with the rendered notification
   payload and open time, then call `RiskService.record_fill` with one full OPEN
   fill at the entry price, fee zero and deterministic key
   `delivery-open:<signal_id>`. Persist the paper trade and the `pending` outbox
   row, then delete the pending-open intent.
6. Send the notification to every configured sink. Mark the row `delivered`; on
   a sink error mark it `failed` and raise `DeliveryError`.

The outbox makes local delivery idempotent. A crash between the risk fill and
the paper trade or outbox insert is auto-recovered on the next `tick` even
without replaying the original signal, and is also recovered before resending a
`pending` or `failed` row on replay or bounded retry. The stored pending-open
payload, decision and approval must match the signal, the idempotent fill must produce a full risk
position, and any existing paper trade or outbox row must match; the missing
risk fill, trade or `pending` outbox row is recreated, and recovery never sends
directly -- the outbox retry or replay sends. Inconsistent stored state fails
closed with a store error. Open and exit fills use deterministic keys, so
replaying after a crash is a no-op for state already committed. `tick` persists
the chosen exit in `pending_exits` before the risk close; a crash after the risk
close and before the trade close replays the stored exit even if the mark has
moved, then closes the trade and removes the pending row atomically.

### Bounded outbox retries

`retry` / `DeliveryService.retry_outbox(max_attempts=3, backoff_ms=1000)` scans
`pending` and `failed` outbox rows in store order, recovers any pending open
for the row, and resends each stored payload without re-checking risk. A failed
attempt sleeps
`backoff_ms * 2^(attempt-1)` before the next attempt, capped at `max_attempts`
per row; one row failing never stops later rows. `delivered` and `rejected` rows
are skipped. After exhaustion the row stays `failed` with its last error and the
CLI exits `2`. `max_attempts` must be positive and `backoff_ms` non-negative.
There is no background daemon; an owner or scheduler invokes `retry`.

## Paper tracking

`tick` takes a price map and a time. It first recovers any persisted
`pending_opens` intent whose risk fill, paper trade or outbox row is missing,
without sending notifications. Then, for each open trade whose symbol has a
price:

- `price <= stop`: close at `min(stop, price)` with reason `stop`.
- `price >= target`: close at `target` with reason `target`.
- otherwise leave it open and mark the risk account.

Prices must be non-empty, positive and finite. `tick` rejects a timestamp
earlier than the risk account's last mark before writing any pending exit or
risk fill; replaying a persisted exit still uses its original close time.

Stops are checked before targets. This is conservative and deterministic. The
chosen exit is persisted in `pending_exits` before the risk call, so replay
after a crash uses the original exit price, reason and time rather than a new
mark. The close is a full `RiskService.record_fill` CLOSE with zero fee and
deterministic key `delivery-exit:<signal_id>`; `close_trade` deletes the pending
row in the same transaction. v1 ignores partial fills and slippage; those belong
to `execution`.

## Sinks

```python
class Sink(Protocol):
    name: str
    def send(self, notification: Notification) -> None: ...
```

- **`console`** prints a stable multi-line message to stdout.
- **`jsonl`** appends one compact JSON object per notification, sorted keys.
  Each write is a single `write` call followed by `flush`.
- **`telegram`** sends the rendered text through the Bot API. Credentials come
  only from `NOMICRONIX_TELEGRAM_BOT_TOKEN` and
  `NOMICRONIX_TELEGRAM_CHAT_ID`. Missing credentials are a configuration error.
  Tokens are never logged or stored. Tests inject a fake transport; no test
  touches the network.

A notification always includes the signal id, so a consumer can de-duplicate
even if a retry happens after a process crash.

## CLI

```bash
# Risk-check and deliver a strategy-engine result
uv run python -m nomicronix.signal_delivery deliver \
    --signals results/btc-signals.json \
    --sink console --sink jsonl --jsonl data/deliveries.jsonl

# Optional Telegram sink (credentials from the environment)
export NOMICRONIX_TELEGRAM_BOT_TOKEN=...
export NOMICRONIX_TELEGRAM_CHAT_ID=...
uv run python -m nomicronix.signal_delivery deliver \
    --signals results/btc-signals.json --sink telegram

# Retry pending or failed outbox rows with bounded exponential backoff
uv run python -m nomicronix.signal_delivery retry --max-attempts 3 --backoff-ms 1000

# Mark open paper trades against fresh prices
uv run python -m nomicronix.signal_delivery tick \
    --price BTC/USDT=94.50 --at 1735779900000

# Delivery and paper P&L report
uv run python -m nomicronix.signal_delivery report

# Execution promotion gate (0 ready, 2 not ready)
uv run python -m nomicronix.signal_delivery readiness
```

- `--delivery-db` defaults to `data/delivery.sqlite`; `--risk-db` to
  `data/risk.sqlite`.
- `--cash` defaults to 1,000 USDT, matching the risk account.
- Instrument filters default to `quantity_step=0.00001`, `min_quantity=0.00001`
  and `min_notional=10`; `--quantity-step`, `--min-quantity` and
  `--min-notional` override them.
- `--config` defaults to `config/delivery.toml`; `--risk-config` to
  `config/risk.toml`.
- `--sink` is repeatable and overrides the config list.
- `tick` accepts `--prices FILE` (JSON object of symbol to price) or repeated
  `--price SYMBOL=PRICE`. `--at` defaults to the current UTC time.
- `retry` accepts `--max-attempts` (default 3, attempts per pending/failed row)
  and `--backoff-ms` (default 1000, base exponential backoff).

Exit codes:

| Code | Meaning |
|---|---|
| `0` | Command completed, including zero delivered, closed trades or retried rows |
| `1` | Invalid input, config, signal file, store, price map or retry arguments |
| `2` | A configured sink failed to send, `retry` left a row failed, or `readiness` criteria are not met |

Rejected signals do not make `deliver` exit nonzero; risk did its job.

## Configuration file

`config/delivery.toml` holds defaults:

```toml
[delivery]
sinks = ["console"]
jsonl_path = "data/deliveries.jsonl"
quantity_step = "0.00001"
min_quantity = "0.00001"
min_notional = "10"
```

Unknown sink names, non-positive instrument values and malformed TOML are
rejected. CLI flags override file values. Selecting `telegram` without both
environment variables fails before any delivery.

## Execution promotion gate

`execution` may not be built until the paper record is credible. `readiness`
scores the ledger against the `[promotion]` table and exits `0` only when all
criteria pass, `2` when the record is not ready and `1` on bad input.

| Criterion | Default | Meaning |
|---|---|---|
| Closed paper trades | `>= 30` | Enough samples to look at |
| Track-record days | `>= 28` | Spans more than one market mood |
| Expectancy after costs | `> 0` USDT/trade | Charges an assumed 20 bps round trip on fee-free paper fills |
| Paper max drawdown | `<= 5%` | Half the live kill-switch limit |
| Delivery health | 0 failed, 0 pending | A broken alert channel invalidates the record |
| Ledger integrity | delivered ids == trade ids, 0 pending exits, 0 pending opens | Every approved alert has a paper trade; no orphan rows or unresolved opens/exits |

`--json` emits the same report with `kind = "execution-readiness"`, Decimal
values as strings and one entry per criterion. The gate is a minimum bar, not
proof of edge; passing it authorizes building `execution`, not trading.

## Persistence

One SQLite database at `data/delivery.sqlite` (WAL and a 30-second busy timeout):

- `deliveries`: one row per signal id with status, payload JSON, error and
  record time. Primary key `signal_id`.
- `paper_trades`: one row per approved signal id with entry, stop, target,
  quantity, open/close times, exit price/reason and realized P&L.
- `pending_exits`: chosen exit price, reason, close time and realized P&L held
  between the risk close and the paper-trade close; deleted with the close. Primary key
  `signal_id`.
- `pending_opens`: notification payload and open time held between the approval
  and the paper-trade/outbox write; written before the risk open fill and
  deleted after both rows exist. Primary key `signal_id`. Read-only stores opened
  on older ledgers without this table treat it as empty.

The risk database remains the source of truth for cash, equity, open positions
and the decision journal. Delivery never writes those tables directly; it calls
`RiskService`.

## Guarantees

- **Risk decides.** No signal is delivered as tradeable without an approved
  `RiskDecision`; no position is opened except through `record_fill`.
- **Deterministic replay.** Signal time comes from the candle, not the wall
  clock. Re-running the same file with the same databases does not duplicate a
  delivery or a trade.
- **Auditable.** Every consumed signal has an outbox row, including rejected
  ones, and every paper trade names its signal id.
- **No secrets in git.** Telegram credentials are environment-only and never
  serialized.
- **Explicit failure.** Bad files, bad prices and sink errors fail loudly with
  nonzero exit codes; nothing is silently dropped.

## Known limitations

- Paper fills are full, fee-free and at the planned price. Real execution will
  add fees, slippage and partial fills.
- One position per symbol, inherited from `risk-engine`; no pyramiding.
- No scheduler, background retry daemon or rate-limit handling. `tick` and
  `retry` are owner-invoked; retries are bounded per invocation. The operational
  `scripts/paper_cycle.py` wrapper holds an advisory single-instance lock for a
  live cycle so overlapping runs skip cleanly instead of racing on the ledgers;
  `--dry-run` takes no lock, reads no market database and a crashed process's
  lock is released by the OS. Its relative paths resolve against the repository
  root, and a stale latest candle is not used as a tick mark.
- **Read-only promotion gate.** `readiness` opens the delivery ledger with
  SQLite `mode=ro` and fails closed on a missing or uninitialized database
  without creating it. A sink failure on an early signal does not drop later
  signals from the same file: each is still recorded in the outbox for retry.
- **Ledger integrity.** Readiness compares delivered and paper-trade signal-id
  sets and refuses any unresolved pending exit or pending open, not just equal
  row counts.
- Telegram is the only remote sink. Email and webhooks are future work.
- The promotion gate is a minimum bar, not proof of edge.
- Signals are research inputs and paper trades are not evidence of future
  profit.

## Decisions taken for the spec's open questions

| Question | Decision |
|---|---|
| Delivery input | A `strategy-engine` JSON result, plus a library API for candidates |
| Risk timing | Signal candle close, so replay is deterministic |
| Rejected signals | Recorded in the outbox, never sent as trade alerts |
| Duplicate handling | Outbox keyed by signal id; delivered and rejected rows are skipped |
| Retry behaviour | Pending and failed rows resend the stored payload without re-checking; `retry` retries them with bounded exponential backoff |
| Paper fills | Full, fee-free, at entry; stops before targets |
| Gap handling on a stop | Close at the worse of stop and mark price |
| Credentials | Environment variables only, never persisted or printed |
| Remote sink | Telegram Bot API; console and JSONL work offline |
| Scheduling | Owner-invoked CLI; no daemon in v1 |
| Execution gate | Measurable readiness criteria in `[promotion]`; `readiness` exits 2 until met |
