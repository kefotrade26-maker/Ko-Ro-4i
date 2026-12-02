import csv
import os
import struct
import tempfile
import unittest
from datetime import datetime, timezone

from candle_writer import CandleWriter


class Candle:
    def __init__(self, ts, op, hi, lo, cl, volume=0):
        self.timestamp = datetime.fromtimestamp(ts, tz=timezone.utc)
        self.open, self.high, self.low, self.close = op, hi, lo, cl
        self.volume = volume


class CandleWriterTests(unittest.TestCase):
    def test_gap_is_reported_not_fabricated_and_csv_hst_match(self):
        with tempfile.TemporaryDirectory() as td:
            csv_path = os.path.join(td, 'EURUSD_otc_M1.csv')
            hst_path = os.path.join(td, 'EURUSD_otc1.hst')
            writer = CandleWriter(
                'EURUSD_otc', csv_path, hst_path,
                timeframe=60, window=4, now_fn=lambda: 300,
                min_write_interval=0,
            )
            writer.seed([
                Candle(120, 1.0, 1.2, 0.9, 1.1),
                Candle(180, 1.1, 1.3, 1.0, 1.2),
                Candle(300, 1.2, 1.4, 1.1, 1.3),
            ])
            self.assertEqual(writer.check()['candles'], 3)
            self.assertEqual(writer.check()['missing'], 1)
            self.assertEqual(writer.check()['synthetic'], 0)
            self.assertTrue(writer.write(force=True))

            with open(csv_path, newline='', encoding='utf-8') as f:
                rows = list(csv.reader(f))
            self.assertEqual(len(rows) - 1, 3)
            self.assertEqual(rows[0][-1], 'Synthetic')
            self.assertTrue(all(row[-1] == '0' for row in rows[1:]))
            self.assertEqual(os.path.getsize(hst_path), 148 + 3 * 44)
            with open(hst_path, 'rb') as f:
                header = f.read(148)
                self.assertEqual(struct.unpack('<i', header[:4])[0], 400)
                hst_rows = [struct.unpack('<i d d d d d', f.read(44)) for _ in range(3)]
            for csv_row, hst_row in zip(rows[1:], hst_rows):
                self.assertEqual(int(csv_row[0]), hst_row[0])
                self.assertAlmostEqual(float(csv_row[1]), hst_row[1])
                self.assertAlmostEqual(float(csv_row[2]), hst_row[3])
                self.assertAlmostEqual(float(csv_row[3]), hst_row[2])
                self.assertAlmostEqual(float(csv_row[4]), hst_row[4])

    def test_replace_corrects_existing_ohlc_not_just_missing_timestamp(self):
        with tempfile.TemporaryDirectory() as td:
            writer = CandleWriter(
                'EURUSD_otc', os.path.join(td, 'bars.csv'),
                timeframe=60, window=5, now_fn=lambda: 300,
                min_write_interval=0,
            )
            writer.seed([Candle(180, 1.0, 1.5, 0.8, 1.1)])
            changed = writer.replace([Candle(180, 1.2, 1.4, 1.0, 1.3, 7)])
            self.assertEqual(changed, 1)
            bar = writer.bars[180]
            self.assertEqual((bar.open, bar.high, bar.low, bar.close, bar.volume),
                             (1.2, 1.4, 1.0, 1.3, 7.0))

    def test_live_full_bucket_snapshot_can_correct_open_by_event_time(self):
        with tempfile.TemporaryDirectory() as td:
            writer = CandleWriter(
                'EURUSD_otc', os.path.join(td, 'bars.csv'),
                timeframe=60, window=5, now_fn=lambda: 300,
                min_write_interval=0,
            )
            writer.seed([Candle(180, 1.0, 1.2, 0.9, 1.1)])
            writer.merge([Candle(180, 0.95, 1.3, 0.8, 1.25)])
            bar = writer.bars[180]
            self.assertEqual((bar.open, bar.high, bar.low, bar.close),
                             (0.95, 1.3, 0.8, 1.25))

    def test_legacy_synthetic_csv_rows_are_not_restored_or_written(self):
        with tempfile.TemporaryDirectory() as td:
            csv_path = os.path.join(td, 'bars.csv')
            with open(csv_path, 'w', newline='', encoding='utf-8') as f:
                w = csv.writer(f)
                w.writerow(['Time','Open','High','Low','Close','Volume','Synthetic'])
                w.writerow([180, 1, 1, 1, 1, 0, 1])
                w.writerow([240, 1, 1.2, .9, 1.1, 2, 0])
            writer = CandleWriter('EURUSD_otc', csv_path, timeframe=60,
                                  window=5, now_fn=lambda: 300, min_write_interval=0)
            info = writer.seed([])
            self.assertEqual(info['restored'], 1)
            self.assertEqual(writer.synthetic, 0)
            self.assertEqual(writer.legacy_synthetic_ignored, 1)
            self.assertEqual(sorted(writer.bars), [240])
            self.assertEqual([ts for ts, _ in writer.ordered()], [240])


if __name__ == '__main__':
    unittest.main()
