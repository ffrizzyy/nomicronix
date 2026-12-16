# Running the paper cycle on a VPS

The paper loop is a one-shot cycle that should run every hour. A desktop that
sleeps or shuts down cannot enforce stops, and an open position can then gap
through its stop (this cost 4.5× the intended risk on 2026-12-15). This
directory moves the loop to an always-on Ubuntu host.

Paper trading uses **public market data only**. No API key belongs on the VPS
until live trading is a decision, and that needs a separate cutover.

## What the bootstrap does

- installs `git`, `curl`, `sudo` and `uv`
- creates the `nomicronix` service user and clones the repo to
  `/opt/nomicronix/app`
- runs `uv sync --frozen`
- installs `nomicronix-paper.service` and `nomicronix-paper.timer`
- deliberately does **not** enable the timer

The timer runs `scripts/paper_cycle.py` at minute 1 of every hour with
`Persistent=true`, so one catch-up runs after a reboot. A catch-up scans the last
closed candle, not a replay.

## 1. Create the host

The bootstrap targets the Debian/Ubuntu family because it uses `apt-get`.
Ubuntu 24.04 LTS is what it is written against; Debian 12 and Ubuntu 22.04
work too, because `uv` installs Python 3.12 itself. Other distributions are
fine if you install `git`, `curl`, `ca-certificates` and `uv` by hand, then run
the systemd steps from the script.

Anything with 1 vCPU, 1 GB RAM and a few GB of disk is enough. The provider is
not important; Hetzner and DigitalOcean are examples, not requirements. The
only network requirement is outbound HTTPS to
`https://data-api.binance.vision/api/v3`. Latency does not matter for 1h
candles. Live trading later needs a region that can also reach the trading API
and is not geo-restricted by Binance; the key is then pinned to that host.

Examples: Hetzner CX22 (~€4.5/month) or DigitalOcean Basic (~$6/month), in
Frankfurt, Singapore or any region that passes the `curl` check below.

Add the deploy public key (`deploy` key on the Windows machine, usually
`%USERPROFILE%\.ssh\nomicronix_vps.pub`) when the provider asks for an SSH key.
Do not enable a provider firewall rule that blocks outbound HTTPS.

Sanity-check the data mirror from the VPS:

```sh
curl -fsS https://data-api.binance.vision/api/v3/time
```

## 2. Bootstrap

As root on the VPS:

```sh
curl -fsSL https://raw.githubusercontent.com/ffrizzyy/nomicronix/main/deploy/bootstrap.sh -o /tmp/bootstrap.sh
bash /tmp/bootstrap.sh
```

The script is idempotent. It prints the next steps and leaves the timer
disabled on purpose.

## 3. Seed the ledger

From the repository root on Windows:

```powershell
powershell -ExecutionPolicy Bypass -File deploy\copy-ledger.ps1 -HostName <vps-ip>
```

This stops and disables the local scheduled task, checkpoints the SQLite WAL
files, and copies `delivery.sqlite`, `risk.sqlite`, `market.sqlite` and
`deliveries.jsonl` into `/opt/nomicronix/app/data/`.

Do not run the copy while the Windows task is mid-cycle; the script stops it
first.

## 4. Run one cycle, then enable the timer

On the VPS:

```sh
systemctl start nomicronix-paper.service
journalctl -u nomicronix-paper -n 80 --no-pager
```

A good cycle shows `backfill`, six `scan` steps, six `deliver` steps, one
`retry` step and a readiness report. A transient sink failure in a `deliver`
step is handed to `retry`; if a row still cannot be delivered the cycle exits
`2` before readiness. A live cycle holds `data/paper-cycle.lock`; an overlapping
run prints `skipped: another paper cycle is already running` and exits `0`
without touching the ledger. Then:

```sh
systemctl enable --now nomicronix-paper.timer
systemctl list-timers nomicronix-paper.timer
```

Confirm the ledger survived the move:

```sh
cd /opt/nomicronix/app
sudo -u nomicronix /usr/local/bin/uv run --frozen python -m nomicronix.signal_delivery readiness \
  --delivery-db data/delivery.sqlite --risk-db data/risk.sqlite --cash 1000
```

It should print the same closed trades and equity as Windows did. A mismatch
means the WAL checkpoint or the copy was incomplete; stop the timer and redo
step 3.

## Rollback

If the VPS is not viable, on Windows:

```powershell
Enable-ScheduledTask -TaskName "Nomicronix paper cycle"
Start-ScheduledTask -TaskName "Nomicronix paper cycle"
```

Copy any ledger changes back first if the VPS ran cycles. Do not run both
schedulers against separate copies of the ledger at the same time.
