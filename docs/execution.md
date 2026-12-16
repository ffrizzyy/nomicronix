# execution

`execution` turns an approved signal into a spot market order, in stages, without
ever bypassing `risk-engine`. It is the only module allowed to hold exchange API
credentials or call a private endpoint, and it has no withdrawal path.

**Spot only, long only, market orders only.** No leverage, futures, margin,
shorts or autonomous trading.

## Status

Stages 1 and 2 are built:

| Stage | Config | Behaviour |
|---|---|---|
| 1 · shadow | `stage = "shadow"` | Builds intents, checks risk and slippage, makes no private call |
| 2 · approved | `stage = "approved"` | The owner submits each intent with the exact phrase and `--live` |
| 3 · autonomous | rejected by config | Out of scope for this spec |

Live submission is additionally disabled until `dry_run = false` and
`allow_live = true` are both set in `config/execution.toml`. The repository config
keeps `dry_run = true`, so a fresh checkout cannot place an order.

`signal-delivery readiness` is the promotion gate. It exits `0` only after at
least 30 closed paper trades over 28 days with positive expectancy after assumed
costs. `execution submit` enforces the same criteria in-process by reading the
delivery ledger read-only (`--delivery-db`, default `data/delivery.sqlite`) and
the `[promotion]` table from `--delivery-config` (default
`config/delivery.toml`, falling back to the same defaults when absent) before it
touches the exchange; a failing report refuses the order with exit `2`, and a
missing, uninitialized or unreadable ledger or config fails closed without
creating or migrating it. The gate is on by default (`require_readiness = true`)
and is skipped only when the owner deliberately sets `require_readiness = false`.

## Safety gates

Every `submit` must pass all of these before the exchange is touched:

1. The exact phrase `PLACE ORDER`.
2. `--live` on the command.
3. `dry_run = false` in the validated config.
4. `allow_live = true` and `stage = "approved"`.
5. The intent is `awaiting_approval`, not stale and not expired.
6. No open position already exists for the symbol.
7. The signal-delivery readiness report is `ready` (unless
   `require_readiness = false`). A missing checker fails closed.
8. The current best ask is strictly above the stop, below the target, and has
   not moved beyond `max_slippage_bps` from the signal entry.
9. `RiskService.status().trading_allowed` is true (kill switch clear, fresh mark
   that is not in the future, daily loss and drawdown inside limits).
10. `reconcile` is clean: no unknown orders, missing orders, mismatched orders
    or unexplained positions.

An intent already `submitted` may always be resumed and polled, even if
readiness later drops, so an in-flight order is never abandoned. Readiness only
blocks a new order.

`flatten` is the only command that works while the kill switch is engaged,
because it can only reduce exposure. Each sell is capped at the actual exchange
balance, then capped at the symbol's market max quantity and rounded down to its
allowed quantity step; the sell is never rounded up. Positions that exist only
in the paper book, quantities that round down to zero, sells below the exchange
minimum quantity, and sells below minimum notional at the live ticker bid are
skipped and reported instead of sent. Every skip journals its reason
(`no_exchange_balance`, `symbol_filters`, `min_quantity`, `market_price`,
`min_notional`, `recovery_failed`) under a `flattened` event; a failed filter or
ticker probe skips that position so other positions can still close. `flatten`
reports a `skipped_reasons` map alongside the skipped signal ids.

The panic path keeps working after individual exchange failures and reports them
instead of aborting the whole flatten. A failed open-order cancel, fill apply,
sell create/lookup, poll, timed-out cancel or sell validation is journaled as a
`flattened` `error` event with `subject`, `stage`, `code` and `message`, added to
`FlattenResult.errors`, and the loop continues with the next order or position.
A failed `open_orders` probe is recorded while positions still close; a failed
`balances` probe is recorded and the position loop is skipped because sells
cannot be sized safely. An ambiguous sell-create error triggers a lookup by
client order id, and a recovered order is journaled as `sell_recovered` rather
than reported as a failure. When a sell times out, `flatten` cancels it before
reporting so it cannot fill unseen later, and uses the cancel snapshot's latest
filled quantity and average price for risk and the close report. A canceled sell
whose cancel probe fails or still reports the order open is left unresolved as
an `error` event instead of being journaled as a close; the risk position stays
open and the next run recovers it. A fill refused by the risk book during a
cancel apply or close is journaled as an error too, so the remaining orders and
positions still close. Each close reports its requested/filled quantity, average
price, fee and base-asset fee; a close covers the requested quantity when
`filled_quantity + base_fee` does, matching the risk book. Any error, timeout,
skip or partial sell makes the flatten incomplete and exits `3`.

