"""Cache de respostas com TTL em /memoria/db/memoria.db.

Duas classes:
  * estavel  - conhecimento geral, TTL longo (padrão 7 dias);
  * temporal - clima, notícias, preços, resultados, TTL curto (padrão 30 min).

A chave inclui o modelo ativo e a versão do prompt: trocar o .gguf invalida
automaticamente respostas geradas pelo modelo anterior, sem precisar limpar
o banco na mão.
"""

from __future__ import annotations

import hashlib
import logging
import time
from typing import Any, Callable, Dict, Optional

from .config import Config
from .db import Database
from .text_utils import normalizar

LOG = logging.getLogger("assistente.cache")


def assinatura_do_modelo(cfg: Config) -> str:
    """Identidade grosseira do modelo ativo (nome do .gguf ou config)."""
    ativo = cfg.models_dir / "ativo.gguf"
    try:
        alvo = ativo.resolve(strict=True)
        nome = alvo.name
    except (OSError, RuntimeError):
        nome = str(cfg.get("llama.modelo", "local"))
    return "%s|prompt-v1" % nome


class ResponseCache:
    def __init__(
        self,
        db: Database,
        cfg: Config,
        relogio: Callable[[], float] = time.time,
    ) -> None:
        self.db = db
        self.cfg = cfg
        self._relogio = relogio
        self.assinatura = assinatura_do_modelo(cfg)

    def chave(self, pergunta: str, assinatura: Optional[str] = None) -> str:
        # Lê o symlink /models/ativo.gguf a cada operação: uma troca de modelo
        # em produção passa a invalidar o cache sem reiniciar o orquestrador.
        assinatura = assinatura or assinatura_do_modelo(self.cfg)
        base = "%s|%s" % (normalizar(pergunta), assinatura)
        return hashlib.sha256(base.encode("utf-8")).hexdigest()

    def _ttl(self, classe: str) -> int:
        if classe == "temporal":
            return self.cfg.get_int("cache.ttl_temporal_s", 1800)
        return self.cfg.get_int("cache.ttl_estavel_s", 604800)

    def obter(self, pergunta: str, assinatura: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if not self.cfg.get_bool("cache.habilitado", True):
            return None
        chave = self.chave(pergunta, assinatura)
        agora = int(self._relogio())
        linha = self.db.consultar_um(
            """
            SELECT chave, pergunta, resposta, classe, criado_em, expira_em, hits
            FROM cache_respostas
            WHERE chave = ?
              AND (expira_em IS NULL OR expira_em > ?)
            """,
            (chave, agora),
        )
        if linha is None:
            return None
        self.db.executar(
            "UPDATE cache_respostas SET hits = hits + 1, ultimo_acesso = ? WHERE chave = ?",
            (agora, chave),
        )
        LOG.info("cache HIT (%s): %s", linha["classe"], pergunta[:60])
        return {
            "resposta": linha["resposta"],
            "classe": linha["classe"],
            "criado_em": linha["criado_em"],
            "hits": int(linha["hits"]) + 1,
        }

    def guardar(
        self,
        pergunta: str,
        resposta: str,
        classe: str = "estavel",
        assinatura: Optional[str] = None,
        ttl_s: Optional[int] = None,
    ) -> bool:
        if not self.cfg.get_bool("cache.habilitado", True):
            return False
        resposta = (resposta or "").strip()
        if len(resposta) < 2:
            return False
        if classe not in ("estavel", "temporal"):
            classe = "estavel"
        ttl = self._ttl(classe) if ttl_s is None else int(ttl_s)
        agora = int(self._relogio())
        expira = agora + ttl if ttl > 0 else None
        chave = self.chave(pergunta, assinatura)
        self.db.executar(
            """
            INSERT INTO cache_respostas
                (chave, pergunta, resposta, classe, criado_em, expira_em, hits, ultimo_acesso)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            ON CONFLICT(chave) DO UPDATE SET
                pergunta = excluded.pergunta,
                resposta = excluded.resposta,
                classe = excluded.classe,
                criado_em = excluded.criado_em,
                expira_em = excluded.expira_em
            """,
            (chave, pergunta, resposta, classe, agora, expira, agora),
        )
        self.podar()
        return True

    def limpar_expirados(self) -> int:
        agora = int(self._relogio())
        return self.db.executar_contagem(
            "DELETE FROM cache_respostas WHERE expira_em IS NOT NULL AND expira_em <= ?",
            (agora,),
        )

    def limpar(self) -> int:
        return self.db.executar_contagem("DELETE FROM cache_respostas")

    def podar(self) -> int:
        maximo = self.cfg.get_int("cache.max_entradas", 5000)
        if maximo <= 0:
            return 0
        total = int(self.db.escalar("SELECT COUNT(*) FROM cache_respostas", (), 0) or 0)
        if total <= maximo:
            return 0
        excesso = total - maximo
        removidos = self.db.executar_contagem(
            """
            DELETE FROM cache_respostas WHERE chave IN (
                SELECT chave FROM cache_respostas
                ORDER BY COALESCE(ultimo_acesso, criado_em) ASC
                LIMIT ?
            )
            """,
            (excesso,),
        )
        LOG.info("cache podado: %d entradas antigas removidas", removidos)
        return removidos

    def estatisticas(self) -> Dict[str, Any]:
        agora = int(self._relogio())
        linha = self.db.consultar_um(
            """
            SELECT COUNT(*) AS total,
                   SUM(hits) AS hits,
                   SUM(CASE WHEN expira_em IS NOT NULL AND expira_em <= ? THEN 1 ELSE 0 END) AS expirados
            FROM cache_respostas
            """,
            (agora,),
        )
        return {
            "total": int(linha["total"] or 0) if linha else 0,
            "hits": int(linha["hits"] or 0) if linha else 0,
            "expirados": int(linha["expirados"] or 0) if linha else 0,
            "assinatura": assinatura_do_modelo(self.cfg),
        }

    @staticmethod
    def classe_para(usou_busca: bool, pergunta: str) -> str:
        """Heurística conservadora: busca web => temporal."""
        if usou_busca:
            return "temporal"
        termos_temporais = (
            "hoje", "agora", "ontem", "amanha", "noticia", "cotacao", "preco",
            "clima", "tempo", "previsao", "noticia", "noticias", "placar",
            "resultado", "ultima", "ultimo",
        )
        alvo = normalizar(pergunta)
        if any(t in alvo for t in termos_temporais):
            return "temporal"
        return "estavel"


def rascunho_de_cache(cfg: Config) -> Optional[ResponseCache]:
    """Utilitário para CLI: cache sem abrir o banco (retorna None se falhar)."""
    try:
        db = Database(cfg.db_path)
        db.aplicar_schema(cfg.resolver_schema())
        return ResponseCache(db, cfg)
    except Exception as exc:  # noqa: BLE001 - CLI não deve explodir
        LOG.error("cache indisponível: %s", exc)
        return None


__all__ = ["ResponseCache", "assinatura_do_modelo"]
