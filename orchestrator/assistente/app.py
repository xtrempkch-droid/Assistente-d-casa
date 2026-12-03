"""Composição da aplicação: um lugar só para montar as dependências.

Serve `serve`, `ask`, `doctor` e os subcomandos de memória/cache. Evita que
cada entrypoint invente sua própria ordem de inicialização (e esqueça WAL,
schema, FTS ou pruning).
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from .audio import DespachanteAudio
from .cache import ResponseCache
from .config import Config, JsonFile
from .db import Database
from .llm_client import ClienteLlama
from .memory import FactsStore
from .pipeline import PipelineAssistente
from .queueing import FilaRequisicoes
from .triggers import MotorGatilhos
from .tts import SintetizadorTTS
from .weather import WeatherClient
from .websearch import WebSearch

LOG = logging.getLogger("assistente.app")


class Aplicacao:
    def __init__(self, cfg: Config, logger: Optional[logging.Logger] = None) -> None:
        self.cfg = cfg
        self.log = logger or LOG
        cfg.garantir_diretorios()

        self.db = Database.abrir_configurado(cfg)
        self.cache = ResponseCache(self.db, cfg)
        self.fatos = FactsStore(self.db)
        self.weather = WeatherClient(cfg)
        self.busca = WebSearch(cfg)
        self.llm = ClienteLlama(cfg)
        self.tts = SintetizadorTTS(cfg, self.db)

        caminho_frases = Path(
            str(cfg.get("gatilhos.arquivo_frases", str(cfg.config_dir / "frases.json")))
        )
        caminho_datas = Path(
            str(cfg.get("gatilhos.arquivo_datas", str(cfg.config_dir / "datas.json")))
        )
        self.frases = JsonFile(caminho_frases, {})
        self.datas = JsonFile(caminho_datas, {})

        self.gatilhos = MotorGatilhos(cfg, self.db, self.weather, self.frases, self.datas)
        self.despachante = DespachanteAudio(cfg)
        self.pipeline = PipelineAssistente(
            cfg=cfg,
            db=self.db,
            cache=self.cache,
            fatos=self.fatos,
            weather=self.weather,
            busca=self.busca,
            llm=self.llm,
            tts=self.tts,
            gatilhos=self.gatilhos,
            despachante=self.despachante,
        )
        self.fila = FilaRequisicoes(
            self.pipeline.processar,
            maxsize=cfg.get_int("servidor.max_fila", 8),
        )
        self._parar_clima = threading.Event()
        self._thread_clima: Optional[threading.Thread] = None

    # -- aquecimento de clima ---------------------------------------------
    def iniciar_aquecimento(self) -> None:
        """Mantém o cache do Open-Meteo quente para o gatilho de clima.

        O gatilho nunca faz HTTP (para não chegar atrasado); sem este warmer,
        o cache só existiria depois de uma pergunta específica sobre clima.
        """
        if self._thread_clima is not None:
            return
        if not self.cfg.get_bool("clima.habilitado", True):
            return
        if not self.cfg.get_bool("clima.aquecer", True):
            return
        intervalo = max(60, self.cfg.get_int("clima.ttl_s", 900))

        def loop() -> None:
            while not self._parar_clima.is_set():
                try:
                    dados = self.weather.obter()
                    if dados:
                        self.log.info("clima aquecido: %s", self.weather.frase_curta())
                except Exception as exc:  # noqa: BLE001
                    self.log.warning("aquecimento de clima falhou: %s", exc)
                if self._parar_clima.wait(intervalo):
                    break

        self._thread_clima = threading.Thread(target=loop, name="clima-warmer", daemon=True)
        self._thread_clima.start()

    # -- manutenção --------------------------------------------------------
    def manutencao(self) -> None:
        """Pruning e checkpoint; roda no boot, não a cada requisição."""
        try:
            removidos = self.cache.limpar_expirados()
            if removidos:
                self.log.info("cache de respostas: %d expirados removidos", removidos)
        except Exception as exc:  # noqa: BLE001
            self.log.warning("limpeza de cache falhou: %s", exc)
        try:
            self.tts.limpar_cache()
        except Exception as exc:  # noqa: BLE001
            self.log.warning("limpeza de áudios falhou: %s", exc)
        try:
            self.db.otimizar()
        except Exception:
            pass

    def estatisticas(self) -> Dict[str, Any]:
        return {
            "fila": self.fila.estatisticas(),
            "cache": self.cache.estatisticas(),
            "tts": self.tts.estatisticas(),
            "gatilhos": self.gatilhos.estatisticas(),
            "audio": self.despachante.estatisticas(),
            "db": self.db.estatisticas(),
            "llm_ok": self.llm.saude(),
            "config": self.cfg.descricao_segura(),
        }

    def fechar(self) -> None:
        self._parar_clima.set()
        try:
            self.fila.parar()
        finally:
            try:
                self.despachante.fechar()
            finally:
                try:
                    self.db.otimizar()
                finally:
                    self.db.fechar_todas()