Each sell attempt gets its own client order id (`flatten:{signal_id}:{attempt}`)
and is journaled as a `flattened` `sell` event before the exchange call. Before
selling, `flatten` resolves any earlier `sell` event that has no `close` or
`sell_missing` event: it looks up the attempt by client order id, cancels a
still-open order, validates identity, side, quantity and fee currency, and
applies the fill to risk with the same exchange-order fill key before
journaling a recovered `close`. An attempt the exchange never saw is journaled
`sell_missing` and retried with the next attempt number. A lookup, cancel or
validation failure journals a `recover` / `recover_cancel` error, leaves the
attempt unresolved, skips that position with `recovery_failed`, and still lets
the other positions close; the next run retries recovery. Close fills use the
exchange order id in their durable fill key, so retrying `flatten` after a
partial fill or a crash after the risk commit recognizes the committed fill and
is idempotent rather than colliding with the first close or reporting a replay
as overfilled. An exchange order whose side is not `sell`, or
whose client id, symbol or fill values do not match the attempt, is rejected as
`wrong_order` / `overfilled` / `bad_fill` and never reported as a close.

## Preflight

`preflight` answers "could this host place an order right now?" without touching
an order endpoint:

```bash
uv run python -m nomicronix.execution preflight
uv run python -m nomicronix.execution preflight --json
```

It checks the three config switches (`dry_run`, `allow_live`, `stage`),
credentials in the environment (masked), spot-only, key permissions and IP
restriction when the exchange reports them, clock skew, risk status, read-only
reconciliation and the readiness report. The risk check reads the risk database
read-only and requires `trading_allowed`: kill switch clear, a fresh risk mark,
and daily loss and drawdown inside limits. The reconciliation check compares
submitted intents, open orders and balances with the risk book without applying
snapshots, attaching ids or journaling: an unclean exchange state, a pending
terminal update or an unreadable execution journal blocks READY, and a missing,
uninitialized or unreadable execution database is never created or migrated. The
readiness check also reads the delivery ledger read-only and loads the
`[promotion]` criteria from `--delivery-config`; a missing explicit config, or a
missing, uninitialized or unreadable ledger, is a blocking check and is never
created or migrated. A missing, uninitialized or unreadable risk database is
likewise a blocking check and is never created by preflight. Exit `0` means every blocking
check passed, `2` means at least one did not, and `1` means the config or input
is invalid.

A `[WARN]` check does not block: an exchange that does not expose permissions
or an IP-restriction flag cannot be verified in code, and server time may be
unavailable. Those stay manual dashboard checks. Preflight never places, cancels
or changes an order and never writes the risk, execution or delivery journals.
When it reports pending reconciliation updates, run `reconcile` to apply them
before submitting.

### Key permissions

ccxt has no permission probe for Binance, so the adapter reads the signed
account-restrictions endpoint (`GET /sapi/v1/account/apiRestrictions`) and maps
the dashboard switches: `enableWithdrawals` becomes `withdraw`,
`enableSpotAndMarginTrading` becomes `spot-and-margin`. A key that can withdraw
is refused before any order path is built. If the probe is unavailable the check
is a warning, since no code can answer the question; if the probe *fails*, the
check fails — an unverified key is not trusted with an order.

The same payload carries `ipRestrict`. Preflight reports `ip-restriction`:
`[PASS]` when the key is IP restricted, `[FAIL]` when it is explicitly false or
the probe fails, and `[WARN]` only when the exchange client exposes no flag at
all. Startup (`build_adapter`) refuses an explicitly unrestricted key before any
private command path; an exchange that omits the flag remains a manual dashboard
check.

### When the trading API is blocked

The public market-data mirror (`data-api.binance.vision`) serves candles and
ticker snapshots, but private endpoints — account, order, cancel — exist only on
`api.binance.com` and its `api1`–`api4` siblings. On a network where those hosts
are unreachable, preflight reports:

