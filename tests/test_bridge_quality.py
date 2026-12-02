import csv
import os
import tempfile
import unittest

from bridge_quality import read_csv_timestamps


class BridgeQualityTests(unittest.TestCase):
    def test_legacy_synthetic_rows_do_not_count_as_real_coverage(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, 'EURUSD_otc_M1.csv')
            with open(path, 'w', newline='', encoding='utf-8') as f:
                w = csv.writer(f)
                w.writerow(['Time','Open','High','Low','Close','Volume','Synthetic'])
                w.writerow([60, 1, 1, 1, 1, 0, 1])
                w.writerow([120, 1, 1.2, .9, 1.1, 3, 0])
            self.assertEqual(read_csv_timestamps(path), {120})


if __name__ == '__main__':
    unittest.main()
