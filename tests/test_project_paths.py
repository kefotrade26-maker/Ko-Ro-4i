import os
import tempfile
import unittest
from unittest.mock import patch

from project_paths import resolve_project_paths


class ProjectPathTests(unittest.TestCase):
    def test_standalone_project_uses_root_files(self):
        with tempfile.TemporaryDirectory() as td:
            os.makedirs(os.path.join(td, 'Files'))
            with patch.dict(os.environ, {}, clear=True):
                paths = resolve_project_paths(os.path.join(td, 'main_runner.py'))
            self.assertEqual(paths.base_dir, td)
            self.assertEqual(paths.files_dir, os.path.join(td, 'Files'))
            self.assertFalse(paths.use_mt4)

    def test_explicit_terminal_path_wins_over_project_files(self):
        with tempfile.TemporaryDirectory() as td:
            project = os.path.join(td, 'project')
            terminal = os.path.join(td, 'terminal')
            os.makedirs(os.path.join(project, 'Files'))
            os.makedirs(os.path.join(terminal, 'MQL4', 'Files'))
            with patch.dict(os.environ, {'MT4_TERMINAL_DIR': terminal}, clear=True):
                paths = resolve_project_paths(os.path.join(project, 'main_runner.py'))
            self.assertEqual(paths.base_dir, terminal)
            self.assertEqual(paths.files_dir, os.path.join(terminal, 'MQL4', 'Files'))
            self.assertTrue(paths.use_mt4)

    def test_script_inside_mql4_uses_sibling_files(self):
        with tempfile.TemporaryDirectory() as td:
            mql4 = os.path.join(td, 'MQL4')
            os.makedirs(os.path.join(mql4, 'Files'))
            with patch.dict(os.environ, {}, clear=True):
                paths = resolve_project_paths(os.path.join(mql4, 'main_runner.py'))
            self.assertEqual(paths.base_dir, td)
            self.assertEqual(paths.files_dir, os.path.join(mql4, 'Files'))
            self.assertTrue(paths.use_mt4)

    def test_explicit_files_override_is_shared(self):
        with tempfile.TemporaryDirectory() as td:
            override = os.path.join(td, 'shared')
            with patch.dict(os.environ, {'KOVEER_FILES_DIR': override}, clear=True):
                paths = resolve_project_paths(os.path.join(td, 'main_runner.py'))
            self.assertEqual(paths.files_dir, override)


if __name__ == '__main__':
    unittest.main()
