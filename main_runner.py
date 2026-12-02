"""
main_runner.py — Shared helpers for the Pocket Option → MT4 bridge.

This is a MODULE ONLY. It is imported by multi_runner_2.py.
It does NOT run standalone. There is no main() or __main__ block.

Public exports used by multi_runner_2.py:
    TIMEFRAME, INITIAL_CANDLES, WRITE_INTERVAL, MAX_CANDLES, WATCHDOG_INTERVAL
    FILES_DIR, HISTORY_DIR
    _candle_utc_epoch, _period_min
    _write_csv, _write_hst
"""
from __future__ import annotations

import calendar
import csv
import json
import os
import re
import struct
import time

# ═════════════════════════════════════════════════════════════════════════════
# CONFIGURATION (shared with multi_runner_2)
# ═════════════════════════════════════════════════════════════════════════════

TIMEFRAME = 60
INITIAL_CANDLES = 400

MT4_TERMINAL_DIR = os.environ.get("MT4_TERMINAL_DIR", "").strip()
MT4_SERVER_NAME = os.environ.get("MT4_SERVER_NAME", "MetaQuotes-Demo").strip() or "MetaQuotes-Demo"

# Time synchronisation (automatic).
# Raw platform candle timestamps must end up on the same clock as the MT4
# server. Two independent sources decide that:
#   mt4_server_time.txt   written by the EA (UTC + server offset) -> exact
#   platform_frame.json   written by multi_runner_2 (frame of the raw stamps)
# AUTO_OFFSET=False restores the old fixed behaviour using TIME_OFFSET_HOURS.
AUTO_OFFSET = True
TIME_OFFSET_HOURS = None      # None = automatic; a number = hard override

WATCHDOG_INTERVAL = 30
SILENCE_THRESHOLD = 25
WRITE_INTERVAL = 1.0
MAX_CANDLES = 1200

# ═════════════════════════════════════════════════════════════════════════════
# PATH RESOLUTION
# ═════════════════════════════════════════════════════════════════════════════

_here = os.path.dirname(os.path.abspath(__file__))

from project_paths import resolve_project_paths
_PATHS = resolve_project_paths(__file__)
BASE_DIR = _PATHS.base_dir
FILES_DIR = _PATHS.files_dir
HISTORY_ROOT = _PATHS.history_root
_USE_MT4 = _PATHS.use_mt4

SERVER_TIME_FILE = os.path.join(FILES_DIR, "mt4_server_time.txt")
PLATFORM_FRAME_FILE = os.path.join(FILES_DIR, "platform_frame.json")

os.makedirs(FILES_DIR, exist_ok=True)


def _resolve_history_dir() -> str | None:
    if not _USE_MT4:
        return None
    try:
        os.makedirs(HISTORY_ROOT, exist_ok=True)
    except OSError:
        return None

    if MT4_SERVER_NAME:
        p = os.path.join(HISTORY_ROOT, MT4_SERVER_NAME)
        os.makedirs(p, exist_ok=True)
        return p

    try:
        subs = [
            d for d in os.listdir(HISTORY_ROOT)
            if os.path.isdir(os.path.join(HISTORY_ROOT, d))
        ]
    except OSError:
        subs = []

    if subs:
        return os.path.join(HISTORY_ROOT, subs[0])

    p = os.path.join(HISTORY_ROOT, "PocketOption")
    try:
        os.makedirs(p, exist_ok=True)
        return p
    except OSError:
        return None


HISTORY_DIR = _resolve_history_dir()

# ═════════════════════════════════════════════════════════════════════════════
# HELPERS
# ═════════════════════════════════════════════════════════════════════════════

