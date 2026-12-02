"""
chart_api.py — KoveerBridge chart API with safe in-memory gap recovery.

Routes:
    GET /chart.html
    GET /api/chart_assets
    GET /api/chart_data?asset=SYMBOL[&last=1]

Recovered real candles are persisted to canonical CSV and MT4 HST files.
"""

from __future__ import annotations

import asyncio
import csv
import json
import math
import os
import re
import threading
from datetime import datetime, timezone
from typing import Any

from flask import Blueprint, jsonify, request, send_from_directory


chart_bp = Blueprint("chart", __name__)

_HERE = os.path.dirname(os.path.abspath(__file__))

from project_paths import resolve_project_paths
_PATHS = resolve_project_paths(__file__)
BASE_DIR = _PATHS.base_dir
FILES_DIR = _PATHS.files_dir

CONTROL_ASSETS = os.path.join(FILES_DIR, "active_assets.txt")
TELEMETRY_FILE = os.path.join(FILES_DIR, "bridge_telemetry.json")

_ASSET_RE = re.compile(r"^[A-Za-z0-9#_-]{1,64}$")

_RECOVERY_LOCK = threading.Lock()

_TIMEFRAME_SECONDS = 60
_RECOVERY_CANDLE_LIMIT = 500

# Gap repair belongs to the engine (multi_runner_2._gap_loop), which already
# holds the live socket. Leave this False so a chart request never opens a
# second connection or blocks on the recovery lock.
RECOVER_ON_REQUEST = False


def _valid_asset_name(asset: str) -> bool:
    return bool(
        _ASSET_RE.fullmatch(str(asset or "").strip())
    )


def _read_active_assets() -> list[str]:
    try:
        with open(CONTROL_ASSETS, "r", encoding="utf-8") as file:
            text = file.read().strip()

        if not text:
            return []

        try:
            data = json.loads(text)

            if isinstance(data, list):
                valid = [
                    str(item).strip()
                    for item in data
                    if _valid_asset_name(str(item).strip())
                ]

                return list(dict.fromkeys(valid))

        except (json.JSONDecodeError, TypeError):
            pass

        valid = [
            line.strip()
            for line in text.splitlines()
            if _valid_asset_name(line.strip())
        ]

        return list(dict.fromkeys(valid))

    except OSError:
        return []


def _get_asset_digits(asset: str) -> int:
    try:
        with open(TELEMETRY_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)

        assets = (
            data.get("assets", {})
            if isinstance(data, dict)
            else {}
        )

        info = (
            assets.get(asset, {})
            if isinstance(assets, dict)
            else {}
        )

        digits = int(info.get("digits", 0))

        if 0 <= digits <= 10:
            return digits

    except (
        OSError,
        ValueError,
        TypeError,
        json.JSONDecodeError,
    ):
        pass

    return (
        2
        if "XAU" in asset.upper() or "XAG" in asset.upper()
        else 5
    )


def _load_csv(csv_file: str) -> dict[int, dict[str, Any]]:
    candles = {}

    if not os.path.isfile(csv_file):
        return candles

    try:
        with open(
            csv_file,
            "r",
            encoding="utf-8",
            newline="",
        ) as file:

            reader = csv.reader(file)

            for row in reader:
                if len(row) < 5:
                    continue

                if row[0].strip().lower() == "time":
                    continue

                try:
                    ts = (
                        int(float(row[0]))
                        // _TIMEFRAME_SECONDS
                    ) * _TIMEFRAME_SECONDS

                    open_price, high, low, close = map(
                        float,
                        row[1:5],
                    )

                    # Synthetic legacy rows are diagnostics only, never chart prices.
                    if len(row) > 6 and row[6].strip().lower() in {"1", "true", "yes"}:
                        continue

                    volume = 0.0

                    if len(row) > 5 and row[5].strip():
                        volume = float(row[5])

                    prices = (
                        open_price,
                        high,
                        low,
                        close,
                    )

                    if ts <= 0:
                        continue

                    if not all(
                        math.isfinite(value) and value > 0
                        for value in prices
                    ):
                        continue

                    if not math.isfinite(volume) or volume < 0:
                        continue

                    if high < max(open_price, close, low):
                        continue

                    if low > min(open_price, close, high):
                        continue

                    candles[ts] = {
                        "time": ts,
                        "open": open_price,
                        "high": high,
                        "low": low,
                        "close": close,
                        "volume": volume,
                    }

                except (
                    ValueError,
                    TypeError,
                    IndexError,
                    OverflowError,
                ):
                    continue

    except OSError:
        return candles

    return candles


def _mt4_time_offset_seconds() -> int:
    """
    Keep the same broker-time conversion used by main_runner.
    """
    try:
        from main_runner import _get_offset_seconds
        return int(_get_offset_seconds())
    except Exception:
        return 0


