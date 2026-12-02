# Curva3 — Checkpoint 1 candle-engine test build

This package is based on the Curva3 repository checkpoint `065827f663300cf673c578d9f5f147c9f3c751b3` and the current project files supplied in the conversation. It adds the Checkpoint 1 event-time tick aggregator and connects it to the existing Pocket Option → CSV/HST → chart pipeline.

## What changed

1. **Independent tick buckets** — every tick is assigned to its own asset/timeframe/minute bucket. A late tick updates its original minute instead of replacing the currently forming minute.
2. **Event-time OHLC** — for live ticks, Open is chosen from the earliest tick timestamp, Close from the latest tick timestamp, and High/Low include every accepted tick in that bucket.
3. **History handoff** — platform history seeds the bucket map; ticks buffered during history loading are replayed by timestamp before live streaming resumes.
4. **Authoritative backfill** — a backfill can replace an existing incorrect candle as well as restore a missing timestamp. It no longer treats `int` timestamps as if they were the `datetime` keys in `AssetState.candles`.
5. **No fake prices in output** — missing minutes are reported as gaps. Legacy CSV rows marked `Synthetic=1` are ignored by the writer, backfill quality reader, and chart API. CSV and HST are written from the same real-candle rows.
6. **Delayed history acceptance** — a valid historical batch is not discarded merely because its newest closed candle is behind the device's current minute; the gap-repair process handles the lag.
7. **Diagnostics and tests** — writer counters expose missing intervals, late updates, accepted merges, dropped/out-of-window bars, future rejects, writes, and failures.

## Important accuracy boundary

OHLC can only be identical to the platform when the bridge receives the same underlying ticks and the platform uses the same event timestamps and timeframe boundaries. A tick that never reaches the client cannot be reconstructed. This build does not invent prices to hide missing data; it leaves the interval visible and attempts to retrieve the real candle from platform history.

The platform's historical candle contains OHLC but not the timestamps of its first and last constituent ticks. Therefore, once live ticks begin arriving for a history-seeded bucket, the historical Open is preserved as the source baseline while live High/Low and event-time Close are updated from observed ticks. This is a deliberate limitation of the available data, not a claim that unobserved tick order can be recovered.

## Requirements

- Python 3.8 or newer
- Bash (Termux supports this)
- A private Pocket Option **DEMO** `session.har` file in this project root
- MetaTrader 4 terminal if HST output is required

Install dependencies:

```bash
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

`session.har` is intentionally not included in this ZIP because it contains session credentials. Copy your own private HAR file into the project root. Do not upload it to GitHub or share it.

### Optional MT4 terminal path

All services now use one shared path resolver. If the bridge runs outside the MT4 terminal folder, set the terminal root before starting it:

```bash
export MT4_TERMINAL_DIR="/path/to/MetaQuotes/Terminal/<terminal-id>"
export MT4_SERVER_NAME="MetaQuotes-Demo"
```

`MT4_TERMINAL_DIR` must point to the terminal root containing `MQL4/Files` and `history/`. If it is not set, the project uses its own `Files/` directory for CSV/dashboard data; HST output is disabled until a valid MT4 terminal root is configured. `KOVEER_FILES_DIR` is an optional override when all services must use a different shared Files directory.

## Verify before starting

```bash
python verify_candle_engine.py
```

The verification script compiles every project Python source file, checks that the key engine/writer/recovery/chart entry points exist, and runs the offline unit tests. The tests cover out-of-order ticks, separate minute buckets, late-tick routing, duplicate/invalid ticks, bucket retention, history freshness, authoritative OHLC replacement, synthetic-row exclusion, and CSV/HST record consistency.

A successful offline check does not authenticate to Pocket Option and cannot verify a live MT4 terminal session. Those two checks require your own account session and terminal.

## Start / status / stop

```bash
./start.sh
./status.sh
./stop.sh
./restart.sh
```

Services bind to loopback:

- Dashboard: `http://127.0.0.1:8080`
- Chart: `http://127.0.0.1:8081/chart.html`

Logs and PID files are kept in `logs/` and `run/`.

## Data flow

1. `po_auth.py` reads the private DEMO HAR.
2. `po_client.py` receives Pocket Option ticks and uses `tick_aggregator.py` to build event-time candles.
3. `multi_runner_2.py` routes each candle to the matching `AssetState` and `CandleWriter`.
4. `candle_writer.py` maintains the rolling 400-minute window of real bars and writes the same ordered rows to CSV and MT4 HST.
5. `multi_runner_2.py` scans mature gaps and fetches authoritative platform history to restore missing candles and correct existing bars.
6. `chart_api.py` reads the canonical CSV and never displays legacy synthetic rows.

## Data and safety notes

- `Files/active_assets.txt` controls the selected symbols.
- The project does not require deleting `Files/`, CSV history, HST history, or the HAR to restart.
- `cleaner.bat` and other cleanup utilities are not normal restart commands. Inspect any cleanup utility before running it.
- Keep a backup of your existing `Files/` and MT4 `history/` directories before replacing a live installation.
