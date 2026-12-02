import unittest
from datetime import datetime, timezone
import time

from po_client import Candle, PocketOptionClient


class HistoryFreshnessTests(unittest.TestCase):
    def test_delayed_latest_minute_does_not_discard_valid_history(self):
        client = PocketOptionClient({}, debug=False)
        now_bucket = (int(time.time()) // 60) * 60
        stale = Candle(datetime.fromtimestamp(now_bucket - 180, tz=timezone.utc),
                       1.0, 1.1, 0.9, 1.05)
        latest = Candle(datetime.fromtimestamp(now_bucket - 120, tz=timezone.utc),
                        1.05, 1.2, 1.0, 1.1)
        self.assertTrue(client._last_closed_candle_ok('EURUSD_otc', 60, [stale, latest]))

    def test_broker_clock_ahead_of_device_does_not_reject_history(self):
        client = PocketOptionClient({}, debug=False)
        now_bucket = (int(time.time()) // 60) * 60
        future = now_bucket + 6 * 3600
        candles = [
            Candle(datetime.fromtimestamp(future - 60, tz=timezone.utc), 1.0, 1.1, 0.9, 1.0),
            Candle(datetime.fromtimestamp(future, tz=timezone.utc), 1.0, 1.1, 0.9, 1.05),
        ]
        self.assertTrue(client._last_closed_candle_ok('EURUSD_otc', 60, candles))

    def test_empty_history_is_rejected(self):
        client = PocketOptionClient({}, debug=False)
        self.assertFalse(client._last_closed_candle_ok('EURUSD_otc', 60, []))


if __name__ == '__main__':
    unittest.main()
