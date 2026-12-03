"""Saída de áudio dupla: ALSA local (aplay) e rede (arquivos para o terminal).

Sem PulseAudio/PipeWire: o orquestrador chama `aplay -D <device>` e mantém
uma fila própria, ordenada, para não encavalar frases. A fila também serve de
"barge-in": quando um novo turno começa, o áudio antigo é interrompido e a
fila é drenada (configurável).

Modos por requisição:
    local    -> toca na placa da casa;
    network  -> copia/registra o WAV no turno e devolve URL para o terminal;
    both     -> as duas coisas;
    none     -> só texto (bancada/depuração; não sintetiza).

O player local roda em uma thread própria. O servidor HTTP nunca espera a
reprodução terminar, exceto a CLI `ask --audio local`, que aguarda para o
usuário ouvir antes do prompt voltar.
"""

from __future__ import annotations

import logging
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Optional

from .config import Config

LOG = logging.getLogger("assistente.audio")
MODOS = ("local", "network", "both", "none")


def normalizar_modo(modo: Optional[str], padrao: str = "local") -> str:
    valor = (modo or padrao or "local").strip().lower()
    if valor in ("net", "rede", "remoto", "remote"):
        valor = "network"
    if valor in ("alsa", "auto-falante", "alto-falante"):
        valor = "local"
    if valor not in MODOS:
        LOG.warning("modo de áudio desconhecido (%s); usando %s", modo, padrao)
        valor = padrao if padrao in MODOS else "local"
    return valor


class FilaAudioLocal:
    """Fila ordenada de reprodução ALSA em uma única thread."""

    def __init__(self, cfg: Config, logger: Optional[logging.Logger] = None) -> None:
        self.cfg = cfg
        self.log = logger or LOG
        self.dispositivo = str(cfg.get("audio.alsa_device", "default"))
        self.aplay = str(cfg.get("audio.aplay", "") or shutil.which("aplay") or "")
        self.maxsize = max(1, cfg.get_int("audio.fila_max", 8))
        self.timeout = cfg.get_float("audio.aplay_timeout_s", 60.0)
        self._fila: "queue.Queue[Optional[tuple]]" = queue.Queue(maxsize=self.maxsize)
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._ocupado = False
        self._geracao = 0
        self._fechar = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._disponivel = bool(self.aplay and Path(self.aplay).exists())
        if not self._disponivel:
            self.log.error("aplay não encontrado (%s); áudio local desabilitado", self.aplay or "?")
        else:
            self._thread = threading.Thread(target=self._loop, name="audio-local", daemon=True)
            self._thread.start()
            self.log.info("saída ALSA: %s (dispositivo %s)", self.aplay, self.dispositivo)

    @property
    def disponivel(self) -> bool:
        return self._disponivel

    def enfileirar(self, caminho: Path) -> bool:
        if not self._disponivel or self._fechar.is_set():
            return False
        with self._lock:
            geracao = self._geracao
        try:
            self._fila.put_nowait((geracao, Path(caminho)))
            return True
        except queue.Full:
            self.log.warning("fila de áudio cheia; descartando %s", caminho)
            return False

    def _loop(self) -> None:
        while not self._fechar.is_set():
            try:
                item = self._fila.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            geracao, caminho = item
            with self._lock:
                if geracao != self._geracao:
                    continue
            with self._lock:
                self._ocupado = True
            try:
                self._tocar(caminho)
            finally:
                with self._lock:
                    self._ocupado = False

    def _tocar(self, caminho: Path) -> bool:
        if not caminho.is_file():
            self.log.warning("arquivo de áudio ausente: %s", caminho)
            return False
        comando = [self.aplay, "-q", "-D", self.dispositivo, str(caminho)]
        try:
            processo = subprocess.Popen(
                comando, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except OSError as exc:
            self.log.error("falha ao executar aplay: %s", exc)
            return False
        with self._lock:
            self._proc = processo
        try:
            processo.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            self.log.warning("aplay excedeu %.0fs; encerrando", self.timeout)
            processo.terminate()
            try:
                processo.wait(timeout=2)
            except subprocess.TimeoutExpired:
                processo.kill()
        finally:
            with self._lock:
                self._proc = None
        return True

    def parar_tudo(self) -> None:
        """Barge-in: invalida a fila atual e interrompe a frase em curso."""
        with self._lock:
            self._geracao += 1
            processo = self._proc
        while True:
            try:
                self._fila.get_nowait()
            except queue.Empty:
                break
        if processo is not None and processo.poll() is None:
            try:
                processo.terminate()
                processo.wait(timeout=1.5)
            except Exception:
                try:
                    processo.kill()
                except Exception:
                    pass

    def aguardar(self, timeout: float = 30.0) -> bool:
        limite = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < limite:
            with self._lock:
                proc = self._proc
                ocupado = self._ocupado
            if self._fila.empty() and proc is None and not ocupado:
                return True
            time.sleep(0.05)
        return False

    def fechar(self) -> None:
        self._fechar.set()
        self.parar_tudo()
        try:
            self._fila.put_nowait(None)
        except queue.Full:
            pass
        if self._thread is not None:
            self._thread.join(timeout=3)


class DespachanteAudio:
    """Decide entre ALSA local, rede ou ambos por turno."""

    def __init__(self, cfg: Config, logger: Optional[logging.Logger] = None) -> None:
        self.cfg = cfg
        self.log = logger or LOG
        self._local: Optional[FilaAudioLocal] = None
        self._lock = threading.Lock()
        self._registrar: Optional[Callable[[str, int, Path], Optional[str]]] = None

    def configurar_registrador(
        self, registrar: Callable[[str, int, Path], Optional[str]]
    ) -> None:
        """Callable(turno, seq, caminho) -> URL pública (servidor HTTP)."""
        self._registrar = registrar

    def _fila_local(self) -> FilaAudioLocal:
        with self._lock:
            if self._local is None:
                self._local = FilaAudioLocal(self.cfg, self.log)
            return self._local

    @property
    def local_disponivel(self) -> bool:
        return self._fila_local().disponivel

    def iniciar_turno(self, modo: str) -> str:
        modo = normalizar_modo(modo, str(self.cfg.get("audio.modo_padrao", "local")))
        if modo in ("local", "both") and self.cfg.get_bool("audio.barge_in", True):
            self._fila_local().parar_tudo()
        return modo

    def entregar(self, caminho: Path, turno: str, seq: int, modo: str) -> Optional[str]:
        modo = normalizar_modo(modo, str(self.cfg.get("audio.modo_padrao", "local")))
        url: Optional[str] = None
        if modo in ("local", "both"):
            self._fila_local().enfileirar(caminho)
        if modo in ("network", "both"):
            if self._registrar is None:
                self.log.warning("modo network sem registrador HTTP; áudio não será servido")
            else:
                try:
                    url = self._registrar(turno, seq, caminho)
                except Exception as exc:  # noqa: BLE001 - não derruba o turno
                    self.log.error("falha ao registrar áudio de rede: %s", exc)
        return url

    def aguardar_local(self, timeout: float = 30.0) -> bool:
        return self._fila_local().aguardar(timeout)

    def estatisticas(self) -> Dict[str, object]:
        fila = self._fila_local()
        return {
            "local_disponivel": fila.disponivel,
            "dispositivo": fila.dispositivo,
            "fila_pendente": fila._fila.qsize(),  # noqa: SLF001 - diagnóstico interno
            "modo_padrao": self.cfg.get("audio.modo_padrao", "local"),
        }

    def fechar(self) -> None:
        if self._local is not None:
            self._local.fechar()
