#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Event-time OHLC aggregation for Pocket Option ticks.

Every tick is assigned to its own (asset, timeframe, epoch bucket). Arrival
order never decides which candle receives a tick, and a late tick can update
its original candle without replacing the currently forming candle.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Optional, Set, Tuple


@dataclass
class TickBar:
    timestamp: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    open_tick_ts: Optional[int] = None
    close_tick_ts: Optional[int] = None
    has_live_ticks: bool = False
    seen_ticks: Set[Tuple[int, float]] = field(default_factory=set)
    seen_order: object = field(default_factory=deque)

    def as_dict(self, period: int) -> dict:
        return {
            "timestamp": self.timestamp,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
            "period": period,
        }


class TickCandleAggregator:
    """Bounded, out-of-order-safe OHLC aggregator for one asset/timeframe."""

    def __init__(self, period: int = 60, max_buckets: int = 1200) -> None:
        self.period = max(1, int(period))
        self.max_buckets = max(2, int(max_buckets))
        self.bars: Dict[int, TickBar] = {}
        self.accepted_ticks = 0
        self.duplicate_ticks = 0
        self.invalid_ticks = 0
        self.pruned_buckets = 0
        self.max_seen_per_bucket = 2048

    def bucket(self, timestamp: int) -> int:
        return (int(timestamp) // self.period) * self.period

    def seed(self, candles) -> None:
        """Seed platform history while retaining its OHLC as the baseline.

        History does not expose the exact first/last tick timestamps, so live
        ticks are tracked separately. Historical open is preserved; live close
        is selected by maximum event timestamp, not arrival order.
        """
        self.bars.clear()
        ordered = sorted(candles or [], key=lambda c: c.timestamp)
        for candle in ordered:
            try:
                raw_ts = int(candle.timestamp.timestamp())
                key = self.bucket(raw_ts)
                op = float(candle.open)
                hi = float(candle.high)
                lo = float(candle.low)
                cl = float(candle.close)
                vol = float(getattr(candle, "volume", 0.0) or 0.0)
                if not self._valid_ohlc(op, hi, lo, cl, vol):
                    continue
            except (AttributeError, TypeError, ValueError, OverflowError):
                continue
            current = self.bars.get(key)
            if current is None:
                self.bars[key] = TickBar(key, op, hi, lo, cl, vol)
            else:
                current.high = max(current.high, hi)
                current.low = min(current.low, lo)
                current.close = cl
                current.volume = max(current.volume, vol)
        self._prune()

    @staticmethod
    def _valid_ohlc(op: float, hi: float, lo: float, cl: float, vol: float) -> bool:
        return (
            all(math.isfinite(v) and v > 0 for v in (op, hi, lo, cl))
            and math.isfinite(vol) and vol >= 0
            and hi >= max(op, cl, lo)
            and lo <= min(op, cl, hi)
        )

    def add_tick(self, timestamp: int, price: float) -> Optional[TickBar]:
        """Apply a tick by event time. Returns the changed bar or None if rejected."""
        try:
            ts = int(timestamp)
            if ts > 1_000_000_000_000:
                ts //= 1000
            value = float(price)
        except (TypeError, ValueError, OverflowError):
            self.invalid_ticks += 1
            return None
        if ts <= 0 or not math.isfinite(value) or value <= 0:
            self.invalid_ticks += 1
            return None

        key = self.bucket(ts)
        bar = self.bars.get(key)
        if bar is None:
            bar = TickBar(
                timestamp=key,
                open=value,
                high=value,
                low=value,
                close=value,
                open_tick_ts=ts,
                close_tick_ts=ts,
                has_live_ticks=True,
            )
            self._remember_tick(bar, (ts, value))
            self.bars[key] = bar
        else:
            identity = (ts, value)
            if identity in bar.seen_ticks:
                self.duplicate_ticks += 1
                return None
            self._remember_tick(bar, identity)
            bar.high = max(bar.high, value)
            bar.low = min(bar.low, value)
            if not bar.has_live_ticks:
                # Preserve the historical open; the first observed live tick
                # establishes the live close sequence for this bucket.
                bar.close = value
                bar.open_tick_ts = None
                bar.close_tick_ts = ts
                bar.has_live_ticks = True
            else:
                if bar.open_tick_ts is not None and ts < bar.open_tick_ts:
                    bar.open = value
                    bar.open_tick_ts = ts
                if bar.close_tick_ts is None or ts >= bar.close_tick_ts:
                    bar.close = value
                    bar.close_tick_ts = ts

        self.accepted_ticks += 1
        self._prune()
        return bar

    def _remember_tick(self, bar: TickBar, identity: Tuple[int, float]) -> None:
        bar.seen_ticks.add(identity)
        bar.seen_order.append(identity)
        while len(bar.seen_order) > self.max_seen_per_bucket:
            expired = bar.seen_order.popleft()
            bar.seen_ticks.discard(expired)

    def _prune(self) -> None:
        if len(self.bars) <= self.max_buckets:
            return
        for key in sorted(self.bars)[: len(self.bars) - self.max_buckets]:
            del self.bars[key]
            self.pruned_buckets += 1

    def latest(self) -> Optional[TickBar]:
        return self.bars[max(self.bars)] if self.bars else None

    def to_candles(self):
        """Return sorted standard Candle objects without importing the client."""
        return [
            (key, bar.open, bar.high, bar.low, bar.close, bar.volume)
            for key, bar in sorted(self.bars.items())
        ]

    def check(self) -> dict:
        keys = sorted(self.bars)
        missing = 0
        if len(keys) > 1:
            missing = (keys[-1] - keys[0]) // self.period + 1 - len(keys)
        return {
            "bars": len(keys),
            "missing_buckets": int(missing),
            "accepted_ticks": self.accepted_ticks,
            "duplicate_ticks": self.duplicate_ticks,
            "invalid_ticks": self.invalid_ticks,
            "pruned_buckets": self.pruned_buckets,
            "first_bucket": keys[0] if keys else 0,
            "last_bucket": keys[-1] if keys else 0,
        }
