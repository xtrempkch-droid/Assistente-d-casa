"""Busca web sob demanda sem pip: SearXNG (JSON) com fallback DuckDuckGo HTML.

Estratégia:
  * só pesquisa quando a pergunta contém gatilhos de atualidade (config);
  * roda no núcleo 11, dentro do orquestrador, com timeout curto;
  * injeta no máximo 3 trechos e ~1200 caracteres no prompt;
  * qualquer falha (rede, bloqueio, HTML mudou) retorna lista vazia e a
    resposta segue sem busca — nunca derruba o atendimento.

SearXNG é o provedor recomendado: instância local/na rede, JSON estável e
sem scraping. DuckDuckGo HTML é o plano B para quem não tem SearXNG.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import List, Optional

from .config import Config
from .text_utils import normalizar, truncar

LOG = logging.getLogger("assistente.busca")


@dataclass
class ResultadoBusca:
    titulo: str
    url: str
    trecho: str = ""

    def dominio(self) -> str:
        try:
            return urllib.parse.urlparse(self.url).netloc.replace("www.", "")
        except ValueError:
            return ""


class _DDGParser(HTMLParser):
    """Extrator tolerante do HTML do DuckDuckGo (classes result__*)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.resultados: List[ResultadoBusca] = []
        self._atual: Optional[ResultadoBusca] = None
        self._captura: Optional[str] = None
        self._tags: List[str] = []
        self._profundidade = 0

    def handle_starttag(self, tag: str, attrs: List[tuple]) -> None:
        atributos = dict(attrs)
        classes = (atributos.get("class") or "").split()
        if tag == "a" and "result__a" in classes:
            self._fechar_atual()
            href = _limpar_url(atributos.get("href") or "")
            self._atual = ResultadoBusca(titulo="", url=href)
            self._captura = "titulo"
            self._tags.append(tag)
            return
        if self._atual is not None and any("result__snippet" in c for c in classes):
            self._captura = "trecho"
            self._profundidade = 1
            self._tags.append(tag)
            return
        if self._captura == "trecho" and self._tags and tag == self._tags[-1]:
            self._profundidade += 1
            self._tags.append(tag)
        elif self._captura == "titulo" and tag == "a":
            self._tags.append(tag)

    def handle_data(self, data: str) -> None:
        if self._atual is None or not self._captura:
            return
        if self._captura == "titulo":
            self._atual.titulo += data
        else:
            self._atual.trecho += data

    def handle_endtag(self, tag: str) -> None:
        if self._captura == "titulo" and tag == "a":
            self._captura = None
            if self._tags:
                self._tags.pop()
            return
        if self._captura == "trecho" and self._tags and tag == self._tags[-1]:
            self._profundidade -= 1
            self._tags.pop()
            if self._profundidade <= 0:
                self._captura = None
                self._profundidade = 0

    def _fechar_atual(self) -> None:
        if self._atual is None:
            return
        titulo = " ".join(self._atual.titulo.split())
        trecho = " ".join(self._atual.trecho.split())
        url = self._atual.url.strip()
        if titulo and url:
            self.resultados.append(ResultadoBusca(titulo=titulo, url=url, trecho=trecho))
        self._atual = None

    def close(self) -> None:
        super().close()
        self._fechar_atual()


def _limpar_url(href: str) -> str:
    href = (href or "").strip()
    if href.startswith("//"):
        href = "https:" + href
    try:
        partes = urllib.parse.urlparse(href)
    except ValueError:
        return href
    if "duckduckgo.com" in partes.netloc and partes.path.startswith("/l/"):
        consulta = urllib.parse.parse_qs(partes.query)
        alvo = (consulta.get("uddg") or [None])[0]
        if alvo:
            return urllib.parse.unquote(alvo)
    return href


def pergunta_sobre_clima(pergunta: str) -> bool:
    """Evita casar "quanto tempo leva" com clima; "tempo" exige contexto."""
    alvo = normalizar(pergunta)
    tokens = set(alvo.split())
    if tokens & {"clima", "chuva", "temperatura", "previsao", "graus", "chover", "chovendo"}:
        return True
    if "tempo" in tokens and tokens & {
        "esta", "estao", "faz", "vai", "como", "hoje", "agora", "la", "fora",
    }:
        return True
    return False


def precisa_busca(pergunta: str, cfg: Config) -> bool:
    if not cfg.get_bool("busca_web.habilitada", True):
        return False
    alvo = normalizar(pergunta)
    if not alvo:
        return False
    tokens = set(alvo.split())
    for gatilho in cfg.get("busca_web.gatilhos", []) or []:
        termo = normalizar(str(gatilho))
        if not termo:
            continue
        if " " in termo:
            if termo in alvo:
                return True
        elif termo in tokens:
            return True
    if re.search(r"\b20\d{2}\b", alvo):
        return True
    return False


