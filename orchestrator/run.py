#!/usr/bin/env python3
"""Launcher de bancada: `python3 orchestrator/run.py <comando>`.

Em produção o systemd chama `python3 -m assistente.main` com PYTHONPATH já
definido. Este arquivo existe para que a árvore do repositório funcione sem
instalar nada e sem variáveis de ambiente.
"""

from __future__ import annotations

import os
import sys

RAIZ = os.path.dirname(os.path.abspath(__file__))
if RAIZ not in sys.path:
    sys.path.insert(0, RAIZ)

from assistente.main import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
