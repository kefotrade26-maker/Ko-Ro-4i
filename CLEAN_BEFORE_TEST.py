
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
KoveerBridge — Safe cleanup before testing.

This script refuses to clean anything unless it can verify that
the project's Python services are stopped.

It never deletes CSV, HST, HAR, history, templates or source files.
"""

import argparse
import glob
import os
import shutil
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
from project_paths import resolve_project_paths

_PATHS = resolve_project_paths(__file__)
MQL4_DIR = os.path.join(_PATHS.base_dir, "MQL4")
FILES_DIR = _PATHS.files_dir
REPORTS = os.path.join(HERE, "Reports")

TARGETS = (
    "multi_runner_2.py",
    "dashboard_server_2.py",
    "dashboard_with_chart.py",
)

SKIP_DIRS = {
    "venv",
    "env",
    ".venv",
    "Legacy",
    ".git",
    "Reports",
    "history",
    "logs",
}


def _hr(title):
    print("\n" + "=" * 62)
    print("  " + title)
    print("=" * 62)


def _normal_path(value):
    return os.path.normcase(
        os.path.normpath(os.path.abspath(value))
    )


def find_running():
    """
    Return:
        list of (pid, script) if matching processes exist
        [] if process scan completed successfully and none exist
        None if process state cannot be verified
    """
    try:
        import psutil
    except ImportError:
        print("ERROR: psutil is missing. Cannot verify running processes.")
        return None

    root = _normal_path(HERE)
    hits = []

    try:
        processes = psutil.process_iter(
            ["pid", "name", "cmdline"]
        )

        for process in processes:
            try:
                info = process.info
                name = (info.get("name") or "").lower()

                if not name.startswith("python"):
                    continue

                cmdline = info.get("cmdline")

                if not cmdline:
                    print(
                        "ERROR: Cannot inspect Python process PID {}."
                        .format(info.get("pid"))
                    )
                    return None

                joined = " ".join(str(x) for x in cmdline)
                normalized_cmd = os.path.normcase(
                    os.path.normpath(joined)
                )

                # Require the project root and exact target script.
                if root not in normalized_cmd:
                    continue

                for target in TARGETS:
                    target_path = _normal_path(
                        os.path.join(HERE, target)
                    )

                    if target_path in normalized_cmd:
                        hits.append((info["pid"], target))
                        break

            except psutil.NoSuchProcess:
                continue
            except psutil.ZombieProcess:
                continue
            except psutil.AccessDenied:
                print(
                    "ERROR: Access denied while inspecting a process. "
                    "Cleanup cancelled."
                )
                return None
            except Exception as exc:
                print(
                    "ERROR: Process inspection failed: {}"
                    .format(type(exc).__name__)
                )
                return None

    except Exception as exc:
        print(
            "ERROR: Process scan failed: {}"
            .format(type(exc).__name__)
        )
        return None

    return hits


def check_no_running():
    hits = find_running()

    if hits is None:
        print("Cleanup blocked: process state is unknown.")
        return False

    if hits:
        print("Cleanup blocked: project processes are still running.")

        for pid, script in hits:
            print("  PID {:>6} -> {}".format(pid, script))

        print("\nRun stop_windows.bat first.")
        return False

    print("Verified: no project service is running.")
    return True


def _rm_file(path):
    if not os.path.isfile(path):
        return False

    try:
        os.remove(path)
        print("  Removed: {}".format(os.path.relpath(path, HERE)))
        return True
    except OSError as exc:
        print("  WARNING: Could not remove {}: {}".format(path, exc))
        return False


def _rm_dir(path):
    if not os.path.isdir(path):
        return False

    try:
        shutil.rmtree(path)
        print("  Removed: {}/".format(os.path.relpath(path, HERE)))
        return True
    except OSError as exc:
        print("  WARNING: Could not remove {}: {}".format(path, exc))
        return False


def clean_artifacts():
    _hr("Step 1 - Temporary artifacts")
    removed = 0

    known_files = (
        os.path.join(FILES_DIR, "bridge_telemetry.json"),
        os.path.join(FILES_DIR, "bridge_telemetry.json.tmp"),
    )

    for path in known_files:
        if _rm_file(path):
            removed += 1

    patterns = (
        os.path.join(FILES_DIR, "*.tmp"),
        os.path.join(FILES_DIR, "*.recovery.tmp"),
        os.path.join(HERE, "*.pyc"),
    )

    for pattern in patterns:
        for path in glob.glob(pattern):
            if _rm_file(path):
                removed += 1

    for root, dirs, _files in os.walk(HERE):
        relative = os.path.relpath(root, HERE)
        parts = set(relative.split(os.sep))

        if parts.intersection(SKIP_DIRS):
            dirs[:] = []
            continue

        if "__pycache__" in dirs:
            cache_dir = os.path.join(root, "__pycache__")

            if _rm_dir(cache_dir):
                removed += 1

            if "__pycache__" in dirs:
                dirs.remove("__pycache__")

    print("\nRemoved {} temporary item(s).".format(removed))


def reset_control_file():
    _hr("Step 2 - Reset active assets")

    if not os.path.isdir(FILES_DIR):
        print("WARNING: MQL4/Files folder does not exist.")
        return False

    path = os.path.join(FILES_DIR, "active_assets.txt")

    try:
        with open(path, "w", encoding="utf-8") as file:
            file.write("[]")

        print("Reset: MQL4/Files/active_assets.txt")
        return True

    except OSError as exc:
        print("ERROR: Could not reset active_assets.txt: {}".format(exc))
        return False


def new_experiment():
    _hr("Step 3 - Create experiment folder")

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    folder = os.path.join(
        REPORTS,
        "Experiment_{}".format(timestamp),
    )

    try:
        os.makedirs(folder, exist_ok=False)
        print("Created: {}".format(os.path.relpath(folder, HERE)))
        return folder

    except OSError as exc:
        print("ERROR: Could not create experiment folder: {}".format(exc))
        return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--yes", "-y", action="store_true")
    args = parser.parse_args()

    _hr("KoveerBridge - Safe Cleanup")
    print("Root: {}".format(HERE))

    # Fail closed: no cleanup if process status is uncertain.
    if not check_no_running():
        return 1

    if not args.yes:
        print("\nThe following actions will be performed:")
        print("- Remove telemetry and temporary files.")
        print("- Remove project __pycache__ folders.")
        print("- Reset MQL4/Files/active_assets.txt to [].")
        print("- Create Reports/Experiment_*/")

        print(
            "\nCSV, HST, HAR, history, logs, templates, "
            "Legacy and source files will NOT be touched."
        )

        answer = input("\nContinue? [y/N] ").strip().lower()

        if answer not in ("y", "yes"):
            print("Cancelled.")
            return 0

    clean_artifacts()

    if not reset_control_file():
        print("Cleanup incomplete: control file was not reset.")
        return 1

    folder = new_experiment()

    if not folder:
        print("Cleanup completed, but experiment folder creation failed.")
        return 1

    _hr("Cleanup completed")
    print("Experiment: {}".format(os.path.relpath(folder, HERE)))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nCancelled.")
        sys.exit(2)

