"""Gatilhos contextuais: frases curtas que mascaram a latência real.

Regras (AGENTS.md):
  * só disparam quando há espera real (busca web, pergunta longa ou reasoning);
  * cooldown por categoria + cooldown global;
  * rodízio sem repetição (histórico em SQLite);
  * clima/hora/datas são contextuais e de baixa prioridade; a frase genérica
    de espera é o último recurso.

Nada aqui bloqueia o pipeline: o pipeline roda este motor em uma thread e
interrompe assim que a primeira frase real do LLM chega.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from datetime import datetime
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from .config import Config, JsonFile
from .db import Database
from .relogio import data_extenso, evento_do_dia, faixa_do_dia
from .weather import WeatherClient

LOG = logging.getLogger("assistente.gatilhos")


class _Seguro(dict):
    """format_map tolerante: placeholder desconhecido vira string vazia."""

    def __missing__(self, chave: str) -> str:
        return ""


@dataclass
class ContextoGatilho:
    pergunta: str
    busca_web: bool = False
    reasoning: bool = False
    espera_estimada_s: float = 0.0
    pergunta_longa: bool = False


@dataclass
class Gatilho:
    categoria: str
    frase: str
    origem: str = "generico"


class MotorGatilhos:
    def __init__(
        self,
        cfg: Config,
        db: Database,
        weather: WeatherClient,
        frases: JsonFile,
        datas: JsonFile,
        agora_fn: Callable[[], Any] = None,
        random_fn: Callable[[List[str]], str] = random.choice,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.weather = weather
        self.frases = frases
        self.datas = datas
        self._agora = agora_fn or datetime.now
        self._random = random_fn
        self._lock = threading.RLock()
        self._registros = 0

    # -- elegibilidade -----------------------------------------------------
    def habilitado(self) -> bool:
        return self.cfg.get_bool("gatilhos.habilitado", True)

    def elegivel(self, ctx: ContextoGatilho, usados_na_resposta: int = 0) -> bool:
        if not self.habilitado():
            return False
        maximo = self.cfg.get_int("gatilhos.max_por_resposta", 3)
        if usados_na_resposta >= maximo:
            return False
        if ctx.espera_estimada_s < self.cfg.get_float("gatilhos.espera_min_s", 0.35):
            return False
        if self.cfg.get_bool("gatilhos.requer_espera_real", True):
            limiar_longa = self.cfg.get_int("reasoning.min_caracteres", 180)
            espera_real = ctx.busca_web or ctx.reasoning or ctx.pergunta_longa or len(ctx.pergunta) >= limiar_longa
            if not espera_real:
                return False
        return True

    # -- seleção -----------------------------------------------------------
    def proximo(self, ctx: ContextoGatilho, usados_na_resposta: int = 0) -> Optional[Gatilho]:
        if not self.elegivel(ctx, usados_na_resposta):
            return None
        with self._lock:
            agora = time.time()
            if not self._cooldown_ok("_global", self.cfg.get_float("gatilhos.cooldown_global_s", 5.0), agora):
                return None

            agora_dt = self._agora()
            evento = evento_do_dia(agora_dt, self.datas.dados())
            candidatos: List[str] = []
            if evento:
                candidatos.append("datas")
            # Cache-only: a thread de gatilhos nunca faz HTTP (latência).
            if self.weather is not None and self.weather.descrever_em_cache() is not None:
                candidatos.append("clima")
            candidatos.extend(["hora", "espera"])

            for categoria in candidatos:
                gatilho = self._tentar(categoria, ctx, evento, agora_dt, agora)
                if gatilho is not None:
                    self._registrar(categoria, gatilho.frase, agora)
                    return gatilho
        return None

    def _secao(self, categoria: str) -> Dict[str, Any]:
        dados = self.frases.dados()
        secao = dados.get(categoria)
        return secao if isinstance(secao, dict) else {}

    def _tentar(
        self,
        categoria: str,
        ctx: ContextoGatilho,
        evento: Optional[Dict[str, Any]],
        agora_dt: Any,
        agora_ts: float,
    ) -> Optional[Gatilho]:
        secao = self._secao(categoria)
        if not secao:
            return None
        cooldown = float(secao.get("cooldown_s", 60))
        if not self._cooldown_ok(categoria, cooldown, agora_ts):
            return None

        placeholders = _Seguro(
            data=data_extenso(agora_dt),
            evento=(evento or {}).get("nome", ""),
            hora="%02d:%02d" % (agora_dt.hour, agora_dt.minute),
        )

        frases: List[str] = []
        origem = "generico"
        if categoria == "datas":
            if not evento:
                return None
            frases.extend(evento.get("frases") or [])
            frases.extend(secao.get("frases") or [])
            origem = "data"
        elif categoria == "clima":
            info = self.weather.descrever_em_cache()
            if not info:
                return None
            placeholders.update(
                temperatura=str(info["temperatura"]),
                descricao=info["descricao"],
                cidade=info["cidade"],
                aparente=str(info.get("aparente") or info["temperatura"]),
            )
            frases.extend(secao.get("frases") or [])
            origem = "clima"
        elif categoria == "hora":
            faixas = secao.get("faixas") or {}
            bucket = faixa_do_dia(agora_dt, faixas)
            por_faixa = secao.get("frases") or {}
            if isinstance(por_faixa, dict):
                frases.extend(por_faixa.get(bucket) or [])
            origem = "hora"
        else:
            frases.extend(secao.get("frases") or [])

        frases = [str(f) for f in frases if str(f).strip()]
        if not frases:
            return None

        frase = self._escolher_sem_repetir(categoria, frases, int(secao.get("sem_repeticao", 6)))
        try:
            frase = frase.format_map(placeholders)
        except (KeyError, ValueError) as exc:
            LOG.warning("frase de gatilho inválida (%s): %s", categoria, exc)
            return None
        frase = " ".join(frase.split())
        if not frase:
            return None
        return Gatilho(categoria=categoria, frase=frase, origem=origem)

    def _escolher_sem_repetir(self, categoria: str, frases: List[str], janela: int) -> str:
        janela = max(1, min(janela, 50))
        recentes = self.db.consultar(
            """
            SELECT frase FROM gatilhos_uso
            WHERE categoria = ?
            ORDER BY usado_em DESC
            LIMIT ?
            """,
            (categoria, janela),
        )
        usadas = {str(l["frase"]) for l in recentes}
        disponiveis = [f for f in frases if f not in usadas]
        if not disponiveis:
            # Rodízio completo: pode repetir, mas não escolhe sempre a mesma.
            disponiveis = frases
        return self._random(disponiveis)

    # -- estado ------------------------------------------------------------
    def _cooldown_ok(self, categoria: str, cooldown_s: float, agora: float) -> bool:
        linha = self.db.consultar_um(
            "SELECT ultima_execucao FROM gatilhos_estado WHERE gatilho = ?",
            (categoria,),
        )
        if linha is None or linha["ultima_execucao"] is None:
            return True
        try:
            return (agora - float(linha["ultima_execucao"])) >= max(0.0, cooldown_s)
        except (TypeError, ValueError):
            return True

    def _registrar(self, categoria: str, frase: str, agora: float) -> None:
        self.db.executar(
            """
            INSERT INTO gatilhos_estado (gatilho, ultima_execucao, execucoes)
            VALUES (?, ?, 1)
            ON CONFLICT(gatilho) DO UPDATE SET
                ultima_execucao = excluded.ultima_execucao,
                execucoes = execucoes + 1
            """,
            (categoria, int(agora)),
        )
        self.db.executar(
            """
            INSERT INTO gatilhos_estado (gatilho, ultima_execucao, execucoes)
            VALUES ('_global', ?, 1)
            ON CONFLICT(gatilho) DO UPDATE SET
                ultima_execucao = excluded.ultima_execucao,
                execucoes = execucoes + 1
            """,
            (int(agora),),
        )
        self.db.executar(
            "INSERT INTO gatilhos_uso (categoria, frase, usado_em) VALUES (?, ?, ?)",
            (categoria, frase, int(agora)),
        )
        self._registros += 1
        if self._registros % 25 == 0:
            self.limpar_historico(dias=30)

    def limpar_historico(self, dias: int = 30) -> int:
        corte = int(time.time()) - max(1, dias) * 86400
        return self.db.executar_contagem(
            "DELETE FROM gatilhos_uso WHERE usado_em < ?", (corte,)
        )

    def ultima_execucao(self, categoria: str) -> Optional[int]:
        linha = self.db.consultar_um(
            "SELECT ultima_execucao FROM gatilhos_estado WHERE gatilho = ?",
            (categoria,),
        )
        if linha is None or linha["ultima_execucao"] is None:
            return None
        return int(linha["ultima_execucao"])

    def estatisticas(self) -> Dict[str, Any]:
        linhas = self.db.consultar(
            "SELECT gatilho, ultima_execucao, execucoes FROM gatilhos_estado ORDER BY gatilho"
        )
        return {
            "habilitado": self.habilitado(),
            "categorias": [dict(l) for l in linhas],
            "erro_frases": self.frases.ultimo_erro,
            "erro_datas": self.datas.ultimo_erro,
        }