```
[FAIL] clock-skew: the binance trading API is unreachable from this machine
       (network_error); no live order can be placed from here and the clock was
       not measured
```

That is not a clock problem and no key fixes it: run execution on a host that can
reach the trading API. Paper trading still works through the mirror, because the
paper loop never calls a private endpoint.

## Credentials

Environment only. The CLI never accepts keys as flags and never writes them to
config, journals or output.

```bash
export NOMICRONIX_BINANCE_API_KEY=...
export NOMICRONIX_BINANCE_API_SECRET=...
```

Use a **trade-only** key with withdrawals disabled, restricted to the host's IP.
When the exchange exposes permissions, startup refuses a key that can withdraw
or explicitly reports `ipRestrict = false`; when the probe fails, startup
refuses too, because the key is unverified. Only when the exchange exposes no
permission endpoint at all does the CLI fall back to printing a trade-only
reminder on every private command. Only the last four characters of the key are
ever shown.

Public commands (`shadow`, `status`, `show`) need no credentials. `preflight`
also runs without them, reporting the missing key as a blocking check instead of
exiting early, so one run shows every blocker.

## Commands

```bash
# Stage 1: create intents from an approved signal file (no private call)
uv run python -m nomicronix.execution shadow \
    --signals results/btc-signals.json

# Inspect the journal
uv run python -m nomicronix.execution status
uv run python -m nomicronix.execution show --intent nx-1b2a5ef73e8f6887c56b0feaa35bddd9

# Stage 2: submit one intent (all four live gates are required)
uv run python -m nomicronix.execution submit \
    --intent nx-1b2a5ef73e8f6887c56b0feaa35bddd9 \
    --confirm "PLACE ORDER" --live

# Cancel one open order
uv run python -m nomicronix.execution cancel --intent nx-...

# Compare the journal, the exchange and the risk book
uv run python -m nomicronix.execution reconcile

# Read-only live-readiness report (no order endpoint, exit 0 ready / 2 not ready)
uv run python -m nomicronix.execution preflight

# Panic button: cancel every open order, market-sell every open position
uv run python -m nomicronix.execution flatten --confirm "FLATTEN NOW"
```

| Option | Meaning |
|---|---|
| `--signals` | Strategy-engine result (`schema_version = 1`, `kind = "signals"`) |
| `--execution-db` | Order journal; default `data/execution.sqlite` |
| `--risk-db` | Risk database; default `data/risk.sqlite` (shared with `signal-delivery` paper trades; point live execution at a dedicated file) |
| `--delivery-db` | Signal-delivery ledger used by the readiness gate; default `data/delivery.sqlite` |
| `--delivery-config` | Delivery config supplying the `[promotion]` thresholds; default `config/delivery.toml` |
| `--risk-config` | Risk limits; default `config/risk.toml` |
| `--config` | Execution config; default `config/execution.toml` |
| `--cash` | Initial cash for a fresh risk database; default `1000` |
| `--intent` | Intent id for `show`, `submit`, `cancel` |
| `--confirm` | Exact confirmation phrase |
| `--live` | Required, together with `dry_run = false`, to submit |
| `--json` | Machine-readable output |

### Exit codes

| Code | Meaning |
|---|---|
| `0` | Command completed, including zero intents |
| `1` | Invalid input, config, credentials, intent state or phrase |
| `2` | Risk refused the signal or the submission, or `preflight` found a blocking check |
| `3` | Exchange or reconciliation error; books are not proven consistent |
| `4` | Live submission is disabled by the stage, config or missing `--live` |

Every refusal and rejection is journaled, never silently dropped.

## Configuration

[`../config/execution.toml`](../config/execution.toml) is safe by default:

```toml
[execution]
exchange = "binance"
market_type = "spot"
dry_run = true
allow_live = false
stage = "shadow"
max_slippage_bps = 50
max_intent_age_ms = 300000
order_timeout_ms = 60000
poll_interval_ms = 1000
max_clock_skew_ms = 2000
require_readiness = true
quantity_step = "0.00001"
min_quantity = "0.00001"
min_notional = "10"

```

