#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Single source of truth for project and MT4 data paths."""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class ProjectPaths:
    project_dir: str
    base_dir: str
    files_dir: str
    history_root: str
    templates_dir: str
    server_name: str
    use_mt4: bool
    terminal_dir: str


def resolve_project_paths(script_file: str) -> ProjectPaths:
    """Resolve consistent Files/HST/template paths for every project service.

    Priority:
      1. Explicit MT4_TERMINAL_DIR (real terminal root).
      2. Script located directly inside MQL4 (sibling MQL4/Files).
      3. Project contains MQL4/Files.
      4. Project-root Files (Termux/standalone layout).
      5. Create/use project-root Files as the safe standalone default.

    KOVEER_FILES_DIR can explicitly override the shared CSV/control directory.
    """
    project_dir = os.path.dirname(os.path.abspath(script_file))
    server_name = os.environ.get("MT4_SERVER_NAME", "MetaQuotes-Demo").strip() or "MetaQuotes-Demo"
    terminal_dir = os.environ.get("MT4_TERMINAL_DIR", "").strip()
    files_override = os.environ.get("KOVEER_FILES_DIR", "").strip()

    if terminal_dir and os.path.isdir(terminal_dir):
        base_dir = os.path.abspath(terminal_dir)
        files_dir = os.path.join(base_dir, "MQL4", "Files")
        use_mt4 = True
    elif os.path.basename(project_dir).upper() == "MQL4":
        base_dir = os.path.dirname(project_dir)
        files_dir = os.path.join(project_dir, "Files")
        use_mt4 = os.path.isdir(files_dir)
    elif os.path.isdir(os.path.join(project_dir, "MQL4", "Files")):
        base_dir = project_dir
        files_dir = os.path.join(base_dir, "MQL4", "Files")
        use_mt4 = True
    elif os.path.isdir(os.path.join(project_dir, "Files")):
        base_dir = project_dir
        files_dir = os.path.join(project_dir, "Files")
        use_mt4 = False
    else:
        base_dir = project_dir
        files_dir = os.path.join(project_dir, "Files")
        use_mt4 = False

    if files_override:
        files_dir = os.path.abspath(files_override)

    return ProjectPaths(
        project_dir=project_dir,
        base_dir=base_dir,
        files_dir=files_dir,
        history_root=os.path.join(base_dir, "history"),
        templates_dir=os.path.join(base_dir, "MQL4", "Templates"),
        server_name=server_name,
        use_mt4=use_mt4,
        terminal_dir=terminal_dir,
    )
