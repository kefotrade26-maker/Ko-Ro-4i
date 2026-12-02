import importlib
import sys
import types
import unittest


def _ensure_flask_importable():
    module = sys.modules.get('flask')
    if module is None:
        try:
            import flask as module  # noqa: F401
            return
        except ImportError:
            module = types.ModuleType('flask')
            sys.modules['flask'] = module

    def decorator(*args, **kwargs):
        return lambda fn: fn

    if not hasattr(module, 'Blueprint'):
        class Blueprint:
            def __init__(self, *args, **kwargs):
                pass
            route = decorator
        module.Blueprint = Blueprint

    if not hasattr(module, 'Flask'):
        class FakeFlask:
            def __init__(self, *args, **kwargs):
                self.config = {}
            before_request = decorator
            after_request = decorator
            errorhandler = decorator
            route = decorator
            def register_blueprint(self, *args, **kwargs):
                return None
            def run(self, *args, **kwargs):
                return None
        module.Flask = FakeFlask

    if not hasattr(module, 'abort'):
        module.abort = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError('abort'))
    if not hasattr(module, 'jsonify'):
        module.jsonify = lambda *args, **kwargs: (args, kwargs)
    if not hasattr(module, 'request'):
        module.request = types.SimpleNamespace(args={}, headers={}, remote_addr='127.0.0.1', is_json=True)
    if not hasattr(module, 'send_from_directory'):
        module.send_from_directory = lambda *args, **kwargs: None


_ensure_flask_importable()


class ImportSmokeTests(unittest.TestCase):
    def test_all_runtime_modules_import_without_starting_services(self):
        modules = [
            'tick_aggregator', 'po_auth', 'po_client', 'main_runner',
            'candle_writer', 'multi_runner_2', 'bridge_quality',
            'candle_backfill', 'zones_api', 'chart_api',
            'dashboard_server_2', 'dashboard_with_chart',
        ]
        loaded = {}
        for name in modules:
            with self.subTest(module=name):
                loaded[name] = importlib.import_module(name)
                self.assertIsNotNone(loaded[name])

        files_dirs = {
            loaded['main_runner'].FILES_DIR,
            loaded['dashboard_server_2'].FILES_DIR,
            loaded['chart_api'].FILES_DIR,
            loaded['bridge_quality'].FILES_DIR,
        }
        self.assertEqual(len(files_dirs), 1, 'runner, dashboard, chart, and quality must share Files directory')


if __name__ == '__main__':
    unittest.main()
