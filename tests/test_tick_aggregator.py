import unittest
from datetime import datetime, timezone

from tick_aggregator import TickCandleAggregator


class Candle:
    def __init__(self, ts, op, hi, lo, cl, volume=0):
        self.timestamp = datetime.fromtimestamp(ts, tz=timezone.utc)
        self.open, self.high, self.low, self.close = op, hi, lo, cl
        self.volume = volume


class TickAggregatorTests(unittest.TestCase):
    def test_out_of_order_ticks_use_event_time_for_open_and_close(self):
        agg = TickCandleAggregator(60)
        agg.add_tick(85, 10.0)
        agg.add_tick(65, 8.0)
        agg.add_tick(75, 12.0)
        bar = agg.bars[60]
        self.assertEqual((bar.open, bar.high, bar.low, bar.close), (8.0, 12.0, 8.0, 10.0))
        self.assertEqual((bar.open_tick_ts, bar.close_tick_ts), (65, 85))

    def test_late_tick_updates_its_original_bucket_not_latest_bucket(self):
        agg = TickCandleAggregator(60)
        agg.add_tick(185, 20.0)
        agg.add_tick(125, 10.0)
        self.assertEqual(sorted(agg.bars), [120, 180])
        self.assertEqual(agg.latest().timestamp, 180)
        self.assertEqual(agg.bars[120].close, 10.0)
        self.assertEqual(agg.bars[180].close, 20.0)

    def test_history_bucket_is_preserved_and_late_tick_updates_bucket(self):
        agg = TickCandleAggregator(60)
        agg.seed([Candle(120, 10, 15, 9, 12)])
        agg.add_tick(145, 17)
        bar = agg.bars[120]
        self.assertEqual(bar.open, 10)
        self.assertEqual(bar.high, 17)
        self.assertEqual(bar.low, 9)
        self.assertEqual(bar.close, 17)

    def test_duplicate_tick_is_not_counted_twice(self):
        agg = TickCandleAggregator(60)
        agg.add_tick(65, 1.25)
        self.assertIsNone(agg.add_tick(65, 1.25))
        self.assertEqual(agg.accepted_ticks, 1)
        self.assertEqual(agg.duplicate_ticks, 1)

    def test_invalid_tick_is_rejected(self):
        agg = TickCandleAggregator(60)
        self.assertIsNone(agg.add_tick(0, 1.0))
        self.assertIsNone(agg.add_tick(65, float('nan')))
        self.assertEqual(agg.invalid_ticks, 2)
        self.assertEqual(agg.bars, {})

    def test_bucket_retention_is_bounded(self):
        agg = TickCandleAggregator(60, max_buckets=3)
        for ts in (5, 65, 125, 185, 245):
            agg.add_tick(ts, 1.0 + ts / 1000)
        self.assertEqual(len(agg.bars), 3)
        self.assertEqual(agg.pruned_buckets, 2)
        self.assertEqual(sorted(agg.bars), [120, 180, 240])


if __name__ == '__main__':
    unittest.main()