class WebSearch:
    def __init__(self, cfg: Config, logger: Optional[logging.Logger] = None) -> None:
        self.cfg = cfg
        self.log = logger or LOG

    def buscar(self, consulta: str, limite: Optional[int] = None) -> List[ResultadoBusca]:
        if not self.cfg.get_bool("busca_web.habilitada", True):
            return []
        consulta = (consulta or "").strip()
        if not consulta:
            return []
        limite = max(1, min(int(limite or self.cfg.get_int("busca_web.max_resultados", 5)), 10))

        provedor = str(self.cfg.get("busca_web.provedor", "searxng")).lower()
        tentativas = []
        if provedor == "searxng":
            tentativas = [self._searxng, self._duckduckgo]
        elif provedor == "duckduckgo":
            tentativas = [self._duckduckgo, self._searxng]
        else:
            tentativas = [self._searxng, self._duckduckgo]

        for metodo in tentativas:
            try:
                resultados = metodo(consulta, limite)
            except Exception as exc:  # noqa: BLE001 - busca é best-effort
                self.log.warning("busca via %s falhou: %s", metodo.__name__, exc)
                continue
            if resultados:
                self.log.info("busca: %d resultados via %s", len(resultados), metodo.__name__)
                return self._deduplicar(resultados)[:limite]
        self.log.info("busca sem resultados para: %s", truncar(consulta, 80))
        return []

    # -- provedores --------------------------------------------------------
    def _searxng(self, consulta: str, limite: int) -> List[ResultadoBusca]:
        base = str(self.cfg.get("busca_web.searxng_url", "")).strip()
        if not base:
            return []
        url = base.rstrip("/") + "/search?" + urllib.parse.urlencode(
            {"q": consulta, "format": "json", "language": "pt-BR", "safesearch": "1"}
        )
        requisicao = urllib.request.Request(
            url,
            headers={
                "User-Agent": str(self.cfg.get("busca_web.user_agent", "AssistenteDeCasa/1.0")),
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(
            requisicao, timeout=self.cfg.get_float("busca_web.timeout_s", 6.0)
        ) as resposta:
            dados = json.loads(resposta.read().decode("utf-8", "replace"))
        resultados = []
        for item in (dados.get("results") or [])[:limite]:
            if not isinstance(item, dict):
                continue
            titulo = str(item.get("title") or "").strip()
            link = str(item.get("url") or "").strip()
            if not titulo or not link:
                continue
            resultados.append(
                ResultadoBusca(
                    titulo=titulo,
                    url=link,
                    trecho=" ".join(str(item.get("content") or "").split()),
                )
            )
        return resultados

    def _duckduckgo(self, consulta: str, limite: int) -> List[ResultadoBusca]:
        url = str(self.cfg.get("busca_web.ddg_url", "https://html.duckduckgo.com/html/"))
        corpo = urllib.parse.urlencode({"q": consulta, "kl": "br-pt"}).encode("utf-8")
        requisicao = urllib.request.Request(
            url,
            data=corpo,
            headers={
                "User-Agent": str(
                    self.cfg.get("busca_web.user_agent", "AssistenteDeCasa/1.0")
                ),
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "text/html",
                "Accept-Language": "pt-BR,pt;q=0.9",
            },
        )
        with urllib.request.urlopen(
            requisicao, timeout=self.cfg.get_float("busca_web.timeout_s", 6.0)
        ) as resposta:
            html = resposta.read().decode("utf-8", "replace")
        parser = _DDGParser()
        try:
            parser.feed(html)
            parser.close()
        except Exception as exc:  # HTML malformado não deve derrubar
            self.log.debug("parser DDG: %s", exc)
        return parser.resultados[:limite]

    @staticmethod
    def _deduplicar(resultados: List[ResultadoBusca]) -> List[ResultadoBusca]:
        vistos = set()
        unicos = []
        for resultado in resultados:
            chave = resultado.url.rstrip("/").lower()
            if chave in vistos:
                continue
            vistos.add(chave)
            unicos.append(resultado)
        return unicos

    # -- formatação --------------------------------------------------------
    def formatar_para_prompt(
        self,
        resultados: List[ResultadoBusca],
        max_itens: Optional[int] = None,
        max_chars: Optional[int] = None,
    ) -> str:
        if not resultados:
            return ""
        max_itens = int(max_itens or self.cfg.get_int("prompt.max_trechos_web", 3))
        max_chars = int(max_chars or self.cfg.get_int("prompt.orcamento_web_chars", 1200))
        linhas = []
        usados = 0
        for indice, resultado in enumerate(resultados[:max_itens], start=1):
            trecho = truncar(resultado.trecho, 380) if resultado.trecho else ""
            dominio = resultado.dominio() or "fonte"
            linha = "%d. %s (%s): %s" % (indice, resultado.titulo, dominio, trecho)
            if usados + len(linha) > max_chars and linhas:
                break
            linhas.append(linha)
            usados += len(linha)
        if not linhas:
            return ""
        return (
            "Trechos de busca web (podem estar desatualizados ou incompletos; "
            "use apenas o que responder à pergunta e diga quando não houver dados):\n"
            + "\n".join(linhas)
        )
