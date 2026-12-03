"""Testes do orquestrador (somente stdlib/unittest).

Executar na raiz do repositório:
    cd orchestrator && python3 -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
if str(RAIZ) not in sys.path:
    sys.path.insert(0, str(RAIZ))
