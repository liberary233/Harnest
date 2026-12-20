#!/usr/bin/env python3
"""Harnest Local Hub CLI wrapper (delegates to `hub.cli`)."""

from __future__ import annotations

from hub.cli import main

if __name__ == "__main__":
    raise SystemExit(main(default_open_browser=False))