def _diag_utc(ts: int) -> str:
    try:
        return datetime.fromtimestamp(
            int(ts), tz=timezone.utc
        ).strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return str(ts)


async def _fetch_real_candles_from_po(
    asset: str,
    start_ts: int,
    end_ts: int,
) -> dict[int, dict]:
    """
    Fetch a bounded recent history batch.
    The client is always disconnected in finally.
    Diagnostic logging only; no trading or candle-generation logic.
    """
    client = None

    print(
        "[GAP DIAG] {}: requested range {} -> {} ({} -> {})".format(
            asset,
            start_ts,
            end_ts,
            _diag_utc(start_ts),
            _diag_utc(end_ts),
        ),
        flush=True,
    )

    try:
        from po_auth import extract_auth
        from po_client import PocketOptionClient

        auth = extract_auth()

        client = PocketOptionClient(
            auth,
            debug=False,
        )

        print(
            "[GAP DIAG] {}: connecting recovery client.".format(asset),
            flush=True,
        )

        connected = await client.connect()
        print(
            "[GAP DIAG] {}: connect() returned {}.".format(
                asset, connected
            ),
            flush=True,
        )

        if not connected:
            print(
                "[GAP DIAG] {}: recovery stopped; connection failed.".format(
                    asset
                ),
                flush=True,
            )
            return {}

        history = await client.get_candles(
            asset,
            _TIMEFRAME_SECONDS,
            _RECOVERY_CANDLE_LIMIT,
        )

        history = history or []
        offset = _mt4_time_offset_seconds()

        print(
            "[GAP DIAG] {}: get_candles() returned {} candle(s); "
            "MT4 offset={} sec.".format(
                asset, len(history), offset
            ),
            flush=True,
        )

        recovered = {}
        mapped_times = []
        in_range_count = 0
        invalid_count = 0

        for candle in history:
            try:
                utc_ts = int(candle.timestamp.timestamp())
                mt4_ts = (
                    (utc_ts + offset)
                    // _TIMEFRAME_SECONDS
                ) * _TIMEFRAME_SECONDS
                mapped_times.append(mt4_ts)

                if not (start_ts <= mt4_ts <= end_ts):
                    continue

                in_range_count += 1

                open_price = float(candle.open)
                high = float(candle.high)
                low = float(candle.low)
                close = float(candle.close)
                volume = float(candle.volume or 0.0)

                values = (
                    open_price,
                    high,
                    low,
                    close,
                )

                if not all(
                    math.isfinite(value) and value > 0
                    for value in values
                ):
                    invalid_count += 1
                    continue

                if not math.isfinite(volume) or volume < 0:
                    invalid_count += 1
                    continue

                if high < max(open_price, close, low):
                    invalid_count += 1
                    continue

                if low > min(open_price, close, high):
                    invalid_count += 1
                    continue

                recovered[mt4_ts] = {
                    "time": mt4_ts,
                    "open": open_price,
                    "high": high,
                    "low": low,
                    "close": close,
                    "volume": volume,
                }

            except Exception:
                invalid_count += 1

        if mapped_times:
            first_mapped = min(mapped_times)
            last_mapped = max(mapped_times)
            mapped_summary = "{} ({}) -> {} ({})".format(
                first_mapped,
                _diag_utc(first_mapped),
                last_mapped,
                _diag_utc(last_mapped),
            )
        else:
            mapped_summary = "no mapped timestamps"

        print(
            "[GAP DIAG] {}: mapped history range {}; "
            "{} candle(s) inside requested range; "
            "{} invalid candle(s) in range; {} valid candle(s) recovered.".format(
                asset,
                mapped_summary,
                in_range_count,
                invalid_count,
                len(recovered),
            ),
            flush=True,
        )

        return recovered

    except Exception as exc:
        print(
            "[SMART FIX] Recovery unavailable for {}: {}".format(
                asset,
                type(exc).__name__,
            ),
            flush=True,
        )
        print(
            "[GAP DIAG] {}: recovery exception detail: {!r}".format(
                asset, exc
            ),
            flush=True,
        )
        return {}

    finally:
        if client is not None:
            try:
                await client.disconnect()
                print(
                    "[GAP DIAG] {}: recovery client disconnected.".format(
                        asset
                    ),
                    flush=True,
                )
            except Exception as exc:
                print(
                    "[GAP DIAG] {}: disconnect exception: {}".format(
                        asset, type(exc).__name__
                    ),
                    flush=True,
                )