The loader rejects unknown keys or tables, a non-spot `market_type`,
`stage = "autonomous"`, negative numbers, a non-positive timeout or step, and
`dry_run = false` without `allow_live = true`.

The three instrument keys remain execution-side defaults for risk checks. Before
a live order is sent, `submit` fetches the exchange's symbol filters (`LOT_SIZE`,
`MARKET_LOT_SIZE`, `PRICE_FILTER`, `NOTIONAL`) and validates the approved
quantity and current ask against them. An unsendable intent is rejected and
journaled with the failing reasons (`min_quantity`, `max_quantity`,
`quantity_step`, `min_notional`, `min_price`, `max_price`, `price_step`); the
approved size is never silently changed. If the filter probe fails or reports no
usable filter, submission is refused and the intent stays awaiting approval.

## Order flow

1. `shadow` loads each signal and re-runs `RiskService.check` at the candle
   close. A rejected check is journaled and never becomes an order.
2. For an approval it fetches the public ticker, applies the expiry, staleness,
   stop/target and slippage guards, and writes the intent with the exact
   approved quantity.
3. `submit` checks readiness before any private exchange read, then reconciles
   before the duplicate-position gate so a pending exchange fill is applied to
   the risk book first. It then re-fetches the ticker, re-checks the stop/target
   and slippage guards, validates the quantity and ask against the exchange
   symbol filters, re-marks risk and sends a **spot market** order whose client
   order id is a deterministic `nx-` plus a truncated SHA-256 digest of the
   signal id (at most 36 characters, the Binance limit). The quantity reaches
   ccxt as an exact decimal string (never through `float`), so no precision is
   lost between `Decimal` sizing and the order request.
4. It polls until terminal or `order_timeout_ms`; the timeout clock starts when
   polling begins, after pre-send checks. A timeout leaves the intent
   `submitted`; `reconcile` then matches it by client id, checking open orders
   first and then querying the exchange by client order id, attaches the
   exchange order id when it can, applies the exchange snapshot to the journal
   and risk book, and otherwise reports it as missing for the owner to resolve.
   Nothing is ever auto-resubmitted.
5. Exchange fills are aggregated and reported to `RiskService.record_fill` as
   one increment per exchange update. Each increment carries a deterministic
   fill key, so replaying the same exchange update after a crash is a no-op. A
   full fill consumes the approval; a canceled remainder calls
   `RiskService.expire_approval`. A crash after expiry but before the terminal
   intent write replays safely: an already-consumed approval is not expired a
   second time.

A standalone `cancel --intent <id>` applies the exchange's cancel snapshot through
the fill reporter and expires any canceled remainder. If the exchange still
reports the order open after the cancel request, the snapshot is journaled but
the command fails with a `still_open` exchange error (exit `3`) and the intent
stays active, so an accepted-but-asynchronous cancel is never reported as done.

## Partial fills

`risk-engine` v1.1 accepts one positive piece at a time:

- `0 < quantity <= approved_quantity - filled_quantity`;
- the approval is consumed only when the pieces reach the approved quantity;
- a canceled remainder is expired, after which no later fill can use it.

Execution stores the cumulative `filled_quantity` and
`average_fill_price` on the intent. The incremental price is derived from the
change in cumulative notional, so several pieces do not distort the position's
entry price. Fees are reported as the change in cumulative fee, split by the
exchange-reported fee currency. A quote-asset fee (or a fee with no reported
currency) is charged in quote; a base-asset fee reduces the risk position's base
quantity while the approval still consumes the gross filled quantity, and a sell
base fee counts toward the position reduction. The adapter records the single
fee currency and refuses an order whose fee entries mix currencies or name an
asset that is neither the symbol's base nor quote asset; the order stays
unapplied and reconciliation reports it as mismatched.

Fill keys are durable in the risk database (`fill_keys`), so a crash between the
risk commit and the execution journal commit can be replayed safely: the second
report finds the key and returns the already-committed state instead of opening
the position twice. Because a later exchange snapshot can carry a larger
cumulative fill than the crashed journal update, the approval also stores
cumulative filled notional, quote fee and base fee. Replay derives the exact
remaining increment from those totals and reports only that increment to risk;
if risk already applied the full exchange quantity, the journal is caught up
without a second risk call, and the event records `recovered_from_risk`,
`risk_filled_baseline`, `risk_increment_quantity` and (when nonzero)
`risk_increment_price`. A legacy database whose partial approval predates these
columns fails closed instead of guessing the accounting. `flatten` uses the same
mechanism for its close fills, keyed by the exchange order id so sequential
partial flatten attempts stay distinct.

