#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
candle_writer.py — المالك الوحيد لجدول الشموع وكتابته (CSV للمتصفح + HST لـ MT4).

المبدأ:
    كل شمعة تُخزَّن بمفتاح = بداية دقيقتها بتوقيت المنصة الخام (UTC bucket)،
    مش بترتيب وصولها. فالجدول الزمني هو المصدر الوحيد للحقيقة، والكتابة نسخة
    منه فقط.

ثلاث ضمانات:
    1. لا توجد شموع اصطناعية في ملفات CSV/HST؛ الدقيقة التي لا يوجد لها
       سعر حقيقي تظل فجوة معلنة حتى تُسترجع من المنصة.
    2. بلا فقدان تِكات: كل دفعة تصل تُدمج فورًا قبل أي كتابة، والكتابة تقرأ
       نسخة من الجدول — لا شيء يُهمَل إلا ما خرج عن نافذة الـ 400 شمعة.
    3. حماية التِك المتأخر: تِك يخص دقيقة اتقفلت يُدمج في شمعتها الأصلية
       (high/low/close) ويُعاد كتابة الملف، ولا يُنشئ شمعة جديدة ولا يُهمَل.

لا يعتمد على أي مكتبة خارجية ولا يستورد main_runner (يُمرَّر له كل شيء).
"""

from __future__ import annotations

import calendar
import csv
import math
import os
import struct
import time
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

HISTORY_CANDLES = 400          # الدقيقة الحالية + 399 شمعة قبلها
DEFAULT_TIMEFRAME = 60


# ─────────────────────────────────────────────────────────────────────────────
# أدوات
# ─────────────────────────────────────────────────────────────────────────────

def bucket_of(candle, timeframe: int = DEFAULT_TIMEFRAME) -> int:
    """بداية الدقيقة (أو الإطار) التي تنتمي إليها الشمعة، بتوقيت المنصة الخام."""
    ts = getattr(candle, "timestamp", None)
    if ts is None:
        raise ValueError("candle has no timestamp")
    if ts.tzinfo is None:
        epoch = calendar.timegm(ts.utctimetuple())
    else:
        epoch = int(ts.timestamp())
    return (int(epoch) // timeframe) * timeframe


def _bucket(epoch: int, timeframe: int) -> int:
    return (int(epoch) // timeframe) * timeframe


def _replace_with_retry(src: str, dst: str, attempts: int = 8, delay: float = 0.02) -> bool:
    for _ in range(attempts):
        try:
            os.replace(src, dst)
            return True
        except (PermissionError, OSError):
            time.sleep(delay)
    return False


class Bar:
    """شمعة واحدة في الجدول. `synthetic` = مُقفلة بشمعة مسطّحة مؤقتًا."""

    __slots__ = ("timestamp", "open", "high", "low", "close", "volume", "synthetic")

    def __init__(self, timestamp, open, high, low, close, volume=0.0, synthetic=False):
        self.timestamp = timestamp
        self.open = float(open)
        self.high = float(high)
        self.low = float(low)
        self.close = float(close)
        self.volume = float(volume or 0.0)
        self.synthetic = synthetic

    def merge(self, candle) -> None:
        """دمج شمعة/تِك في هذه الشمعة: القمم والقيعان تتمدد، والإغلاق يتحدّث."""
        self.open = float(candle.open)
        self.high = max(self.high, float(candle.high))
        self.low = min(self.low, float(candle.low))
        self.close = float(candle.close)
        self.volume = max(self.volume, float(getattr(candle, "volume", 0.0) or 0.0))
        if self.synthetic and float(candle.open) > 0:
            self.open = float(candle.open)
            self.synthetic = False


# ─────────────────────────────────────────────────────────────────────────────
# الكاتب
# ─────────────────────────────────────────────────────────────────────────────

class CandleWriter:
    def __init__(
        self,
        asset: str,
        csv_path: str,
        hst_path: Optional[str] = None,
        *,
        timeframe: int = DEFAULT_TIMEFRAME,
        window: int = HISTORY_CANDLES,
        offset_fn: Optional[Callable[[], int]] = None,
        digits_fn: Optional[Callable[[], int]] = None,
        min_write_interval: float = 1.0,
        include_forming: bool = True,
        now_fn: Optional[Callable[[], float]] = None,
        log: Callable[[str], None] = print,
    ) -> None:
        self.asset = asset
        self.csv_path = csv_path
        self.hst_path = hst_path
        self.timeframe = max(1, int(timeframe))
        self.window = max(2, int(window))
        self._offset_fn = offset_fn
        self._digits_fn = digits_fn
        self.min_write_interval = float(min_write_interval)
        self.include_forming = bool(include_forming)
        self._now_fn = now_fn
        self._log = log

        self.bars: dict[int, Bar] = {}      # key = bucket خام (UTC)

        # عدّادات للتحقق من عدم الفقدان وحماية التأخير
        self.merged = 0            # شموع/تِكات دُمجت فعلًا
        self.late_updates = 0      # تِكات وصلت لدقيقة اتقفلت واتصلحت
        self.dropped = 0           # خارج نافذة الـ 400
        self.future_rejected = 0   # طابع زمني مستقبلي (ساعة المنصة مقدّمة)
        self.synthetic = 0         # synthetic bars currently in memory (must remain zero)
        self.legacy_synthetic_ignored = 0
        self.writes = 0
        self.failed_writes = 0
        self.revision = 0

        self._last_write = 0.0
        self._last_sig = None
        self._seeding = False

    # ── توقيت ──────────────────────────────────────────────────────────────

    def _offset(self) -> int:
        if self._offset_fn is None:
            return 0
        try:
            return int(self._offset_fn())
        except Exception:
            return 0

    def _now_bucket(self) -> int:
        # Use the measured platform clock when supplied; fall back to system UTC.
        try:
            now = float(self._now_fn()) if self._now_fn is not None else time.time()
        except Exception:
            now = time.time()
        return _bucket(int(now), self.timeframe)

    def _bounds(self, now_bucket: int) -> tuple:
        return now_bucket - (self.window - 1) * self.timeframe, now_bucket

    # ── الإدخال ────────────────────────────────────────────────────────────

    def seed(self, candles: Iterable) -> dict:
        """يبني نافذة كاملة تنتهي بالدقيقة الحالية.

        الترتيب: استرجاع CSV ثم استبدال/تأكيد الشموع بتاريخ المنصة.
        الفجوات تُسجّل ولا تتحول إلى أسعار مختلقة.
        """
        now_bucket = self._now_bucket()
        start, end = self._bounds(now_bucket)

        self.bars.clear()
        self.synthetic = 0
        self.legacy_synthetic_ignored = 0
        self._seeding = True
        restored = 0
        try:
            restored = self._restore_from_csv(start, end)
            self.replace(candles)
            filled = self._fill_holes(start, end)
            self._trim(start, end)
        finally:
            self._seeding = False

        self.revision += 1
        self._last_sig = None
        return {
            "candles": len(self.bars),
            "filled": filled,
            "restored": restored,
        }

    def merge(self, candles: Optional[Iterable]) -> int:
        """دمج دفعة شموع/تِكات. ترجع عدد ما تغيّر."""
        if not candles:
            return 0
        changed = 0
        for candle in candles:
            if self.accept(candle):
                changed += 1
        return changed

    def replace(self, candles: Optional[Iterable]) -> int:
        """Replace complete OHLC bars with authoritative platform history."""
        if not candles:
            return 0
        changed = 0
        now_bucket = self._now_bucket()
        start, _ = self._bounds(now_bucket)
        for candle in candles:
            try:
                key = bucket_of(candle, self.timeframe)
                op = float(candle.open)
                hi = float(candle.high)
                lo = float(candle.low)
                cl = float(candle.close)
                vol = float(getattr(candle, "volume", 0.0) or 0.0)
            except (AttributeError, TypeError, ValueError, OverflowError):
                continue
            if key < start or key > now_bucket + self.timeframe:
                continue
            if not all(math.isfinite(v) and v > 0 for v in (op, hi, lo, cl)):
                continue
            if not math.isfinite(vol) or vol < 0 or hi < max(op, cl, lo) or lo > min(op, cl, hi):
                continue
            previous = self.bars.get(key)
            if previous is None or (previous.open, previous.high, previous.low, previous.close, previous.volume) != (op, hi, lo, cl, vol) or previous.synthetic:
                self.bars[key] = Bar(
                    datetime.fromtimestamp(key, tz=timezone.utc),
                    op, hi, lo, cl, vol, synthetic=False,
                )
                changed += 1
        if changed:
            self.merged += changed
            self.revision += changed
            self.synthetic = sum(1 for bar in self.bars.values() if bar.synthetic)
        return changed

    def accept(self, candle) -> bool:
        """دمج شمعة واحدة — نفس المسار للتِك الحي والتاريخ والتِك المتأخر."""
        try:
            key = bucket_of(candle, self.timeframe)
        except (ValueError, TypeError, OverflowError):
            return False

        now_bucket = self._now_bucket()
        if key > now_bucket + self.timeframe:
            # ساعة المنصة مقدّمة عن ساعة الجهاز بأكثر من إطار: لا نثق بها.
            self.future_rejected += 1
            return False

        start, _ = self._bounds(now_bucket)
        if key < start:
            self.dropped += 1
            return False

        if key < now_bucket and not self._seeding:
            # Count only late candles that are actually accepted into the window.
            self.late_updates += 1

        bar = self.bars.get(key)
        if bar is None:
            self.bars[key] = Bar(
                datetime.fromtimestamp(key, tz=timezone.utc),
                candle.open, candle.high, candle.low, candle.close,
                getattr(candle, "volume", 0.0) or 0.0,
            )
        else:
            was_synthetic = bar.synthetic
            bar.merge(candle)
            if was_synthetic and not bar.synthetic:
                self.synthetic = max(0, self.synthetic - 1)

        self.merged += 1
        self.revision += 1
        return True

    # ── إصلاح الجدول ───────────────────────────────────────────────────────

    def _fill_holes(self, start: int, end: int) -> int:
        """Do not fabricate prices; missing buckets remain measurable gaps."""
        # Keep the count of legacy synthetic rows that were ignored on restore.
        return 0

    def _first_price(self) -> Optional[float]:
        if not self.bars:
            return None
        first = self.bars[min(self.bars)]
        return first.open or first.close

    def _trim(self, start: int, end: int) -> None:
        for key in [k for k in self.bars if k < start or k > end]:
            del self.bars[key]
            self.dropped += 1

    def refresh_window(self, force: bool = False) -> int:
        """يوسّع الجدول مع مرور الدقايق ويقفل أي فراغ جديد.

        يُنادى كلما مرّت دقيقة (من الـ save) حتى لا يبقى الجدول واقفًا على
        نافذة قديمة.
        """
        if not self.bars:
            return 0
        now_bucket = self._now_bucket()
        start, end = self._bounds(now_bucket)
        # Recheck the full window every save; an existing newest bar does not
        # prove that older minutes are contiguous.
        before_keys = set(self.bars)
        filled = self._fill_holes(start, end)
        self._trim(start, end)
        if filled or set(self.bars) != before_keys:
            self.revision += 1
        return filled

    def _restore_from_csv(self, start: int, end: int) -> int:
        """استرجاع الشموع الصالحة من الملف السابق (استمرارية بعد إعادة التشغيل)."""
        offset = self._offset()
        restored = 0
        try:
            with open(self.csv_path, "r", newline="", encoding="utf-8", errors="replace") as f:
                for row in csv.reader(f):
                    if len(row) < 5 or row[0].strip().lower() == "time":
                        continue
                    try:
                        stamp = int(float(row[0])) - offset
                        op, hi, lo, cl = (float(x) for x in row[1:5])
                        vol = float(row[5]) if len(row) > 5 and row[5].strip() else 0.0
                    except (ValueError, TypeError):
                        continue
                    key = _bucket(stamp, self.timeframe)
                    if key < start or key > end:
                        continue
                    if not all(math.isfinite(v) and v > 0 for v in (op, hi, lo, cl)):
                        continue
                    if not math.isfinite(vol) or vol < 0:
                        continue
                    if hi < max(op, cl, lo) or lo > min(op, cl, hi):
                        continue
                    synthetic = (
                        len(row) > 6
                        and row[6].strip().lower() in {"1", "true", "yes"}
                    )
                    if synthetic:
                        self.legacy_synthetic_ignored += 1
                        continue
                    self.bars[key] = Bar(
                        datetime.fromtimestamp(key, tz=timezone.utc),
                        op, hi, lo, cl, vol, synthetic=False,
                    )
                    restored += 1
        except OSError:
            return 0
        return restored

    # ── القراءة ────────────────────────────────────────────────────────────

    def ordered(self) -> list:
        """(epoch المكتوب في الملفات، الشمعة) مرتبة زمنيًا."""
        offset = self._offset()
        keys = sorted(key for key, bar in self.bars.items() if not bar.synthetic)
        if not self.include_forming and keys and keys[-1] == self._now_bucket():
            keys = keys[:-1]
        return [(key + offset, self.bars[key]) for key in keys]

    def times(self) -> list:
        """أزمنة الشموع الخام (UTC) مرتبة — تُستخدم لكشف الفجوات."""
        return sorted(key for key, bar in self.bars.items() if not bar.synthetic)

    def check(self) -> dict:
        keys = sorted(key for key, bar in self.bars.items() if not bar.synthetic)
        missing = 0
        if len(keys) > 1:
            step = self.timeframe
            missing = int((keys[-1] - keys[0]) // step + 1 - len(keys))
        return {
            "candles": len(keys),
            "missing": missing,
            "synthetic": self.synthetic,
            "legacy_synthetic_ignored": self.legacy_synthetic_ignored,
            "late_updates": self.late_updates,
            "merged": self.merged,
            "dropped": self.dropped,
            "future_rejected": self.future_rejected,
            "writes": self.writes,
            "failed_writes": self.failed_writes,
            "first": keys[0] if keys else 0,
            "last": keys[-1] if keys else 0,
        }

    # ── الكتابة ────────────────────────────────────────────────────────────

    def write(self, force: bool = False) -> bool:
        if not self.bars:
            return False
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_write) < self.min_write_interval:
            return False

        self.refresh_window()          # Trim the rolling window; never invent prices.
        rows = self.ordered()
        if not rows:
            return False

        sig = (len(rows), rows[-1][0], round(rows[-1][1].close, 10), self.revision)
        if not force and sig == self._last_sig:
            return False

        ok_csv = self._write_csv_file(rows)
        ok_hst = self._write_hst_file(rows)
        if ok_csv and ok_hst:
            self._last_write = time.monotonic()
            self._last_sig = sig
            self.writes += 1
            return True
        self.failed_writes += 1
        return False

    def _write_csv_file(self, rows: list) -> bool:
        tmp = self.csv_path + ".tmp"
        try:
            d = os.path.dirname(self.csv_path)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(tmp, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["Time", "Open", "High", "Low", "Close", "Volume", "Synthetic"])
                for epoch, bar in rows:
                    w.writerow([epoch, bar.open, bar.high, bar.low, bar.close, bar.volume or 0, int(bool(bar.synthetic))])
        except OSError as e:
            self._log(f"⚠️  [{self.asset}] CSV write failed: {e}")
            return False
        return _replace_with_retry(tmp, self.csv_path)

    def _write_hst_file(self, rows: list) -> bool:
        if not self.hst_path:
            return True
        tmp = self.hst_path + ".tmp"
        digits = 5
        if self._digits_fn is not None:
            try:
                digits = int(self._digits_fn())
            except Exception:
                digits = 5
        last_time = rows[-1][0]
        period_min = max(1, self.timeframe // 60)

        try:
            d = os.path.dirname(self.hst_path)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(tmp, "wb") as f:
                f.write(struct.pack("<i", 400))
                f.write(b"\x00" * 64)
                f.write(self.asset.encode("ascii", "ignore")[:11].ljust(12, b"\x00"))
                f.write(struct.pack("<i", period_min))
                f.write(struct.pack("<i", digits))
                f.write(struct.pack("<i", 0))
                f.write(struct.pack("<i", last_time))
                f.write(b"\x00" * 52)
                for epoch, bar in rows:
                    f.write(struct.pack(
                        "<i d d d d d",
                        epoch,
                        float(bar.open),
                        float(bar.low),
                        float(bar.high),
                        float(bar.close),
                        float(bar.volume or 0.0),
                    ))
        except (OSError, struct.error) as e:
            self._log(f"⚠️  [{self.asset}] HST write failed: {e}")
            return False
        return _replace_with_retry(tmp, self.hst_path)

# CURVA3_CANDLE_WRITER_INTEGRATION_V1
