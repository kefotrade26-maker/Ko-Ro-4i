"""
multi_runner_2.py — Multi-asset Pocket Option → MT4 bridge.
                    Single WebSocket architecture + Live Telemetry.

Architecture
------------
    ONE PocketOptionClient  →  ONE WebSocket  →  N asset states.
    Envelopes are dispatched by envelope["asset"] to the right AssetState.

Control plane
-------------
    active_assets.txt        JSON list of asset names (hot-reloaded every 3 s)
    bridge_telemetry.json    live stats consumed by the dashboard

Design invariants
-----------------
    1. The WS connection is owned exclusively by PocketOptionClient.
       This module never pokes the socket directly.
    2. Every coroutine that mutates `self.states` holds the per-asset lock.
    3. `_rebuild()` is the ONLY place that may replace `self.client`.
       It is protected by `_rebuild_lock` and by `_reseed_sem` so the
       server is never hit with more than RESEED_CONCURRENCY simultaneous
       changeSymbol frames (Pocket Option silently drops the socket
       when subscriptions arrive in a burst).
    4. Recovery is proportional to the fault:
         • WS down              → full rebuild
         • ALL assets silent    → full rebuild
         • SOME assets silent   → targeted re-subscribe, no rebuild
         • just-added asset     → grace window, do not flag
    5. Telemetry writes are debounced by a content hash.
    6. Telemetry is also rewritten every TELEMETRY_HEARTBEAT seconds even
       when nothing changed, so `updated_at` never goes stale in quiet
       markets and the dashboard does not show the engine as offline.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
import time
from typing import Optional

from po_auth import extract_auth
from po_client import PocketOptionClient

from main_runner import (
    TIMEFRAME,
    INITIAL_CANDLES,
    WRITE_INTERVAL,
    MAX_CANDLES,
    WATCHDOG_INTERVAL,
    FILES_DIR,
    HISTORY_DIR,
    PLATFORM_FRAME_FILE,
    _candle_utc_epoch,
    _csv_path,
    _hst_path,
    _get_offset_seconds,
    _period_min,
)
from candle_writer import CandleWriter, HISTORY_CANDLES

# ═════════════════════════════════════════════════════════════════════════════
# Tunables (all in one place — no magic numbers elsewhere)
# ═════════════════════════════════════════════════════════════════════════════

CONTROL_FILE          = os.path.join(FILES_DIR, "active_assets.txt")
TELEMETRY_FILE        = os.path.join(FILES_DIR, "bridge_telemetry.json")

MAX_PARALLEL_ASSETS   = 8        # hard cap enforced by _sync_loop
RESEED_CONCURRENCY    = 2        # max simultaneous get_candles() on rebuild
RESEED_GAP            = 0.30     # seconds of breathing room between reseeds
SYNC_INTERVAL         = 3.0      # seconds between control-file polls
TELEMETRY_INTERVAL    = 2.0      # seconds between telemetry snapshots
SILENCE_THRESHOLD = 60.0    # seconds before an asset is "silent"
NEW_ASSET_GRACE = 90.0    # seconds a new asset may stay tick-less
EVENTS_KEEP           = 30       # ring-buffer size for event log
TELEMETRY_EVENTS_SHOW = 15       # events exposed in telemetry payload
TELEMETRY_HEARTBEAT   = 3.0      # max seconds between telemetry writes
STALL_REBUILD_MIN_GAP = 120.0    # min seconds between forced stall rebuilds
PLATFORM_FRAME_MAX_AGE = 120.0   # measure the platform clock only while live
PLATFORM_CLOCK_TTL = 180.0      # accept a recent live platform-clock sample


def _platform_now_epoch() -> int:
    """Estimate current raw platform epoch from its latest live candle sample."""
    now = time.time()
    try:
        with open(PLATFORM_FRAME_FILE, "r", encoding="utf-8") as stream:
            frame = json.load(stream)
        latest = float(frame["latest_candle_ts"])
        measured = float(frame["measured_at"])
        age = now - measured
        if 0 <= age <= PLATFORM_CLOCK_TTL and latest > 0:
            return int(latest + age)
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        pass
    return int(now)

# Gap repair (background job on the engine's own socket — never on the chart request)
GAP_REPAIR_ENABLED = True
GAP_CHECK_INTERVAL = 60.0    # seconds between gap scans
GAP_SCAN_CANDLES   = 600     # how many recent candles are inspected
GAP_FETCH_COUNT    = 600     # candles requested from the platform when repairing
GAP_MIN_AGE        = 180.0   # ignore gaps the live stream may still fill

# Same asset-name rule as dashboard_server_2.py
_ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9#_-]{1,64}$")

# ═════════════════════════════════════════════════════════════════════════════
# Per-asset state — pure data, zero I/O beyond the CSV/HST writers
# ═════════════════════════════════════════════════════════════════════════════

class AssetState:
    __slots__ = (
        "asset", "_get_digits", "candles", "writer",
        "_last_write", "_last_closed_sig",
        "tick_count", "last_tick_mono", "last_price",
        "added_at",
    )

    def __init__(self, asset: str, get_digits_fn):
        self.asset = asset
        self._get_digits = get_digits_fn

        self.candles: dict = {}
        self.writer = CandleWriter(
            asset,
            _csv_path(asset),
            _hst_path(asset),
            timeframe=TIMEFRAME,
            window=HISTORY_CANDLES,
            offset_fn=_get_offset_seconds,
            digits_fn=lambda: self._get_digits(self.asset),
            min_write_interval=WRITE_INTERVAL,
            include_forming=True,
            now_fn=_platform_now_epoch,
            log=lambda message: print(message, flush=True),
        )
        self._last_write = 0.0
        self._last_closed_sig: Optional[tuple] = None

        self.tick_count = 0
        self.last_tick_mono = 0.0
        self.last_price: Optional[float] = None
        self.added_at = time.time()

    def seed(self, history: list) -> None:
        self.candles.clear()
        self.candles.update({c.timestamp: c for c in history})
        seed_info = self.writer.seed(history)
        for restored_bar in self.writer.bars.values():
            if not restored_bar.synthetic:
                self.candles.setdefault(restored_bar.timestamp, restored_bar)
        if history:
            latest = max(history, key=lambda c: c.timestamp)
            self.last_price = latest.close
        print(
            f"[{self.asset}] candle writer seeded: "
            f"{seed_info['candles']}/{HISTORY_CANDLES} bars, "
            f"{seed_info['filled']} synthetic, "
            f"{seed_info['restored']} restored from CSV",
            flush=True,
        )

    def merge(self, batch: list) -> None:
        """Merge a batch of candles (used on rebuild — no disk write)."""
        if not batch:
            return
        self.writer.replace(batch)
        for c in batch:
            # Historical reloads are authoritative snapshots, not incremental
            # tick updates: replace every OHLC field for the same bucket.
            self.candles[c.timestamp] = c

    def on_stream(self, envelope: dict) -> None:
        self.tick_count += 1
        self.last_tick_mono = time.monotonic()

        received = envelope.get("candles") or []
        if not received:
            return

        self.writer.merge(received)
        for c in received:
            self.last_price = c.close
            if c.timestamp in self.candles:
                ex = self.candles[c.timestamp]
                ex.open = c.open
                ex.high = max(ex.high, c.high)
                ex.low = min(ex.low, c.low)
                ex.close = c.close
                ex.volume = max(ex.volume or 0, c.volume or 0)
            else:
                self.candles[c.timestamp] = c

        if len(self.candles) > MAX_CANDLES:
            for k in sorted(self.candles)[:-MAX_CANDLES]:
                del self.candles[k]

        self.save()

    def is_silent(self, now_mono: float, now_wall: float,
                  threshold: float, grace: float) -> bool:
        # Never seen a tick yet → flag only after the grace window expires.
        if self.last_tick_mono == 0.0:
            return (now_wall - self.added_at) > grace
        return (now_mono - self.last_tick_mono) > threshold

    def save(self, force: bool = False) -> None:
        if not self.candles:
            return

        # Keep the in-memory dispatch cache bounded independently of the
        # canonical 400-bar persistence window.
        if len(self.candles) > MAX_CANDLES:
            for key in sorted(self.candles)[:-MAX_CANDLES]:
                del self.candles[key]

        ok = self.writer.write(force=force)
        if ok:
            self._last_write = time.monotonic()
            self._last_closed_sig = (
                self.asset,
                len(self.writer.bars),
                self.writer.revision,
            )
        elif self.writer.failed_writes:
            # A throttled/no-change write is not an error; expose only real failures.
            pass


# ═════════════════════════════════════════════════════════════════════════════
# Multi-runner
# ═════════════════════════════════════════════════════════════════════════════

class MultiRunner:
    def __init__(self, auth: dict):
        self.auth = auth
        self.client: Optional[PocketOptionClient] = None
        self.states: dict[str, AssetState] = {}

        self._stop = asyncio.Event()
        self._asset_locks: dict[str, asyncio.Lock] = {}
        self._rebuild_lock = asyncio.Lock()
        self._reseed_sem = asyncio.Semaphore(RESEED_CONCURRENCY)
        self._resub_inflight: set[str] = set()
        self._bg_tasks: set[asyncio.Task] = set()
        self._last_stall_rebuild = 0.0

        self.started_at = time.time()
        self.reconnect_count = 0
        self.events_log: list[dict] = []

    # ── helpers ────────────────────────────────────────────────────────────

    def _get_asset_lock(self, asset: str) -> asyncio.Lock:
        lock = self._asset_locks.get(asset)
        if lock is None:
            lock = asyncio.Lock()
            self._asset_locks[asset] = lock
        return lock

    def _push_event(self, level: str, message: str) -> None:
        self.events_log.append({
            "ts": time.strftime("%H:%M:%S"),
            "level": level,
            "msg": message,
        })
        if len(self.events_log) > EVENTS_KEEP:
            self.events_log = self.events_log[-EVENTS_KEEP:]

    def _write_targets_from_disk(self, targets: list[str]) -> None:
        try:
            with open(CONTROL_FILE, "w", encoding="utf-8") as f:
                json.dump(targets, f)
        except OSError as e:
            print(f"⚠️  cannot write control file: {e!r}")

    # ── telemetry ──────────────────────────────────────────────────────────

    def _telemetry_hash(self) -> str:
        parts = [f"ws:{bool(self.client and self.client.is_connected())}"]
        for asset, st in sorted(self.states.items()):
            parts.append(
                f"{asset}:{st.tick_count}:{len(st.candles)}:"
                f"{st.last_price}:{round(st.last_tick_mono, 1)}"
            )
        return hashlib.md5("|".join(parts).encode("utf-8")).hexdigest()

    def _write_telemetry(self) -> None:
        now_mono = time.monotonic()
        connected = bool(self.client and self.client.is_connected())
        client_stats = dict(self.client.stats) if self.client else {}

        assets_info: dict[str, dict] = {}
        for asset, st in self.states.items():
            tick_age = (
                round(now_mono - st.last_tick_mono, 1)
                if st.last_tick_mono > 0 else None
            )
            assets_info[asset] = {
                "candles_count": len(st.candles),
                "writer": st.writer.check(),
                "tick_count": st.tick_count,
                "tick_age_sec": tick_age,
                "last_price": st.last_price,
                "gaps_open": len(self._mature_gaps(st)[0]),
                "digits": (
                    self.client.get_digits(asset) if self.client else 5
                ),
                "uptime_sec": int(time.time() - st.added_at),
            }

        payload = {
            "updated_at": time.time(),
            "started_at": self.started_at,
            "uptime_sec": int(time.time() - self.started_at),
            "ws_connected": connected,
            "ws_endpoint": getattr(self.client, "ws_url", None) or "—",
            "uid": self.auth.get("uid", "—"),
            "reconnect_count": self.reconnect_count,
            "max_parallel": MAX_PARALLEL_ASSETS,
            "timeframe_sec": TIMEFRAME,
            "client_stats": client_stats,
            "assets": assets_info,
            "events": list(reversed(self.events_log[-TELEMETRY_EVENTS_SHOW:])),
        }

        tmp = TELEMETRY_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.replace(tmp, TELEMETRY_FILE)
        except OSError:
            pass

        self._write_platform_frame()

    def _write_platform_frame(self) -> None:
        """Record which clock the raw platform candles use.

        main_runner turns this measurement into the CSV/HST time offset, so the
        bridge no longer relies on a hand-written TIME_OFFSET_HOURS constant.
        """
        latest = None
        for state in self.states.values():
            if not state.candles:
                continue
            stamp = max(_candle_utc_epoch(c) for c in state.candles.values())
            latest = stamp if latest is None else max(latest, stamp)
        if latest is None:
            return

        now = time.time()
        now_mono = time.monotonic()
        # Determine liveness from the stream, not from comparing a broker-clock
        # timestamp with the device's UTC clock (they may differ by hours).
        stream_live = any(
            state.last_tick_mono > 0
            and (now_mono - state.last_tick_mono) <= PLATFORM_FRAME_MAX_AGE
            for state in self.states.values()
        )
        if not stream_live or abs(now - latest) > (6 * 3600):
            return
        # Candle edges are minute-aligned, so round the measured skew.
        skew = int(round((latest - now) / 60.0)) * 60
        tmp = PLATFORM_FRAME_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({
                    "skew_sec": skew,
                    "latest_candle_ts": latest,
                    "measured_at": now,
                    "assets": len(self.states),
                }, f)
            os.replace(tmp, PLATFORM_FRAME_FILE)
        except OSError:
            pass

    # ── gap detection / repair ────────────────────────────────────────────

    @staticmethod
    def _gap_ranges(times: list) -> list:
        """(last_present, next_present) for every missing minute in `times`."""
        return [
            (previous, current)
            for previous, current in zip(times, times[1:])
            if current - previous > TIMEFRAME
        ]

    def _mature_gaps(self, state) -> tuple:
        """Open gaps in the recent closed range, plus the newest stamp.

        The newest candle may still be forming, so it is excluded. Gaps whose
        end sits closer than GAP_MIN_AGE to the newest stamp are skipped: the
        live stream can still fill those.
        """
        times = sorted(_candle_utc_epoch(c) for c in state.candles.values())
        if len(times) < 4:
            return [], (times[-1] if times else 0)
        newest = times[-1]
        closed = times[:-1][-GAP_SCAN_CANDLES:]
        gaps = [
            gap for gap in self._gap_ranges(closed)
            if (newest - gap[1]) >= GAP_MIN_AGE
        ]
        return gaps, newest

    async def _repair_gaps_once(self) -> None:
        client = self.client
        if client is None or not client.is_connected():
            return
        for asset in list(self.states.keys()):
            try:
                await self._repair_asset_gaps(asset, client)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[{asset}] ⚠️  gap repair: {e!r}")
                self._push_event("warn", f"{asset} gap repair failed: {e!r}")

    async def _repair_asset_gaps(self, asset: str, client) -> None:
        state = self.states.get(asset)
        if state is None:
            return

        gaps, newest = self._mature_gaps(state)
        if not gaps or not newest:
            return

        # Include the two boundary bars as well: they can exist on disk yet
        # still contain wrong OHLC values, so backfill must be able to correct them.
        repair_start = min(previous for previous, _ in gaps)
        repair_end = max(following for _, following in gaps)
        span = max(0, repair_end - repair_start)
        count = min(GAP_FETCH_COUNT, max(INITIAL_CANDLES, span // TIMEFRAME + 120))
        print(
            f"[{asset}] 🩹 {len(gaps)} gap(s) — requesting {count} candles "
            f"for {repair_start}..{repair_end}"
        )

        async with self._reseed_sem:
            history = []
            try:
                history = await client.get_candles(asset, TIMEFRAME, count)
                if not history:
                    print(f"[{asset}] ⚠️  gap repair: platform returned no history")
                    self._push_event("warn", f"{asset} gap repair: no history returned")
                    return

                added = 0
                corrected = 0
                async with self._get_asset_lock(asset):
                    current = self.states.get(asset)
                    if current is None:
                        return

                    # AssetState is keyed by datetime; normalize to epoch so the
                    # comparison is exact and never mistakes an existing bar for
                    # a missing one merely because int != datetime.
                    by_epoch = {
                        _candle_utc_epoch(existing): existing
                        for existing in current.candles.values()
                    }
                    authoritative = []
                    for candle in history:
                        stamp = _candle_utc_epoch(candle)
                        # Repair only the closed interval containing detected gaps.
                        if stamp < repair_start or stamp > repair_end or stamp >= newest:
                            continue
                        old = by_epoch.get(stamp)
                        if old is None:
                            added += 1
                        else:
                            old_values = (
                                float(old.open), float(old.high), float(old.low),
                                float(old.close), float(getattr(old, "volume", 0.0) or 0.0),
                            )
                            new_values = (
                                float(candle.open), float(candle.high), float(candle.low),
                                float(candle.close), float(getattr(candle, "volume", 0.0) or 0.0),
                            )
                            if old_values != new_values:
                                corrected += 1
                        if old is None or old_values != new_values:
                            by_epoch[stamp] = candle
                            authoritative.append(candle)

                    if authoritative:
                        current.writer.replace(authoritative)
                        current.candles = {
                            candle.timestamp: candle
                            for _, candle in sorted(by_epoch.items())
                        }
                        current.save(force=True)

                changed = added + corrected
                if changed:
                    print(
                        f"[{asset}] ✅ gap repair: restored={added}, "
                        f"corrected={corrected} authoritative candle(s)"
                    )
                    self._push_event(
                        "ok",
                        f"{asset} gap repair: restored {added}, corrected {corrected} candles",
                    )
                else:
                    print(f"[{asset}] ℹ️  platform returned no changed bars for {len(gaps)} gap(s)")
                    self._push_event("warn", f"{asset}: {len(gaps)} gap(s) remain after backfill")
            finally:
                # get_candles() keeps buffering live ticks until this point.
                try:
                    client.activate_live(asset)
                except Exception as activate_error:
                    print(f"[{asset}] ⚠️  activate_live after repair: {activate_error!r}")
                await asyncio.sleep(RESEED_GAP)

    async def _gap_loop(self) -> None:
        if not GAP_REPAIR_ENABLED:
            return
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=GAP_CHECK_INTERVAL)
            except asyncio.TimeoutError:
                pass
            if self._stop.is_set():
                return
            try:
                await self._repair_gaps_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"⚠️  gap loop: {e!r}")

    # ── stream dispatcher ──────────────────────────────────────────────────

    def _on_stream(self, envelope) -> None:
        if not isinstance(envelope, dict):
            return
        if int(envelope.get("period", 0)) != TIMEFRAME:
            return
        state = self.states.get(envelope.get("asset"))
        if state is None:
            return
        state.on_stream(envelope)

    # ── control-file reader ────────────────────────────────────────────────

    @staticmethod
    def _clean_targets(values) -> list[str]:
        """Keep only valid asset names; drop non-strings and duplicates."""
        clean: list[str] = []
        seen: set[str] = set()
        for value in values:
            if not isinstance(value, str):
                continue
            name = value.strip()
            if not _ASSET_NAME_RE.fullmatch(name):
                continue
            key = name.casefold()
            if key in seen:
                continue
            seen.add(key)
            clean.append(name)
        return clean

    def _read_targets(self) -> list[str]:
        try:
            with open(CONTROL_FILE, "r", encoding="utf-8") as f:
                text = f.read().strip()
        except OSError:
            return []
        if not text:
            return []
        try:
            data = json.loads(text)
            if isinstance(data, list):
                return self._clean_targets(data)
        except json.JSONDecodeError:
            pass
        return self._clean_targets(text.splitlines())

    # ── add / remove ───────────────────────────────────────────────────────

    async def _add(self, asset: str) -> None:
        async with self._get_asset_lock(asset):
            if asset in self.states:
                return

            client = self.client
            if client is None or not client.is_connected():
                self._push_event("error", f"{asset} cannot be added: WebSocket is not connected")
                print(f"[{asset}] ❌ cannot add: WebSocket is not connected")
                return

            print(f"[{asset}] 🚀 adding")
            self._push_event("info", f"Adding asset: {asset}")

            state = AssetState(asset, client.get_digits)
            self.states[asset] = state
            handoff_activated = False

            try:
                history = await client.get_candles(
                    asset, TIMEFRAME, INITIAL_CANDLES
                )

                if not history:
                    raise RuntimeError("empty history returned by Pocket Option")

                # Seed and persist the history before replaying buffered live ticks.
                state.seed(history)
                state.save(force=True)

                client.activate_live(asset)
                handoff_activated = True

                self._push_event("ok", f"{asset} live ({len(state.candles)} candles)")
                print(
                    f"[{asset}] ✅ {len(state.candles)} candles → "
                    f"{asset}{_period_min()}.hst"
                )

            except asyncio.CancelledError:
                self.states.pop(asset, None)
                try:
                    client.activate_live(asset)
                except Exception:
                    pass
                try:
                    client.unsubscribe_asset(asset)
                except Exception:
                    pass
                raise

            except Exception as e:
                print(f"[{asset}] ❌ add/history handoff failed: {e!r}")
                self._push_event("error", f"{asset} add failed: {e!r}")
                self.states.pop(asset, None)

                if not handoff_activated:
                    try:
                        client.activate_live(asset)
                    except Exception as activate_error:
                        print(
                            f"[{asset}] ⚠️  activate_live cleanup failed: "
                            f"{activate_error!r}"
                        )

                try:
                    client.unsubscribe_asset(asset)
                except Exception as unsubscribe_error:
                    print(
                        f"[{asset}] ⚠️  unsubscribe cleanup failed: "
                        f"{unsubscribe_error!r}"
                    )

    async def _remove(self, asset: str) -> None:
        async with self._get_asset_lock(asset):
            if asset not in self.states:
                return
            print(f"[{asset}] 🛑 removing")
            self._push_event("info", f"Stopped asset: {asset}")
            state = self.states.get(asset)
            if state is not None:
                state.save(force=True)
            self.states.pop(asset, None)
            try:
                self.client.unsubscribe_asset(asset)
            except Exception:
                pass
            # NOTE: asset locks are intentionally NOT removed here.
            # An in-flight _add/_remove may still hold the lock object.

    # ── loops ──────────────────────────────────────────────────────────────

    async def _sync_loop(self) -> None:
        while not self._stop.is_set():
            try:
                target = self._read_targets()
                if len(target) > MAX_PARALLEL_ASSETS:
                    print(
                        f"⚠️  limit {MAX_PARALLEL_ASSETS}; "
                        f"truncating {len(target)}"
                    )
                    target = target[:MAX_PARALLEL_ASSETS]

                target_set = set(target)
                current_set = set(self.states.keys())

                to_add = target_set - current_set
                to_remove = current_set - target_set

                if to_add:
                    await asyncio.gather(
                        *(self._add(a) for a in to_add),
                        return_exceptions=True,
                    )
                if to_remove:
                    await asyncio.gather(
                        *(self._remove(a) for a in to_remove),
                        return_exceptions=True,
                    )
            except Exception as e:
                print(f"⚠️  sync: {e!r}")

            try:
                await asyncio.wait_for(self._stop.wait(), timeout=SYNC_INTERVAL)
            except asyncio.TimeoutError:
                pass

    async def _telemetry_loop(self) -> None:
        last_hash: Optional[str] = None
        last_write = 0.0
        while not self._stop.is_set():
            try:
                # Retry dirty candle writes after the one-second throttle;
                # this prevents a lone late update from remaining memory-only.
                for state in list(self.states.values()):
                    state.save()
                current = self._telemetry_hash()
                now = time.monotonic()
                if (
                    current != last_hash
                    or (now - last_write) >= TELEMETRY_HEARTBEAT
                ):
                    self._write_telemetry()
                    last_hash = current
                    last_write = now
            except Exception:
                pass
            try:
                await asyncio.wait_for(
                    self._stop.wait(), timeout=TELEMETRY_INTERVAL
                )
            except asyncio.TimeoutError:
                pass

    async def _watchdog(self) -> None:
        backoff = 5
        while not self._stop.is_set():
            await asyncio.sleep(WATCHDOG_INTERVAL)
            if self.client is None:
                continue

            # ── Case A: socket is gone ─────────────────────────────────────
            if not self.client.is_connected():
                print("⚠️  WS disconnected — rebuilding…")
                self._push_event("warn", "WebSocket disconnected — reconnecting...")
                if await self._rebuild():
                    self.reconnect_count += 1
                    self._push_event("ok", f"Reconnected (#{self.reconnect_count})")
                    print("✅ reconnected; all workers reseeded")
                    backoff = 5
                else:
                    self._push_event("error", f"Reconnect failed, retry in {backoff}s")
                    print(f"❌ rebuild failed; retry in {backoff}s")
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 120)
                    continue
            else:
                # ── Case B: socket alive — check for silent assets ─────────
                now_mono = time.monotonic()
                now_wall = time.time()
                silent = [
                    a for a, s in self.states.items()
                    if s.is_silent(now_mono, now_wall,
                                   SILENCE_THRESHOLD, NEW_ASSET_GRACE)
                ]

                if silent and len(silent) == len(self.states):
                    print(f"⚠️  stream freeze (all silent): {', '.join(silent)}")
                    if (now_mono - self._last_stall_rebuild) >= STALL_REBUILD_MIN_GAP:
                        self._last_stall_rebuild = now_mono
                        self._push_event("warn", "Tick stream stalled; rebuilding connection")
                        if await self._rebuild(force=True):
                            self.reconnect_count += 1
                            self._push_event("ok", f"Recovered stream (#{self.reconnect_count})")
                            continue
                elif silent:
                    print(f"⚠️  partial silence: {', '.join(silent)}")
                    for i, a in enumerate(silent):
                        self._start_resubscribe(a, delay=i * RESEED_GAP)

            if self.states:
                parts = []
                for a, s in self.states.items():
                    if s.last_tick_mono == 0:
                        parts.append(f"{a}=waiting")
                    else:
                        parts.append(f"{a}={time.monotonic() - s.last_tick_mono:.0f}s")
                print(f"📊 tick age: {' | '.join(parts)}")

    # ── rebuild ────────────────────────────────────────────────────────────

    async def _rebuild(self, force: bool = False) -> bool:
        async with self._rebuild_lock:
            if not force and self.client and self.client.is_connected():
                return True

            old_digits: dict = {}
            if self.client is not None:
                try:
                    old_digits = dict(self.client._asset_digits)
                except Exception:
                    old_digits = {}

            try:
                if self.client is not None:
                    await self.client.disconnect()
            except Exception:
                pass

            try:
                self.client = PocketOptionClient(self.auth, debug=False)
                try:
                    self.client.seed_digits(old_digits)
                except Exception as e:
                    print(f"seed_digits warning: {e!r}")
                self.client.on_stream(self._on_stream)
                if not await self.client.connect():
                    reason = getattr(
                        self.client, "last_connect_error", None
                    ) or "no connection detail provided"
                    print(f"❌ rebuild connect failed: {reason}")
                    self._push_event("error", f"Rebuild connect failed: {reason}")
                    return False

                assets = list(self.states.keys())
                results = await asyncio.gather(
                    *(self._reseed_one(a) for a in assets),
                    return_exceptions=True,
                )
                failed = [a for a, r in zip(assets, results) if r is not True]
                if failed:
                    print(f"⚠️  rebuild incomplete; reseed failed: {', '.join(failed)}")
                    self._push_event("warn", f"Reseed failed: {', '.join(failed)}")
                    return False
                return True
            except Exception as e:
                print(f"rebuild error: {e!r}")
                return False

    async def _reseed_one(self, asset: str) -> bool:
        """True when the asset was reseeded (or was removed meanwhile)."""
        client = self.client
        if client is None or not client.is_connected():
            return False

        try:
            async with self._reseed_sem:
                history = await client.get_candles(
                    asset, TIMEFRAME, INITIAL_CANDLES
                )
                if not history:
                    return False

                # Keep state mutations serialized with add/remove operations.
                async with self._get_asset_lock(asset):
                    state = self.states.get(asset)
                    if state is None:
                        return True
                    state.merge(history)
                    state.save(force=True)

                return True

        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[{asset}] ⚠️  reseed failed: {e!r}")
            self._push_event("error", f"{asset} reseed failed: {e!r}")
            return False
        finally:
            # get_candles() deliberately leaves a successful handoff buffered.
            # Always release it after reseeding, including empty/error paths.
            try:
                client.activate_live(asset)
            except Exception as activate_error:
                print(
                    f"[{asset}] ⚠️  activate_live after reseed failed: "
                    f"{activate_error!r}"
                )

            # Keep the configured spacing between history requests.
            await asyncio.sleep(RESEED_GAP)

    # ── targeted re-subscribe (runs in background, never blocks watchdog) ──

    def _start_resubscribe(self, asset: str, delay: float = 0.0) -> None:
        if asset in self._resub_inflight:
            return
        self._resub_inflight.add(asset)
        task = asyncio.create_task(
            self._resubscribe_one(asset, delay), name=f"resub-{asset}"
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _resubscribe_one(self, asset: str, delay: float) -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            client = self.client
            if client is None or asset not in self.states:
                return
            if await client.resubscribe_asset(asset):
                self._push_event("ok", f"Re-subscribed: {asset}")
            else:
                self._push_event(
                    "warn",
                    f"Re-subscribe got no tick: {asset} (market may be closed)",
                )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[{asset}] ⚠️  resubscribe: {e!r}")
        finally:
            self._resub_inflight.discard(asset)

    # ── entry point ────────────────────────────────────────────────────────

    async def run(self) -> None:
        print("═" * 60)
        print("  Elkafrawy & Dola — Multi-Asset (single WebSocket)")
        print("═" * 60)
        print(f"  Control      : {CONTROL_FILE}")
        print(f"  Telemetry    : {TELEMETRY_FILE}")
        print(f"  Files dir    : {FILES_DIR}")
        print(f"  History dir  : {HISTORY_DIR or '(disabled)'}")
        print(f"  Max parallel : {MAX_PARALLEL_ASSETS}")
        print(f"  Reseed conc. : {RESEED_CONCURRENCY}  (gap {RESEED_GAP}s)")
        print(f"  Silence thr. : {SILENCE_THRESHOLD:.0f}s  (grace {NEW_ASSET_GRACE:.0f}s)")
        print("═" * 60)

        if not os.path.isfile(CONTROL_FILE):
            try:
                with open(CONTROL_FILE, "w", encoding="utf-8") as f:
                    f.write("[]")
            except OSError as e:
                print(f"⚠️  cannot create control file: {e}")

        print("🔌 connecting (one WS for all assets)…")
        self.client = PocketOptionClient(self.auth, debug=False)
        self.client.on_stream(self._on_stream)

        try:
            connected = await self.client.connect()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            reason = f"{type(e).__name__}: {e}"
            print(f"❌ connect raised an exception: {reason}")
            self._push_event("error", f"Initial connect exception: {reason}")
            return

        if not connected:
            reason = getattr(
                self.client, "last_connect_error", None
            ) or "no connection detail provided"
            print(f"❌ connect failed: {reason}")
            self._push_event("error", f"Initial connect failed: {reason}")
            return

        print("✅ connected")
        self._push_event("ok", "Connected to Pocket Option WebSocket")
        self._write_telemetry()

        # Prime the WS with the first real asset BEFORE the watchdog can
        # detect "silence". PO closes idle sockets after ~20s (code 1005);
        # a real changeSymbol+subfor is the only reliable keep-alive.
        targets_now = self._read_targets()
        if targets_now:
            first = targets_now[0]
            try:
                await self._add(first)
                print(f"✅ primed with {first}")
            except Exception as e:
                print(f"⚠️  priming failed: {e!r}")
        else:
            print("⚠️  no active_assets — WS may close after ~20s")

        tasks = [
            asyncio.create_task(self._watchdog(),     name="watchdog"),
            asyncio.create_task(self._sync_loop(),    name="sync"),
            asyncio.create_task(self._telemetry_loop(), name="telemetry"),
            asyncio.create_task(self._gap_loop(),       name="gaps"),
        ]

        try:
            await self._stop.wait()
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            print("\n👋 Shutting down…")
            self._stop.set()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

            bg = list(self._bg_tasks)
            for t in bg:
                t.cancel()
            if bg:
                await asyncio.gather(*bg, return_exceptions=True)

            for asset in list(self.states.keys()):
                await self._remove(asset)

            try:
                if os.path.isfile(TELEMETRY_FILE):
                    os.remove(TELEMETRY_FILE)
            except OSError:
                pass

            try:
                await self.client.disconnect()
            except Exception:
                pass


# ═════════════════════════════════════════════════════════════════════════════

async def _amain() -> int:
    try:
        auth = extract_auth()
        print(f"✅ Auth OK — Demo UID {auth['uid']}")
    except Exception as e:
        print(f"❌ Auth error: {e}")
        return 1

    runner = MultiRunner(auth)
    await runner.run()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(_amain()))
    except KeyboardInterrupt:
        print("\n👋 Stopped.")
        sys.exit(0)

# CURVA3_CANDLE_WRITER_INTEGRATION_V1