def _gap_summary(candles: dict[int, dict]) -> dict:
    """Report missing minutes without repairing anything."""
    times = sorted(candles)
    if len(times) < 3:
        return {"count": 0, "ranges": []}

    # The newest candle may still be forming; it cannot reveal a gap.
    closed = times[:-1]
    ranges = [
        [previous + _TIMEFRAME_SECONDS, current - _TIMEFRAME_SECONDS]
        for previous, current in zip(closed, closed[1:])
        if current - previous > _TIMEFRAME_SECONDS
    ]
    return {"count": len(ranges), "ranges": ranges[:10]}


def _find_gaps(
    sorted_times: list[int],
) -> list[tuple[int, int]]:
    gaps = []

    for previous, current in zip(
        sorted_times,
        sorted_times[1:],
    ):
        if current - previous > _TIMEFRAME_SECONDS:
            first_missing = previous + _TIMEFRAME_SECONDS
            last_missing = current - _TIMEFRAME_SECONDS

            if first_missing <= last_missing:
                gaps.append(
                    (first_missing, last_missing)
                )

    return gaps


def _persist_recovered_candles(asset: str, recovered: dict[int, dict]) -> tuple[int, bool]:
    # HST persistence: merge recovered rows into canonical CSV, then rebuild MT4 HST.
    if not recovered:
        return 0, False
    try:
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from main_runner import _get_offset_seconds, _hst_path, _write_hst
    except Exception as exc:
        print("[GAP SAVE] {}: cannot load HST writer: {!r}".format(asset, exc), flush=True)
        return 0, False
    if not _valid_asset_name(asset):
        print("[GAP SAVE] Invalid asset name; persistence refused.", flush=True)
        return 0, False

    path = os.path.join(FILES_DIR, "{}_M1.csv".format(asset))
    current = _load_csv(path)
    added = 0
    for timestamp, candle in recovered.items():
        try:
            ts = int(timestamp)
            if ts not in current:
                current[ts] = {
                    "time": ts, "open": float(candle["open"]),
                    "high": float(candle["high"]), "low": float(candle["low"]),
                    "close": float(candle["close"]),
                    "volume": float(candle.get("volume", 0) or 0),
                }
                added += 1
        except (KeyError, TypeError, ValueError, OverflowError):
            continue

    temp_path = path + ".gap-repair.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(temp_path, "w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(["Time", "Open", "High", "Low", "Close", "Volume"])
            for timestamp in sorted(current):
                c = current[timestamp]
                writer.writerow([int(timestamp), c["open"], c["high"], c["low"], c["close"], c.get("volume", 0)])
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    except OSError as exc:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass
        print("[GAP SAVE] {}: CSV persistence failed: {}".format(asset, exc), flush=True)
        return 0, False

    try:
        hst_path = _hst_path(asset)
        if not hst_path:
            print("[GAP SAVE] {}: HST path unavailable; configure MT4 history folder.".format(asset), flush=True)
            return added, False
        offset = int(_get_offset_seconds())
        ordered = []
        for timestamp in sorted(current):
            c = current[timestamp]
            utc_dt = datetime.fromtimestamp(int(timestamp) - offset, tz=timezone.utc)
            ordered.append(SimpleNamespace(
                timestamp=utc_dt, open=float(c["open"]), high=float(c["high"]),
                low=float(c["low"]), close=float(c["close"]),
                volume=float(c.get("volume", 0) or 0),
            ))
        if not _write_hst(asset, ordered, _get_asset_digits(asset)) or not os.path.isfile(hst_path):
            print("[GAP SAVE] {}: HST writer failed or output file missing.".format(asset), flush=True)
            return added, False
        # MT4 v400 layout: 148-byte header + 44 bytes per bar.
        expected_size = 148 + len(ordered) * 44
        actual_size = os.path.getsize(hst_path)
        if actual_size != expected_size:
            print("[GAP SAVE] {}: HST size check failed ({} != {}).".format(asset, actual_size, expected_size), flush=True)
            return added, False
        print("[GAP SAVE] {}: CSV rows={} | HST bars={} | bytes={} — verified.".format(asset, len(current), len(ordered), actual_size), flush=True)
        return added, True
    except Exception as exc:
        print("[GAP SAVE] {}: HST persistence/verification failed: {!r}".format(asset, exc), flush=True)
        return added, False


