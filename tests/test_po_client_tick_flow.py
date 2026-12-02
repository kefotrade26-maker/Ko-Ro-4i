import unittest
from datetime import datetime, timezone

from po_client import Candle, PocketOptionClient


class PocketOptionTickFlowTests(unittest.TestCase):
    def test_history_handoff_replays_pending_ticks_into_original_buckets(self):
        client = PocketOptionClient({}, debug=False)
        client._pending_ticks['EURUSD_otc'] = [(185, 1.20), (125, 1.10), (195, 1.30)]
        history = [
            Candle(datetime.fromtimestamp(120, tz=timezone.utc), 1.00, 1.05, .95, 1.02),
            Candle(datetime.fromtimestamp(180, tz=timezone.utc), 1.02, 1.10, 1.00, 1.08),
        ]
        snapshot = client._prepare_history_handoff('EURUSD_otc', 60, history)
        self.assertEqual([int(c.timestamp.timestamp()) for c in snapshot], [120, 180])
        old = client._tick_aggregators['EURUSD_otc'].bars[120]
        self.assertEqual((old.open, old.high, old.low, old.close),
                         (1.00, 1.10, .95, 1.10))
        latest = client._tick_aggregators['EURUSD_otc'].bars[180]
        self.assertEqual((latest.open, latest.high, latest.low, latest.close),
                         (1.02, 1.30, 1.00, 1.30))
        self.assertEqual(client._current_candles['EURUSD_otc']['timestamp'], 180)
        self.assertEqual(client._pending_ticks['EURUSD_otc'], [])

    def test_live_ticks_emit_correct_older_bucket_without_resetting_latest(self):
        client = PocketOptionClient({}, debug=False)
        client._periods['EURUSD_otc'] = 60
        received = []
        client.on_stream(received.append)

        client._apply_tick_to_candle('EURUSD_otc', 185, 1.20, emit=True)
        client._apply_tick_to_candle('EURUSD_otc', 125, 1.10, emit=True)
        client._apply_tick_to_candle('EURUSD_otc', 195, 1.30, emit=True)

        agg = client._tick_aggregators['EURUSD_otc']
        self.assertEqual(sorted(agg.bars), [120, 180])
        self.assertEqual(client._current_candles['EURUSD_otc']['timestamp'], 180)
        old = agg.bars[120]
        self.assertEqual((old.open, old.high, old.low, old.close),
                         (1.10, 1.10, 1.10, 1.10))
        latest = agg.bars[180]
        self.assertEqual((latest.open, latest.high, latest.low, latest.close),
                         (1.20, 1.30, 1.20, 1.30))
        self.assertEqual(len(received), 3)
        self.assertEqual(received[1]['candles'][0].timestamp,
                         datetime.fromtimestamp(120, tz=timezone.utc))


if __name__ == '__main__':
    unittest.main()