def _period_min() -> int:
    return max(1, TIMEFRAME // 60)


_ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9#_-]{1,64}$")

def _valid_asset_name(asset: str) -> bool:
    """Accept Pocket Option symbol characters, reject path traversal."""
    return bool(_ASSET_NAME_RE.fullmatch(str(asset or "").strip()))


def _csv_path(asset: str) -> str:
    if not _valid_asset_name(asset):
        raise ValueError(f"Invalid asset name: {asset!r}")
    return os.path.join(FILES_DIR, f"{asset}_M{_period_min()}.csv")


def _hst_path(asset: str) -> str | None:
    if not _valid_asset_name(asset):
        raise ValueError(f"Invalid asset name: {asset!r}")
    if not HISTORY_DIR:
        return None
    return os.path.join(HISTORY_DIR, f"{asset}{_period_min()}.hst")


# ═════════════════════════════════════════════════════════════════════════════
# TIMEZONE (with drift protection)
# ═════════════════════════════════════════════════════════════════════════════

_offset_cache = {"value": None, "at": 0.0, "source": "default", "confirmed": None}
OFFSET_CACHE_TTL = 60
OFFSET_DRIFT_TOLERANCE = 30   # seconds of jitter to ignore
PLATFORM_FRAME_TTL = 900      # trust a platform-frame measurement for 15 min
SERVER_TIME_TTL = 180         # trust the EA time file for 3 min
OFFSET_MAX_SECONDS = 6 * 3600
BROKER_BASE_OFFSET_HOURS = 2  # MetaQuotes-Demo clock: EET = UTC+2


def _broker_dst_offset(utc_ts: float) -> int:
    """Broker clock including daylight saving: +2 in winter, +3 in summer."""
    import datetime as _dt

    year = _dt.datetime.utcfromtimestamp(utc_ts).year

    def last_sunday_utc(month: int) -> float:
        last = _dt.date(year, month, calendar.monthrange(year, month)[1])
        last -= _dt.timedelta(days=(last.weekday() + 1) % 7)
        return calendar.timegm(
            _dt.datetime(last.year, last.month, last.day, 1, 0, 0).timetuple()
        )

    summer_start = last_sunday_utc(3)
    summer_end = last_sunday_utc(10)
    base = BROKER_BASE_OFFSET_HOURS * 3600
    return base + (3600 if summer_start <= utc_ts < summer_end else 0)


def _platform_frame_skew():
    """Seconds between the raw platform candle clock and UTC (None if unknown)."""
    try:
        with open(PLATFORM_FRAME_FILE, "r") as f:
            data = json.load(f)
        skew = float(data["skew_sec"])
        measured_at = float(data["measured_at"])
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if abs(time.time() - measured_at) > PLATFORM_FRAME_TTL:
        return None
    if abs(skew) > OFFSET_MAX_SECONDS:
        return None
    return skew


def _mt4_server_offset():
    """UTC offset of the MT4 server from the EA time file (None if stale/missing)."""
    try:
        with open(SERVER_TIME_FILE, "r") as f:
            server_epoch = int(f.read().strip())
        if abs(time.time() - os.path.getmtime(SERVER_TIME_FILE)) > SERVER_TIME_TTL:
            return None
    except (OSError, ValueError):
        return None
    offset = server_epoch - int(time.time())
    if abs(offset) > OFFSET_MAX_SECONDS:
        return None
    return offset


def _resolve_offset_seconds():
    """
    Correction added to raw platform stamps so CSV/HST carry MT4 server time.

    platform stamps already on the broker clock (|skew| >= 30 min) -> 0
    platform stamps on UTC                                        -> broker clock
    EA server time available                                      -> exact match
    nothing measured yet (first start)                            -> 0
    """
    skew = _platform_frame_skew()
    server = _mt4_server_offset()

    if skew is not None:
        if server is not None:
            return server - int(round(skew)), "ea+platform"
        if abs(skew) >= 1800:
            return 0, "platform"
        if abs(skew) <= 90:
            return _broker_dst_offset(time.time()), "dst"
        # Ambiguous (e.g. the market was closed for a while): keep today's
        # behaviour instead of shifting every stored candle by a guess.
        return 0, "ambiguous"
    if server is not None:
        return server, "ea"
    return 0, "default"


def _get_offset_seconds() -> int:
    if not AUTO_OFFSET:
        return int((TIME_OFFSET_HOURS or 0) * 3600)
    if TIME_OFFSET_HOURS is not None:
        return int(TIME_OFFSET_HOURS * 3600)

    now = time.monotonic()
    if (
        now - _offset_cache["at"] < OFFSET_CACHE_TTL
        and _offset_cache["value"] is not None
    ):
        return _offset_cache["value"]

    value, source = _resolve_offset_seconds()
    confirmed = _offset_cache["confirmed"]
    # Ignore sub-minute jitter, but accept a real frame change (e.g. DST).
    if confirmed is not None and 0 < abs(value - confirmed) <= OFFSET_DRIFT_TOLERANCE:
        value = confirmed
    else:
        _offset_cache["confirmed"] = value

    _offset_cache["value"] = value
    _offset_cache["at"] = now
    _offset_cache["source"] = source
    return value


def _offset_source() -> str:
    """Which source decided the current offset (for logs/diagnostics)."""
    return _offset_cache.get("source") or "default"


def _candle_utc_epoch(candle) -> int:
    ts = candle.timestamp
    if ts.tzinfo is None:
        return calendar.timegm(ts.utctimetuple())
    return int(ts.timestamp())


def _epoch(candle) -> int:
    return _candle_utc_epoch(candle) + _get_offset_seconds()


def _replace_with_retry(
    src: str,
    dst: str,
    attempts: int = 8,
    delay: float = 0.02,
) -> bool:
    for _ in range(attempts):
        try:
            os.replace(src, dst)
            return True
        except (PermissionError, OSError):
            time.sleep(delay)
    return False


# ═════════════════════════════════════════════════════════════════════════════
# WRITERS
# ═════════════════════════════════════════════════════════════════════════════

def _merge_existing_history(asset: str, ordered: list) -> list:
    # Merge persisted CSV candles with the live batch; live values win on duplicates.
    if not ordered:
        return ordered
    from datetime import datetime, timezone
    from types import SimpleNamespace
    import math

    merged = {}
    offset = _get_offset_seconds()
    path = _csv_path(asset)
    try:
        with open(path, "r", newline="", encoding="utf-8") as stream:
            for row in csv.reader(stream):
                if len(row) < 5 or row[0].strip().lower() == "time":
                    continue
                try:
                    stamp = (int(float(row[0])) // TIMEFRAME) * TIMEFRAME
                    op, hi, lo, cl = map(float, row[1:5])
                    vol = float(row[5]) if len(row) > 5 and row[5].strip() else 0.0
                    if stamp <= 0 or not all(math.isfinite(v) and v > 0 for v in (op, hi, lo, cl)):
                        continue
                    if not math.isfinite(vol) or vol < 0 or hi < max(op, cl, lo) or lo > min(op, cl, hi):
                        continue
                    merged[stamp] = SimpleNamespace(
                        timestamp=datetime.fromtimestamp(stamp - offset, tz=timezone.utc),
                        open=op, high=hi, low=lo, close=cl, volume=vol,
                    )
                except (ValueError, TypeError, OverflowError, IndexError):
                    continue
    except OSError:
        pass

    for candle in ordered:
        merged[_epoch(candle)] = candle
    return [merged[stamp] for stamp in sorted(merged)]


def _write_csv(asset: str, ordered: list) -> bool:
    ordered = _merge_existing_history(asset, ordered)
    path = _csv_path(asset)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["Time", "Open", "High", "Low", "Close", "Volume"])
            for c in ordered:
                w.writerow([
                    _epoch(c),
                    c.open,
                    c.high,
                    c.low,
                    c.close,
                    c.volume or 0,
                ])
    except OSError as e:
        print(f"\n⚠️  CSV write failed: {e}")
        return False
    return _replace_with_retry(tmp, path)


def _write_hst(asset: str, ordered: list, digits: int) -> bool:
    """
    Write MT4 HST file.

    Layout verified against MT4 spec:
        Header: 148 bytes
            version   (4)
            copyright (64)
            symbol    (12)
            period    (4)
            digits    (4)
            timeSign  (4)
            lastSync  (4)
            unused    (52)
        Record: 44 bytes
            time   (4)  + open (8) + low (8) + high (8)
            + close (8) + volume (8)
    """
    ordered = _merge_existing_history(asset, ordered)
    path = _hst_path(asset)
    if not path:
        return True

    tmp = path + ".tmp"
    last_time = _epoch(ordered[-1]) if ordered else 0

    try:
        with open(tmp, "wb") as f:
            # ── Header (148 bytes) ──────────────────────────────────────
            f.write(struct.pack("<i", 400))
            f.write(b"\x00" * 64)
            f.write(
                asset.encode("ascii", "ignore")[:11].ljust(12, b"\x00")
            )
            f.write(struct.pack("<i", _period_min()))
            f.write(struct.pack("<i", digits))
            f.write(struct.pack("<i", 0))
            f.write(struct.pack("<i", last_time))
            f.write(b"\x00" * 52)

            # ── Records (44 bytes each) ─────────────────────────────────
            for c in ordered:
                f.write(struct.pack(
                    "<i d d d d d",
                    _epoch(c),
                    float(c.open),
                    float(c.low),
                    float(c.high),
                    float(c.close),
                    float(c.volume or 0.0),
                ))
    except OSError as e:
        print(f"\n⚠️  HST write failed: {e}")
        return False

    return _replace_with_retry(tmp, path)
