#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline verification for the Curva3 event-time candle engine."""
from __future__ import annotations

import ast
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent
EXCLUDED = {'.git', '.venv', 'venv', '__pycache__'}
REQUIRED = {
    'tick_aggregator.py': ('class TickCandleAggregator', 'def add_tick', 'def seed', 'def check'),
    'po_client.py': ('from tick_aggregator import TickCandleAggregator', 'def _prepare_history_handoff', 'def _apply_tick_to_candle', 'keeping valid history for recovery'),
    'candle_writer.py': ('class CandleWriter', 'def replace', 'def accept', 'def write', 'def check', 'Do not fabricate prices'),
    'multi_runner_2.py': ('from candle_writer import CandleWriter', 'class AssetState', 'def on_stream', 'def _repair_asset_gaps', 'current.writer.replace(authoritative)'),
    'chart_api.py': ('from project_paths import resolve_project_paths', 'def _load_csv', 'RECOVER_ON_REQUEST = False', 'Synthetic legacy rows are diagnostics only'),
    'main_runner.py': ('from project_paths import resolve_project_paths', 'def _write_csv', 'def _write_hst', 'def _get_offset_seconds'),
    'project_paths.py': ('def resolve_project_paths', 'MT4_TERMINAL_DIR', 'KOVEER_FILES_DIR'),
}


def main() -> int:
    print('=== Curva3 candle engine verification ===')
    py_files = sorted(
        p for p in ROOT.rglob('*.py')
        if not any(part in EXCLUDED for part in p.parts)
    )
    errors = []
    for path in py_files:
        try:
            source = path.read_text(encoding='utf-8-sig')
            ast.parse(source, filename=str(path))
            compile(source, str(path), 'exec')
        except Exception as exc:
            errors.append(f'SYNTAX {path.relative_to(ROOT)}: {exc}')
    print(f'[CHECK] Python source syntax: {len(py_files)} files')

    for filename, markers in REQUIRED.items():
        path = ROOT / filename
        if not path.is_file():
            errors.append(f'MISSING {filename}')
            continue
        source = path.read_text(encoding='utf-8-sig')
        for marker in markers:
            if marker not in source:
                errors.append(f'MISSING FEATURE {filename}: {marker}')

    if errors:
        for error in errors:
            print('[FAIL]', error)
        return 2

    print('[CHECK] Required engine, writer, recovery, chart, and MT4 entry points: present')
    result = subprocess.run(
        [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests', '-v'],
        cwd=str(ROOT),
    )
    if result.returncode:
        print('[FAIL] Unit tests')
        return result.returncode
    print('[PASS] All source checks and unit tests passed')
    print('[NOTE] Live Pocket Option authentication/network and MT4 terminal I/O require the user environment.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