def _recover_gaps(
    asset: str,
    candles: dict[int, dict],
) -> int:
    """
    Recover missing candles in memory only.

    This function NEVER writes to CSV or HST.
    """
    sorted_times = sorted(candles)
    gaps = _find_gaps(sorted_times)

    if not gaps:
        return 0

    start_ts = gaps[0][0]
    end_ts = gaps[-1][1]

    # Do not request a range larger than the bounded history window.
    max_span = (
        _RECOVERY_CANDLE_LIMIT
        * _TIMEFRAME_SECONDS
    )

    if end_ts - start_ts > max_span:
        start_ts = max(
            start_ts,
            end_ts - max_span,
        )

    print(
        "[SMART FIX] {}: {} gap(s), "
        "requesting bounded history.".format(
            asset,
            len(gaps),
        )
    )

    if not _RECOVERY_LOCK.acquire(blocking=False):
        print(
            "[GAP DIAG] {}: recovery lock is BUSY; this request skipped.".format(
                asset
            ),
            flush=True,
        )
        return 0

    print(
        "[GAP DIAG] {}: recovery lock acquired.".format(asset),
        flush=True,
    )

    try:
        loop = asyncio.new_event_loop()

        try:
            real_data = loop.run_until_complete(
                _fetch_real_candles_from_po(
                    asset,
                    start_ts,
                    end_ts,
                )
            )
            print(
                "[GAP DIAG] {}: fetch stage returned {} candle(s).".format(
                    asset, len(real_data)
                ),
                flush=True,
            )

        finally:
            try:
                loop.run_until_complete(
                    loop.shutdown_asyncgens()
                )
            except Exception:
                pass

            loop.close()

    except Exception as exc:
        print(
            "[SMART FIX] Recovery loop failed: {}".format(
                type(exc).__name__,
            )
        )
        return 0

    finally:
        _RECOVERY_LOCK.release()

    added = 0

    for ts, candle in real_data.items():
        if ts not in candles:
            candles[ts] = candle
            added += 1

    print(
        "[GAP DIAG] {}: insertion complete; {} new candle(s) added; "
        "{} candle(s) now in chart dataset.".format(
            asset, added, len(candles)
        ),
        flush=True,
    )

    if added:
        persisted, hst_ok = _persist_recovered_candles(
            asset, {ts: candles[ts] for ts in real_data if ts in candles}
        )
        if persisted == added and hst_ok:
            print("[SMART FIX] {}: {} real candle(s) saved to CSV + HST.".format(asset, added), flush=True)
        else:
            print("[GAP SAVE] {}: recovered {}; CSV-added {}; HST verified={}.".format(asset, added, persisted, hst_ok), flush=True)
    else:
        print(
            "[GAP DIAG] {}: no new candles inserted.".format(asset),
            flush=True,
        )

    return added


@chart_bp.route("/chart.html")
def chart_page():
    return send_from_directory(
        _HERE,
        "chart.html",
    )


@chart_bp.route("/api/chart_assets")
def api_chart_assets():
    return jsonify({
        "assets": _read_active_assets()
    })


@chart_bp.route("/api/chart_data")
def api_chart_data():
    asset = (
        request.args.get("asset") or ""
    ).strip()

    only_last = request.args.get("last") == "1"

    if not asset:
        return jsonify({
            "error": "missing asset param",
            "candles": [],
        }), 400

    if not _valid_asset_name(asset):
        return jsonify({
            "error": "invalid asset name",
            "candles": [],
        }), 400

    digits = _get_asset_digits(asset)

    csv_file = os.path.join(
        FILES_DIR,
        "{}_M1.csv".format(asset),
    )

    if not os.path.isfile(csv_file):
        return jsonify({
            "asset": asset,
            "digits": digits,
            "candles": [],
            "error": "CSV not found for {}".format(asset),
        }), 404

    candles_dict = _load_csv(csv_file)

    # Report gaps; never repair them inside a chart request.
    gaps = _gap_summary(candles_dict)

    recovered = 0

    if RECOVER_ON_REQUEST and not only_last and len(candles_dict) > 1:
        recovered = _recover_gaps(
            asset,
            candles_dict,
        )

    sorted_candles = sorted(
        candles_dict.values(),
        key=lambda candle: candle["time"],
    )

    if only_last and sorted_candles:
        sorted_candles = [sorted_candles[-1]]

    return jsonify({
        "asset": asset,
        "digits": digits,
        "candles": sorted_candles,
        "recovered_candles": recovered,
        "gaps": gaps["count"],
        "gap_ranges": gaps["ranges"],
    })



# ---- KoveerEa zones endpoint (added) ----
import os as _zos
from flask import request as _zreq, jsonify as _zjson
from zones_api import load_zones as _load_zones

_ZONES_DIR = _zos.environ.get(
    "KOVEER_FILES_DIR",
    _zos.path.join(_zos.path.dirname(_zos.path.abspath(__file__)), "Files"),
)


@chart_bp.route("/api/zones")
def api_zones():
    asset = _zreq.args.get("asset", "").strip()
    if not asset:
        return _zjson({"ok": False, "error": "asset required"}), 400
    data = _load_zones(_ZONES_DIR, asset)
    data["ok"] = True
    return _zjson(data)
