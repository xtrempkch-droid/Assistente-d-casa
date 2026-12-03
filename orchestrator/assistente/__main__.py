"""Permite `python3 -m assistente` (equivalente a `-m assistente.main`)."""

from __future__ import annotations

import sys

from .main import main

if __name__ == "__main__":
    sys.exit(main())
