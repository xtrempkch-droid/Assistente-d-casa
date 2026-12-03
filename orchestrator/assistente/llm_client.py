"""Cliente streaming do llama.cpp (API OpenAI-compatible) com stdlib.

Usa `http.client` em vez de urllib porque precisamos ler o SSE linha a linha
com timeout de leitura controlado, sem bufferizar a resposta inteira.

Contrato assumido:
    POST /v1/chat/completions  {"stream": true, ...}
    resposta: text/event-stream, linhas "data: {...}" e "data: [DONE]"

O filtro de `<think>` NÃO fica aqui: o cliente entrega o `content` cru e o
pipeline aplica `FiltroThink`, mantendo o cliente testável e reutilizável.
"""

from __future__ import annotations

import http.client
import json
import logging
import socket
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterable, Iterator, List, Optional

from .config import Config
from .text_utils import truncar

LOG = logging.getLogger("assistente.llm")


class ErroLLM(RuntimeError):
    """Falha de conexão, HTTP ou protocolo do llama.cpp."""


class ClienteLlama:
    def __init__(self, cfg: Config, logger: Optional[logging.Logger] = None) -> None:
        self.cfg = cfg
        self.log = logger or LOG
        self.base_url = str(cfg.get("llama.base_url", "http://127.0.0.1:8080")).rstrip("/")
        self.modelo = str(cfg.get("llama.modelo", "local"))
        self.timeout_conexao = cfg.get_float("llama.conexao_timeout_s", 5.0)
        self.timeout_leitura = cfg.get_float("llama.leitura_timeout_s", 120.0)
        self._partes = urllib.parse.urlsplit(self.base_url)
        if self._partes.scheme not in ("http", "https"):
            raise ErroLLM("llama.base_url deve ser http(s): %s" % self.base_url)

    # -- saúde -------------------------------------------------------------
    def saude(self) -> bool:
        try:
            with urllib.request.urlopen(self.base_url + "/health", timeout=2.0) as resposta:
                return 200 <= int(resposta.status) < 300
        except Exception:
            return False

    def propriedades(self, timeout: float = 2.0) -> Optional[Dict[str, Any]]:
        try:
            with urllib.request.urlopen(self.base_url + "/props", timeout=timeout) as resposta:
                return json.loads(resposta.read().decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001 - diagnóstico opcional
            self.log.debug("/props indisponível: %s", exc)
            return None

    # -- requisição --------------------------------------------------------
    def _payload(
        self,
        mensagens: List[Dict[str, str]],
        max_tokens: Optional[int],
        temperatura: Optional[float],
        top_p: Optional[float],
        stop: Optional[Iterable[str]],
        extra: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": self.modelo,
            "messages": mensagens,
            "stream": True,
            "temperature": self.cfg.get_float("llama.temperatura", 0.4)
            if temperatura is None
            else float(temperatura),
            "top_p": self.cfg.get_float("llama.top_p", 0.9) if top_p is None else float(top_p),
            "top_k": self.cfg.get_int("llama.top_k", 40),
            "repeat_penalty": self.cfg.get_float("llama.repeat_penalty", 1.1),
            "max_tokens": int(max_tokens or self.cfg.get_int("llama.max_tokens", 320)),
            "cache_prompt": self.cfg.get_bool("llama.cache_prompt", True),
        }
        paradas = list(stop) if stop is not None else list(self.cfg.get("llama.stop", []) or [])
        if paradas:
            payload["stop"] = paradas
        extras = self.cfg.get("llama.payload_extra", {}) or {}
        if isinstance(extras, dict):
            for chave, valor in extras.items():
                payload.setdefault(chave, valor)
        if extra:
            for chave, valor in extra.items():
                # Nunca deixa um extra sobrescrever o essencial.
                if chave not in ("messages", "stream", "model"):
                    payload[chave] = valor
        return payload

    def conversar_stream(
        self,
        mensagens: List[Dict[str, str]],
        max_tokens: Optional[int] = None,
        temperatura: Optional[float] = None,
        top_p: Optional[float] = None,
        stop: Optional[Iterable[str]] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Iterator[str]:
        """Gera deltas de `content` conforme chegam do SSE."""
        if not mensagens:
            raise ErroLLM("lista de mensagens vazia")
        payload = self._payload(mensagens, max_tokens, temperatura, top_p, stop, extra)
        caminho = (self._partes.path.rstrip("/") + "/v1/chat/completions") or "/v1/chat/completions"
        corpo = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        cabecalhos = {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "text/event-stream",
            "Connection": "close",
        }

        host = self._partes.hostname or "127.0.0.1"
        porta = self._partes.port or (443 if self._partes.scheme == "https" else 80)
        classe = (
            http.client.HTTPSConnection
            if self._partes.scheme == "https"
            else http.client.HTTPConnection
        )
        conexao = classe(host, porta, timeout=self.timeout_conexao)
        try:
            conexao.connect()
            if conexao.sock is not None:
                conexao.sock.settimeout(self.timeout_leitura)
            conexao.request("POST", caminho, body=corpo, headers=cabecalhos)
            resposta = conexao.getresponse()
            if resposta.status != 200:
                detalhe = resposta.read(2000).decode("utf-8", "replace")
                raise ErroLLM(
                    "llama.cpp HTTP %d: %s" % (resposta.status, truncar(detalhe, 300))
                )
            yield from self._ler_sse(resposta)
        except ErroLLM:
            raise
        except (socket.timeout, TimeoutError):
            raise ErroLLM("timeout lendo o llama.cpp (%.1fs)" % self.timeout_leitura)
        except (OSError, http.client.HTTPException) as exc:
            raise ErroLLM("falha de conexão com llama.cpp: %s" % exc)
        finally:
            try:
                conexao.close()
            except Exception:
                pass

    def _ler_sse(self, resposta: http.client.HTTPResponse) -> Iterator[str]:
        """Parser SSE tolerante: junta múltiplas linhas `data:` por evento."""
        pendente: List[str] = []
        recebeu_done = False
        for linha_bruta in resposta:
            try:
                linha = linha_bruta.decode("utf-8", "replace").rstrip("\r\n")
            except UnicodeDecodeError:
                continue
            if not linha:
                if pendente:
                    texto = "\n".join(pendente)
                    pendente = []
                    if texto.strip() == "[DONE]":
                        recebeu_done = True
                        break
                    yield from self._extrair_content(texto)
                continue
            if linha.startswith(":"):
                continue
            if linha.startswith("data:"):
                pendente.append(linha[5:].lstrip())
                continue
            # "event:", "id:" e "retry:" não carregam conteúdo útil aqui.
        if pendente:
            texto = "\n".join(pendente)
            if texto.strip() == "[DONE]":
                recebeu_done = True
            else:
                yield from self._extrair_content(texto)
        if not recebeu_done:
            self.log.debug("stream encerrou sem [DONE]")

    def _extrair_content(self, texto: str) -> Iterator[str]:
        if not texto.strip():
            return
        try:
            evento = json.loads(texto)
        except json.JSONDecodeError:
            self.log.debug("SSE inválido (ignorado): %s", truncar(texto, 160))
            return
        if not isinstance(evento, dict):
            return
        if evento.get("error"):
            raise ErroLLM("llama.cpp retornou erro: %s" % truncar(str(evento["error"]), 300))
        escolhas = evento.get("choices") or []
        if not escolhas:
            return
        delta = escolhas[0].get("delta") or {}
        conteudo = delta.get("content")
        if isinstance(conteudo, str) and conteudo:
            yield conteudo

    def completar(self, mensagens: List[Dict[str, str]], **kwargs: Any) -> str:
        """Conveniência não-streaming para CLI/testes."""
        return "".join(self.conversar_stream(mensagens, **kwargs))
