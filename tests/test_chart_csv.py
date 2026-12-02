import csv
import importlib
import os
import sys
import tempfile
import types
import unittest


def _install_flask_stub_if_missing():
    try:
        import flask  # noqa: F401
        return
    except ImportError:
        pass

    flask = types.ModuleType('flask')

    class Blueprint:
        def __init__(self, *args, **kwargs):
            pass

        def route(self, *args, **kwargs):
            return lambda fn: fn

    flask.Blueprint = Blueprint
    flask.jsonify = lambda *args, **kwargs: (args, kwargs)
    flask.request = types.SimpleNamespace(args={})
    flask.send_from_directory = lambda *args, **kwargs: None
    sys.modules['flask'] = flask


_install_flask_stub_if_missing()
chart_api = importlib.import_module('chart_api')


class ChartCsvTests(unittest.TestCase):
    def test_chart_never_exposes_legacy_synthetic_bars(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, 'EURUSD_otc_M1.csv')
            with open(path, 'w', newline='', encoding='utf-8') as f:
                w = csv.writer(f)
                w.writerow(['Time','Open','High','Low','Close','Volume','Synthetic'])
                w.writerow([60, 1, 1, 1, 1, 0, 1])
                w.writerow([120, 1, 1.2, .9, 1.1, 4, 0])
            result = chart_api._load_csv(path)
            self.assertEqual(list(result), [120])
            self.assertEqual(result[120]['close'], 1.1)


if __name__ == '__main__':
    unittest.main()
