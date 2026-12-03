"""Servidor HTTP NDJSON para os terminais da casa.

Protocolo (simples de depurar com curl):
    POST /v1/ask           {"text","audio","terminal","conversation_id",...}
                           -> application/x-ndjson de eventos
    POST /v1/say           {"text","audio"} -> JSON com URLs de áudio
    GET  /v1/audio/<turno>/<seq>.wav
    GET  /v1/health        (aberto, para monitoração)
    GET  /v1/stats
    GET/POST/DELETE /v1/facts[/<id>]

Eventos do /v1/ask:
    start, meta, search, sentence, audio, warning, ping, error, done

O áudio de rede é servido do diretório do turno (hardlink quando possível),
com retenção curta e validação de caminho para impedir path traversal.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import queue
import re
import shutil
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from . import __version__
from .app import Aplicacao
from .audio import normalizar_modo
from .queueing import Trabalho

LOG = logging.getLogger("assistente.servidor")

_RE_TURNO = re.compile(r"^[0-9a-f]{16,64}$")
_RE_ARQUIVO = re.compile(r"^\d{1,4}\.wav$")


@dataclass
class _TurnoInfo:
    diretorio: Path
    criado_em: float
    bytes: int = 0


class Turnos:
    """Diretórios efêmeros de áudio por turno (servidos por HTTP)."""

    def __init__(
        self,
        raiz: Path,
        retencao_s: int = 3600,
        max_bytes: int = 64 * 1024 * 1024,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.raiz = Path(raiz)
        self.retencao_s = max(60, int(retencao_s))
        self.max_bytes = max(1024 * 1024, int(max_bytes))
        self.log = logger or LOG
        self._lock = threading.Lock()
        self._turnos: Dict[str, _TurnoInfo] = {}
        self._ultima_limpeza = 0.0
        self.raiz.mkdir(parents=True, exist_ok=True)

    def registrar(self, turno: str, seq: int, caminho: Path) -> Optional[str]:
        if not _RE_TURNO.match(turno or ""):
            return None
        try:
            tamanho = caminho.stat().st_size
        except OSError:
            return None
        with self._lock:
            info = self._turnos.get(turno)
            if info is None:
                diretorio = self.raiz / turno
                diretorio.mkdir(parents=True, exist_ok=True)
                info = _TurnoInfo(diretorio=diretorio, criado_em=time.monotonic())
                self._turnos[turno] = info
            if info.bytes + tamanho > self.max_bytes:
                self.log.warning("turno %s excedeu o limite de áudio", turno)
                return None
            nome = "%04d.wav" % (int(seq) % 10000)
            destino = info.diretorio / nome
            try:
                if destino.exists():
                    destino.unlink()
                os.link(str(caminho), str(destino))
            except OSError:
                try:
                    shutil.copyfile(str(caminho), str(destino))
                except OSError as exc:
                    self.log.warning("não foi possível publicar áudio: %s", exc)
                    return None
            info.bytes += tamanho
            self._talvez_limpar()
        return "/v1/audio/%s/%s" % (turno, nome)

    def caminho(self, turno: str, nome: str) -> Optional[Path]:
        if not _RE_TURNO.match(turno or "") or not _RE_ARQUIVO.match(nome or ""):
            return None
        with self._lock:
            info = self._turnos.get(turno)
        if info is None:
            return None
        caminho = info.diretorio / nome
        try:
            if caminho.parent.resolve() != info.diretorio.resolve():
                return None
            return caminho if caminho.is_file() else None
        except OSError:
            return None

    def _talvez_limpar(self) -> None:
        agora = time.monotonic()
        if agora - self._ultima_limpeza < 60:
            return
        self._ultima_limpeza = agora
        limite = agora - self.retencao_s
        expirados = [
            turno for turno, info in self._turnos.items() if info.criado_em < limite
        ]
        for turno in expirados:
            info = self._turnos.pop(turno, None)
            if info is not None:
                shutil.rmtree(str(info.diretorio), ignore_errors=True)

    def limpar(self) -> None:
        with self._lock:
            infos = list(self._turnos.values())
            self._turnos.clear()
        for info in infos:
            shutil.rmtree(str(info.diretorio), ignore_errors=True)


class ServidorAssistente(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        endereco: Any,
        app: Aplicacao,
        turnos: Turnos,
        token: str = "",
    ) -> None:
        self.app = app
        self.turnos = turnos
        self.token = (token or "").strip()
        self.iniciado_em = time.monotonic()
        self._llama_ok: Optional[bool] = None
        self._llama_em = 0.0
        self._llama_lock = threading.Lock()
        super().__init__(endereco, HandlerHTTP)

    def llama_saudavel(self) -> bool:
        with self._llama_lock:
            agora = time.monotonic()
            if self._llama_ok is None or agora - self._llama_em > 5:
                self._llama_ok = self.app.llm.saude()
                self._llama_em = agora
            return bool(self._llama_ok)


class HandlerHTTP(BaseHTTPRequestHandler):
    server: ServidorAssistente
    server_version = "AssistenteDeCasa/" + __version__
    protocol_version = "HTTP/1.1"

    # -- utilidades --------------------------------------------------------
    def log_message(self, formato: str, *args: Any) -> None:
        LOG.debug("%s - %s", self.address_string(), formato % args)

    def _autorizado(self) -> bool:
        if not self.server.token:
            return True
        cabecalho = self.headers.get("Authorization", "")
        token = ""
        if cabecalho.lower().startswith("bearer "):
            token = cabecalho[7:].strip()
        if not token:
            token = self.headers.get("X-Auth-Token", "").strip()
        return bool(token) and hmac.compare_digest(token, self.server.token)

    def _exigir_auth(self) -> bool:
        if self._autorizado():
            return True
        self._responder(401, {"error": "token ausente ou inválido"})
        return False

    def _responder(self, status: int, obj: Any, tipo: str = "application/json") -> None:
        corpo = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", tipo + "; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            self.wfile.write(corpo)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _ler_json(self) -> Optional[Dict[str, Any]]:
        try:
            tamanho = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            tamanho = 0
        if tamanho <= 0 or tamanho > 65536:
            self._responder(400, {"error": "corpo JSON ausente ou grande demais"})
            return None
        try:
            dados = json.loads(self.rfile.read(tamanho).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._responder(400, {"error": "JSON inválido"})
            return None
        if not isinstance(dados, dict):
            self._responder(400, {"error": "JSON deve ser um objeto"})
            return None
        return dados

    def _novo_trabalho(self, dados: Dict[str, Any], tipo: str) -> Optional[Trabalho]:
        texto = str(dados.get("text") or dados.get("texto") or "").strip()
        if not texto:
            self._responder(400, {"error": "campo 'text' obrigatório"})
            return None
        limite = self.server.app.cfg.get_int("prompt.max_caracteres_pergunta", 1200)
        if len(texto) > limite * 2:
            self._responder(413, {"error": "texto longo demais"})
            return None
        audio = normalizar_modo(
            str(dados.get("audio") or ""),
            str(self.server.app.cfg.get("audio.modo_padrao", "local")),
        )
        opcoes = {
            "stream_tokens": bool(dados.get("stream_tokens", False)),
            "no_cache": bool(dados.get("no_cache", False)),
            "sem_busca": bool(dados.get("sem_busca", False)),
            "aguardar_audio": False,
        }
        return Trabalho(
            tipo=tipo,
            texto=texto,
            terminal=str(dados.get("terminal") or "terminal")[:48],
            modo_audio=audio,
            conversa_id=str(dados.get("conversation_id") or "").strip() or None,
            opcoes=opcoes,
        )

    # -- GET ---------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 - contrato HTTP
        caminho = urlsplit(self.path).path
        if caminho == "/v1/health":
            self._responder(
                200,
                {
                    "status": "ok" if self.server.llama_saudavel() else "degraded",
                    "version": __version__,
                    "uptime_s": int(time.monotonic() - self.server.iniciado_em),
                    "llama": self.server.llama_saudavel(),
                    "queue": self.server.app.fila.estatisticas(),
                },
            )
            return
        if not self._exigir_auth():
            return
        if caminho == "/v1/stats":
            self._responder(200, self.server.app.estatisticas())
            return
        if caminho.startswith("/v1/audio/"):
            partes = caminho.strip("/").split("/")
            if len(partes) != 4:
                self._responder(404, {"error": "áudio não encontrado"})
                return
            arquivo = self.server.turnos.caminho(partes[2], partes[3])
            if arquivo is None:
                self._responder(404, {"error": "áudio não encontrado"})
                return
            try:
                dados = arquivo.read_bytes()
            except OSError:
                self._responder(404, {"error": "áudio não encontrado"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(dados)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(dados)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if caminho == "/v1/facts":
            fatos = self.server.app.fatos.listar(100)
            self._responder(200, {"facts": fatos, "count": len(fatos)})
            return
        if caminho == "/":
            self._responder(
                200,
                {
                    "name": "Assistente de Casa",
                    "version": __version__,
                    "endpoints": ["/v1/health", "/v1/ask", "/v1/say", "/v1/stats", "/v1/facts"],
                },
            )
            return
        self._responder(404, {"error": "rota não encontrada"})

    # -- POST --------------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        if not self._exigir_auth():
            return
        caminho = urlsplit(self.path).path
        if caminho == "/v1/ask":
            dados = self._ler_json()
            if dados is None:
                return
            trabalho = self._novo_trabalho(dados, "ask")
            if trabalho is None:
                return
            if not self.server.app.fila.enviar(trabalho):
                self._responder(
                    503,
                    {"error": "fila cheia; tente de novo em instantes", "retry_after_s": 5},
                )
                return
            self._stream_ndjson(trabalho)
            return
        if caminho == "/v1/say":
            dados = self._ler_json()
            if dados is None:
                return
            trabalho = self._novo_trabalho(dados, "say")
            if trabalho is None:
                return
            if not self.server.app.fila.enviar(trabalho):
                self._responder(503, {"error": "fila cheia"})
                return
            self._resposta_sincrona(trabalho)
            return
        if caminho == "/v1/facts":
            dados = self._ler_json()
            if dados is None:
                return
            texto = str(dados.get("texto") or dados.get("text") or "").strip()
            if len(texto) < 4:
                self._responder(400, {"error": "texto do fato muito curto"})
                return
            try:
                fato_id = self.server.app.fatos.adicionar(
                    texto,
                    categoria=str(dados.get("categoria") or "geral"),
                    chave=str(dados.get("chave") or "") or None,
                    origem=str(dados.get("origem") or "http"),
                )
            except ValueError as exc:
                self._responder(400, {"error": str(exc)})
                return
            self._responder(201, {"id": fato_id})
            return
        self._responder(404, {"error": "rota não encontrada"})

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._exigir_auth():
            return
        caminho = urlsplit(self.path).path
        if caminho.startswith("/v1/facts/"):
            identificador = caminho.rsplit("/", 1)[-1]
            removidos = self.server.app.fatos.remover(identificador)
            if removidos:
                self._responder(200, {"removed": removidos})
            else:
                self._responder(404, {"error": "fato não encontrado"})
            return
        if caminho == "/v1/cache":
            removidos = self.server.app.cache.limpar()
            self._responder(200, {"removed": removidos})
            return
        self._responder(404, {"error": "rota não encontrada"})

    # -- streaming ---------------------------------------------------------
    def _stream_ndjson(self, trabalho: Trabalho) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        limite = self.server.app.cfg.get_float("servidor.timeout_requisicao_s", 180.0)
        inicio = time.monotonic()
        try:
            while True:
                if time.monotonic() - inicio > limite:
                    trabalho.cancelado.set()
                    self._escrever({"event": "error", "message": "timeout no servidor", "fatal": True})
                    break
                try:
                    evento = trabalho.eventos.get(timeout=5.0)
                except queue.Empty:
                    if trabalho.cancelado.is_set():
                        break
                    self._escrever(
                        {"event": "ping", "ts": int(time.time())}
                    )
                    continue
                self._escrever(evento)
                if evento.get("event") in ("done", "error"):
                    break
        except (BrokenPipeError, ConnectionResetError):
            LOG.info("cliente desconectou durante o turno %s", trabalho.id)
            trabalho.cancelado.set()
        except Exception as exc:  # noqa: BLE001 - não deixa thread presa
            LOG.warning("erro no streaming do turno %s: %s", trabalho.id, exc)
            trabalho.cancelado.set()
        finally:
            trabalho.cancelado.set()
            self.close_connection = True

    def _resposta_sincrona(self, trabalho: Trabalho) -> None:
        audios: List[Dict[str, Any]] = []
        sentencas: List[str] = []
        erro = None
        concluido = False
        limite = time.monotonic() + self.server.app.cfg.get_float(
            "servidor.timeout_requisicao_s", 180.0
        )
        while time.monotonic() < limite:
            try:
                evento = trabalho.eventos.get(timeout=5.0)
            except queue.Empty:
                continue
            tipo = evento.get("event")
            if tipo == "sentence":
                sentencas.append(str(evento.get("text") or ""))
            elif tipo == "audio":
                audios.append(
                    {
                        "seq": evento.get("seq"),
                        "duration_ms": evento.get("duration_ms"),
                        "url": evento.get("url"),
                        "engine": evento.get("engine"),
                    }
                )
            elif tipo == "done":
                concluido = True
                break
            elif tipo == "error":
                erro = evento.get("message") or "erro"
                break
        if erro:
            self._responder(500, {"error": erro})
            return
        if not concluido:
            trabalho.cancelado.set()
            self._responder(504, {"error": "timeout no servidor"})
            return
        self._responder(
            200,
            {"sentences": sentencas, "audios": audios, "audio_mode": trabalho.modo_audio},
        )

    def _escrever(self, evento: Dict[str, Any]) -> None:
        linha = json.dumps(evento, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        self.wfile.write(linha)
        self.wfile.flush()


def construir_turnos(cfg: Any, logger: Optional[logging.Logger] = None) -> Turnos:
    raiz = Path(str(cfg.audio_dir)) / "turnos"
    return Turnos(
        raiz,
        retencao_s=cfg.get_int("servidor.retencao_turnos_s", 3600),
        max_bytes=cfg.get_int("servidor.max_audio_mb_por_turno", 64) * 1024 * 1024,
        logger=logger,
    )
