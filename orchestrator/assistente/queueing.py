"""Fila FIFO de requisições: um único worker para toda a casa.

Por quê?
    Dois terminais não podem disputar os núcleos 8-10 do TTS nem a janela de
    contexto do llama.cpp ao mesmo tempo. A fila garante atendimento FIFO e
    transforma concorrência em espera previsível. Requisições além do limite
    recebem 503 na hora, em vez de acumular latência invisível.

O worker é único; quem quiser paralelismo de verdade (busca web, TTS) o faz
dentro do pipeline com threads curtas e bounded queues.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional

LOG = logging.getLogger("assistente.fila")


@dataclass
class Trabalho:
    tipo: str                     # "ask" | "say"
    texto: str
    terminal: str = "desconhecido"
    modo_audio: str = "local"
    conversa_id: Optional[str] = None
    opcoes: Dict[str, Any] = field(default_factory=dict)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    eventos: "queue.Queue[Dict[str, Any]]" = field(default_factory=lambda: queue.Queue(maxsize=128))
    cancelado: threading.Event = field(default_factory=threading.Event)
    criado_em: float = field(default_factory=time.monotonic)
    iniciado_em: Optional[float] = None

    def emitir(self, evento: Dict[str, Any]) -> bool:
        """Entrega um evento ao HTTP sem bloquear para sempre."""
        if self.cancelado.is_set():
            return False
        try:
            self.eventos.put(evento, timeout=10.0)
            return True
        except queue.Full:
            LOG.warning("cliente lento: evento descartado (%s)", evento.get("event"))
            return False


class FilaRequisicoes:
    def __init__(
        self,
        processador: Callable[[Trabalho], None],
        maxsize: int = 8,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.processador = processador
        self.maxsize = max(1, int(maxsize))
        self.log = logger or LOG
        self._fila: "queue.Queue[Optional[Trabalho]]" = queue.Queue(maxsize=self.maxsize)
        self._parar = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._em_andamento = 0
        self._processados = 0
        self._erros = 0

    def iniciar(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="fila-requisicoes", daemon=True)
        self._thread.start()
        self.log.info("fila de requisições iniciada (limite %d)", self.maxsize)

    def enviar(self, trabalho: Trabalho) -> bool:
        if self._parar.is_set():
            return False
        try:
            self._fila.put_nowait(trabalho)
            return True
        except queue.Full:
            return False

    def _loop(self) -> None:
        while not self._parar.is_set():
            try:
                trabalho = self._fila.get(timeout=0.5)
            except queue.Empty:
                continue
            if trabalho is None:
                self._fila.task_done()
                break
            with self._lock:
                self._em_andamento = 1
            trabalho.iniciado_em = time.monotonic()
            try:
                self.processador(trabalho)
            except Exception as exc:  # noqa: BLE001 - worker nunca morre
                with self._lock:
                    self._erros += 1
                self.log.exception("erro não tratado no turno %s: %s", trabalho.id, exc)
                trabalho.emitir(
                    {"event": "error", "message": "erro interno ao processar", "fatal": True}
                )
            finally:
                with self._lock:
                    self._em_andamento = 0
                    self._processados += 1
                self._fila.task_done()

    def estatisticas(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "na_fila": self._fila.qsize(),
                "limite": self.maxsize,
                "em_andamento": self._em_andamento,
                "processados": self._processados,
                "erros": self._erros,
            }

    def parar(self, timeout: float = 5.0) -> None:
        self._parar.set()
        try:
            self._fila.put_nowait(None)
        except queue.Full:
            pass
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None
