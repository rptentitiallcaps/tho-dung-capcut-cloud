#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Portable entry point cho capcut-cloud-mcp (Antigravity IDE & Claude Desktop)."""
import sys
from pathlib import Path

MCP_DIR = Path(__file__).resolve().parent
CLOUD_ROOT = MCP_DIR.parent
for p in (str(MCP_DIR), str(CLOUD_ROOT / "client_engine")):
    if p not in sys.path:
        sys.path.insert(0, p)

from server import run_stdio_server

if __name__ == "__main__":
    raise SystemExit(run_stdio_server())
