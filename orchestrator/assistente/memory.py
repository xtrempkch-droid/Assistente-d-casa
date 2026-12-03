"""Fatos pessoais e da casa: armazenamento, busca FTS5 e comandos de voz.

Exemplos de comandos reconhecidos:
    "Guarda isso: o Wi-Fi é Casa-Silva"
    "Anota que o lixo sai na terça"
    "Lembra que a Ana faz aniversário em março"
    "Esquece o Wi-Fi"

A busca é feita por FTS5 e usada de forma pontual no prompt: fatos só entram
quando compartilham palavras relevantes com a pergunta. Isso evita que a
memória doméstica inteira consuma contexto e confunda modelos de 3B.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .db import Database, agora_epoch
from .text_utils import normalizar, remover_acentos, tokenizar

LOG = logging.getLogger("assistente.memoria")

CATEGORIAS = ("geral", "casa", "pessoa", "rotina", "preferencia", "dispositivo")


@dataclass
class ComandoMemoria:
    acao: str          # "guardar" | "esquecer"
    conteudo: str
    categoria: str = "geral"


_RE_GUARDAR = re.compile(
    r"^\s*(?:por favor,?\s*)?(?:guarda|guarde|anota|anote|memoriza|memorize|"
    r"registra|registre|salva|salve)\s+(?:isso|isto|aí|ai)?\s*[:\-]?\s*"
    r"(?:que\s+)?(?P<conteudo>.+?)\s*$",
    re.I,
)
_RE_LEMBRA = re.compile(
    r"^\s*(?:por favor,?\s*)?(?:lembra|lembre|lembra-te)\s+que\s+(?P<conteudo>.+?)\s*$",
    re.I,
)
_RE_ESQUECER = re.compile(
    r"^\s*(?:por favor,?\s*)?(?:esquece|esqueça|esqueca|apaga|apague|remove|remova)\s+"
    r"(?:que\s+|o\s+|a\s+|os\s+|as\s+|isso\s+|isto\s+)?(?P<conteudo>.+?)\s*$",
    re.I,
)


def detectar_comando(texto: str) -> Optional[ComandoMemoria]:
    """Reconhece comandos explícitos de memória (não frases interrogativas)."""
    if not texto or "?" in texto:
        return None
    limpo = texto.strip().strip(".!")
    for regex, acao in ((_RE_GUARDAR, "guardar"), (_RE_LEMBRA, "guardar"), (_RE_ESQUECER, "esquecer")):
        match = regex.match(limpo)
        if not match:
            continue
        conteudo = match.group("conteudo").strip().strip(".!")
        if len(conteudo) < 4:
            continue
        if acao == "guardar" and normalizar(conteudo) in (
            "isso", "isto", "que horas sao", "que dia e hoje",
        ):
            continue
        categoria = inferir_categoria(conteudo) if acao == "guardar" else "geral"
        return ComandoMemoria(acao=acao, conteudo=conteudo, categoria=categoria)
    return None


def inferir_categoria(texto: str) -> str:
    alvo = normalizar(texto)
    regras = (
        ("casa", ("wifi", "wi-fi", "senha", "luz", "porta", "casa", "garagem", "alarme", "lixo")),
        ("pessoa", ("aniversario", "filho", "filha", "esposa", "marido", "mae", "pai", "irmao", "irma", "ana", "familia")),
        ("rotina", ("toda", "todo", "segunda", "terca", "quarta", "quinta", "sexta", "sabado", "domingo", "coleta", "horario")),
        ("preferencia", ("prefiro", "gosto", "nao gosto", "odeio", "favorito", "favorita")),
        ("dispositivo", ("impressora", "roteador", "tv", "geladeira", "maquina", "aspirador")),
    )
    for categoria, palavras in regras:
        if any(p in alvo for p in palavras):
            return categoria
    return "geral"


class FactsStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    # -- escrita -----------------------------------------------------------
    def adicionar(
        self,
        texto: str,
        categoria: str = "geral",
        chave: Optional[str] = None,
        origem: Optional[str] = None,
    ) -> int:
        texto = re.sub(r"\s+", " ", (texto or "")).strip()
        if len(texto) < 4:
            raise ValueError("fato muito curto")
        if len(texto) > 600:
            texto = texto[:597].rstrip() + "…"
        categoria = categoria if categoria in CATEGORIAS else "geral"
        agora = agora_epoch()
        if chave:
            self.db.executar(
                """
                INSERT INTO fatos (chave, texto, categoria, origem, criado_em, atualizado_em)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(chave) DO UPDATE SET
                    texto = excluded.texto,
                    categoria = excluded.categoria,
                    origem = excluded.origem,
                    atualizado_em = excluded.atualizado_em
                """,
                (chave, texto, categoria, origem, agora, agora),
            )
            return int(
                self.db.escalar("SELECT id FROM fatos WHERE chave = ?", (chave,), 0) or 0
            )
        return self.db.executar(
            """
            INSERT INTO fatos (texto, categoria, origem, criado_em, atualizado_em)
            VALUES (?, ?, ?, ?, ?)
            """,
            (texto, categoria, origem, agora, agora),
        )

    def remover(self, identificador: Any) -> int:
        if isinstance(identificador, int) or str(identificador).isdigit():
            return self.db.executar_contagem("DELETE FROM fatos WHERE id = ?", (int(identificador),))
        return self.db.executar_contagem("DELETE FROM fatos WHERE chave = ?", (str(identificador),))

    def esquecer(self, termo: str) -> int:
        """Remove fatos cujo texto/chave contenha o termo (busca sem acento)."""
        alvo = normalizar(termo)
        if not alvo:
            return 0
        linhas = self.db.consultar("SELECT id, chave, texto FROM fatos")
        ids = [
            int(l["id"])
            for l in linhas
            if alvo in normalizar(l["texto"]) or (l["chave"] and alvo in normalizar(l["chave"]))
        ]
        if not ids:
            return 0
        self.db.executarmuitos("DELETE FROM fatos WHERE id = ?", [(i,) for i in ids])
        return len(ids)

    def marcar_uso(self, ids: List[int]) -> None:
        ids = [int(i) for i in ids if str(i).isdigit() or isinstance(i, int)]
        if not ids:
            return
        agora = agora_epoch()
        self.db.executarmuitos(
            "UPDATE fatos SET usos = usos + 1, ultimo_uso = ? WHERE id = ?",
            [(agora, i) for i in ids],
        )

    # -- leitura -----------------------------------------------------------
    def buscar(self, consulta: str, limite: int = 4) -> List[Dict[str, Any]]:
        tokens = tokenizar(consulta)
        limite = max(1, min(int(limite or 4), 20))
        if not tokens:
            return []
        expressao = " OR ".join("%s*" % t for t in tokens if re.fullmatch(r"[a-z0-9]+", t))
        if not expressao:
            return []
        try:
            linhas = self.db.consultar(
                """
                SELECT f.id, f.chave, f.texto, f.categoria, f.usos,
                       bm25(fatos_fts) AS score
                FROM fatos_fts
                JOIN fatos f ON f.id = fatos_fts.rowid
                WHERE fatos_fts MATCH ?
                ORDER BY score ASC, f.usos DESC, f.atualizado_em DESC
                LIMIT ?
                """,
                (expressao, limite),
            )
        except Exception as exc:  # FTS ausente/corrompido: fallback LIKE
            LOG.warning("busca FTS falhou (%s); usando LIKE", exc)
            return self._buscar_like(tokens, limite)

        resultado = []
        for linha in linhas:
            resultado.append(
                {
                    "id": int(linha["id"]),
                    "chave": linha["chave"],
                    "texto": linha["texto"],
                    "categoria": linha["categoria"],
                    "score": float(linha["score"]) if linha["score"] is not None else 0.0,
                }
            )
        return resultado

    def _buscar_like(self, tokens: List[str], limite: int) -> List[Dict[str, Any]]:
        linhas = self.db.consultar("SELECT id, chave, texto, categoria FROM fatos ORDER BY id DESC")
        achados = []
        for linha in linhas:
            alvo = normalizar(linha["texto"])
            if all(t in alvo for t in tokens[:2]):
                achados.append(
                    {
                        "id": int(linha["id"]),
                        "chave": linha["chave"],
                        "texto": linha["texto"],
                        "categoria": linha["categoria"],
                        "score": 0.0,
                    }
                )
            if len(achados) >= limite:
                break
        return achados

    def listar(self, limite: int = 50) -> List[Dict[str, Any]]:
        linhas = self.db.consultar(
            """
            SELECT id, chave, texto, categoria, usos, criado_em, atualizado_em
            FROM fatos ORDER BY atualizado_em DESC LIMIT ?
            """,
            (max(1, int(limite)),),
        )
        return [dict(l) for l in linhas]

    def contar(self) -> int:
        return int(self.db.escalar("SELECT COUNT(*) FROM fatos", (), 0) or 0)

    def formatar_para_prompt(self, fatos: List[Dict[str, Any]]) -> str:
        if not fatos:
            return ""
        itens = ["- (%s) %s" % (f["categoria"], f["texto"]) for f in fatos]
        return "Fatos conhecidos sobre a casa e as pessoas (use só se ajudar):\n" + "\n".join(itens)


def normalizar_fato(texto: str) -> str:
    """Chave canônica opcional para upsert de fatos (ex.: 'casa.wifi')."""
    base = remover_acentos(texto).lower()
    base = re.sub(r"[^a-z0-9]+", "-", base).strip("-")
    return base[:80]


__all__ = [
    "ComandoMemoria",
    "FactsStore",
    "detectar_comando",
    "inferir_categoria",
    "normalizar_fato",
    "CATEGORIAS",
]