## Reconciliation

`reconcile` is mandatory before every submission and is safe to re-run:

1. Fetch every open order and all balances.
2. Match each local `submitted` intent to its exchange order by exchange id, or
   by client id when a submit outcome is unknown. The open-order list is checked
   first, then the exchange is queried by client order id so an order that filled
   before its exchange id was journaled is recovered instead of staying missing.
   A match attaches the exchange order id and journals a `reconciled` event. The
   exchange snapshot is applied through `FillReporter`: partial fills are
   reported once by increment, and a terminal snapshot drives `filled`,
   `canceled`, `rejected` or `failed` and expires any canceled remainder. The
   order must agree with the intent on client id, symbol, side, quantity and
   exchange id; otherwise it is not applied.
3. Report:
   - `missing_orders`: a local submitted intent with no exchange order found by
     exchange id, open-order list or client-order-id lookup;
   - `unknown_orders`: an open exchange order with no local submitted intent;
   - `mismatched_orders`: an exchange order whose identity, side or quantity
     disagrees with the local intent, or a snapshot the risk book refuses;
   - `unknown_positions`: a non-quote balance with no risk position, or a risk
     position whose size differs in either direction from the exchange balance.
4. Return clean only when all four sets are empty.

An unclean report exits `3` and blocks submissions. Mismatches are journaled as
`reconciled` events. There is no "ignore" flag.

## Persistence

One SQLite database at `data/execution.sqlite` (WAL and a 30-second busy timeout):

- `intents`: intent id, signal id, symbol, side, quantity, entry/stop/target,
  approved notional, timestamps, state, cumulative filled quantity and average.
- `orders`: the latest exchange snapshot per client order id, including the fee
  currency when the exchange reports one.
- `events`: append-only journal (`intent_created`, `shadowed`, `approved`,
  `submitted`, `partially_filled`, `filled`, `canceled`, `rejected`, `failed`,
  `refused`, `reconciled`, `flattened`).

Execution writes risk state only through `RiskService`. It never writes the risk
tables directly.

## Testing

```bash
uv run pytest tests/execution -m "not network" --cov=nomicronix.execution --cov-fail-under=90
uv run pytest tests/execution -m network   # opt-in public ticker only
```

Every offline test uses `FakeAdapter`; no test needs credentials or the network.
The opt-in contract test reads a public ticker and cannot place an order.

## Known limitations

- Binance through `ccxt`, spot, long only, market orders only.
- One symbol per signal; no OCO brackets, exchange-side stops or portfolio
  rebalancing.
- `submit` validates the exchange's live symbol filters but does not quantize:
  an intent whose approved quantity or the current ask violates a filter is
  rejected for a fresh signal rather than resized. `flatten` is the exception
  because it only reduces exposure: it caps and rounds the sell quantity down
  to the exchange step/max and skips dust or below-minimum-notional sells with
  journaled reasons.
- `reconcile` validates and applies exchange snapshots, including terminal
  fills and cancels, recovering an unconfirmed order by client order id. An order
  the exchange cannot find by exchange id or client order id stays missing and
  manual, and nothing is ever auto-resubmitted.
- Fill reporting to `risk-engine` and the execution journal use separate SQLite
  transactions. The durable fill key makes a replay safe, but the two writes
  remain separate commits.
- `preflight` verifies withdrawals are disabled and IP restriction through
  Binance's account restrictions endpoint. An explicit `ipRestrict = false`
  blocks preflight and startup; an exchange that omits the flag is a warning and
  stays a manual dashboard check. If the permission probe fails, the key is
  unverified and preflight blocks. It also reports the read-only risk,
  reconciliation and readiness status, so an engaged kill switch, stale or
  future-dated mark, loss-limit breach, unclean or pending reconciliation or
  missing delivery or execution ledger blocks READY.
- Stage 3 autonomy is out of scope.
- Live trading is never risk-free. Nothing here is a profit guarantee.
