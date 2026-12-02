import asyncio
import unittest
from datetime import datetime, timezone

import multi_runner_2
from multi_runner_2 import MultiRunner


class Candle:
    def __init__(self, ts, op, hi, lo, cl, volume=0):
        self.timestamp = datetime.fromtimestamp(ts, tz=timezone.utc)
        self.open, self.high, self.low, self.close = op, hi, lo, cl
        self.volume = volume


class FakeWriter:
    def __init__(self):
        self.replaced = []

    def replace(self, candles):
        self.replaced.extend(candles)
        return len(candles)


class FakeState:
    def __init__(self, candles):
        self.candles = {c.timestamp: c for c in candles}
        self.writer = FakeWriter()
        self.saved = 0

    def save(self, force=False):
        self.saved += 1


class FakeClient:
    def __init__(self, candles):
        self.candles = candles
        self.activated = []

    async def get_candles(self, asset, period, count):
        return self.candles

    def activate_live(self, asset):
        self.activated.append(asset)


class GapRepairTests(unittest.TestCase):
    def test_backfill_corrects_existing_and_restores_missing_datetime_keyed_bars(self):
        now = (int(__import__('time').time()) // 60) * 60
        t0, t1, t2 = now - 600, now - 540, now - 420
        later = [now - 360, now - 300, now - 240, now - 180, now - 120, now - 60]
        # t1 is missing; both endpoints exist but contain deliberately wrong OHLC.
        existing = [
            Candle(t0, 1.0, 1.1, 0.9, 1.0),
            Candle(t2, 1.0, 1.1, 0.9, 1.0),
        ] + [Candle(ts, 1.0, 1.1, 0.9, 1.0) for ts in later]
        state = FakeState(existing)
        authoritative = [
            Candle(t0, 1.2, 1.4, 1.1, 1.3),
            Candle(t1, 1.3, 1.5, 1.2, 1.4),
            Candle(t2, 1.4, 1.6, 1.3, 1.5),
        ]
        client = FakeClient(authoritative)

        runner = MultiRunner.__new__(MultiRunner)
        runner.states = {'EURUSD_otc': state}
        runner._reseed_sem = asyncio.Semaphore(1)
        runner._get_asset_lock = lambda asset: asyncio.Lock()
        runner._push_event = lambda *args, **kwargs: None

        old_gap = multi_runner_2.RESEED_GAP
        multi_runner_2.RESEED_GAP = 0
        try:
            asyncio.run(runner._repair_asset_gaps('EURUSD_otc', client))
        finally:
            multi_runner_2.RESEED_GAP = old_gap

        by_epoch = {int(c.timestamp.timestamp()): c for c in state.candles.values()}
        self.assertIn(t1, by_epoch)
        self.assertEqual((by_epoch[t0].open, by_epoch[t0].high, by_epoch[t0].low, by_epoch[t0].close),
                         (1.2, 1.4, 1.1, 1.3))
        self.assertEqual((by_epoch[t2].open, by_epoch[t2].high, by_epoch[t2].low, by_epoch[t2].close),
                         (1.4, 1.6, 1.3, 1.5))
        self.assertEqual(len(state.writer.replaced), 3)
        self.assertEqual(state.saved, 1)
        self.assertEqual(client.activated, ['EURUSD_otc'])


if __name__ == '__main__':
    unittest.main()
