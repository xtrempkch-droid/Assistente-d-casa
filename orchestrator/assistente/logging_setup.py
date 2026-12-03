"""Logging do assistente: stderr + arquivo rotativo em /memoria/log.

Em produção o serviço roda sem terminal; o stderr vai para o journald e o
arquivo fica no NVMe para consulta via SSH. Se o diretório não for gravável
(bancada), degrada para apenas stderr em vez de derrubar o processo.
"""

from __future__ import annotations

import logging
import logging.handlers
import sys
from typing import Optional

from .config import Config

FORMATO = "%(asctime)s %(levelname)-7s [%(name)s:%(threadName)s] %(message)s"


def configurar_logging(cfg: Optional[Config] = None, nivel: Optional[str] = None) -> logging.Logger:
    raiz = logging.getLogger("assistente")
    if getattr(raiz, "_configurado", False):
        return raiz

    texto_nivel = (nivel or (cfg.get("logging.nivel", "INFO") if cfg else "INFO")).upper()
    nivel_efetivo = getattr(logging, str(texto_nivel), logging.INFO)
    raiz.setLevel(nivel_efetivo)
    raiz.propagate = False

    formato = logging.Formatter(FORMATO)

    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(formato)
    raiz.addHandler(console)

    if cfg is not None:
        caminho = cfg.get(
            "logging.arquivo", str(cfg.log_dir / "assistente.log")
        )
        try:
            cfg.log_dir.mkdir(parents=True, exist_ok=True)
            arquivo = logging.handlers.RotatingFileHandler(
                str(caminho),
                maxBytes=cfg.get_int("logging.max_bytes", 5 * 1024 * 1024),
                backupCount=cfg.get_int("logging.backups", 3),
                encoding="utf-8",
            )
            arquivo.setFormatter(formato)
            raiz.addHandler(arquivo)
        except OSError as exc:
            raiz.warning("sem log em arquivo (%s): %s", caminho, exc)

    raiz._configurado = True  # type: ignore[attr-defined]
    raiz.debug("logging configurado (nível=%s)", texto_nivel)
    return raiz
