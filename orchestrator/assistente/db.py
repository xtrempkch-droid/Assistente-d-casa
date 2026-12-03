"""Acesso ao SQLite persistente (/memoria/db/memoria.db).

Por que uma conexão por thread?
    sqlite3.Connection não é segura entre threads. O servidor HTTP usa uma
    thread por conexão e o orquestrador tem workers de TTS/gatilhos; cada
    thread recebe sua própria conexão, sempre com WAL, busy_timeout e
    foreign_keys ligados. Escritas são curtas e serializadas pelo WAL.

Por que FTS5?
    A busca de fatos precisa ignorar acentos e ordem das palavras. FTS5 com
    unicode61 remove_diacritics=2 resolve isso sem dependências externas.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Union

from .config import Config

CaminhoDB = Union[str, Path]


class DatabaseError(RuntimeError):
    """Falha de banco com contexto legível."""


def agora_epoch() -> int:
    return int(time.time())


class Database:
    """Fachada fina e thread-safe sobre sqlite3."""

    def __init__(self, caminho: CaminhoDB, timeout: float = 5.0) -> None:
        self.caminho = Path(caminho)
        self.timeout = float(timeout)
        self._local = threading.local()
        self._lock = threading.Lock()
        self._conexoes: List[sqlite3.Connection] = []

    # -- conexão -----------------------------------------------------------
    def conexao(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn

        self.caminho.parent.mkdir(parents=True, exist_ok=True)
        try:
            conn = sqlite3.connect(
                str(self.caminho),
                timeout=self.timeout,
                isolation_level="DEFERRED",
            )
        except sqlite3.Error as exc:
            raise DatabaseError("não foi possível abrir %s: %s" % (self.caminho, exc))

        conn.row_factory = sqlite3.Row
        for pragma in (
            "PRAGMA journal_mode=WAL",
            "PRAGMA synchronous=NORMAL",
            "PRAGMA busy_timeout=5000",
            "PRAGMA foreign_keys=ON",
            "PRAGMA temp_store=MEMORY",
            "PRAGMA wal_autocheckpoint=1000",
            "PRAGMA journal_size_limit=67108864",
        ):
            try:
                conn.execute(pragma)
            except sqlite3.Error as exc:
                conn.close()
                raise DatabaseError("falha em %s: %s" % (pragma, exc))

        self._local.conn = conn
        with self._lock:
            self._conexoes.append(conn)
        return conn

    def fechar(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            finally:
                self._local.conn = None
                with self._lock:
                    if conn in self._conexoes:
                        self._conexoes.remove(conn)

    def fechar_todas(self) -> None:
        with self._lock:
            conexoes = list(self._conexoes)
            self._conexoes.clear()
        for conn in conexoes:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        self._local.conn = None

    # -- schema ------------------------------------------------------------
    @staticmethod
    def fts5_disponivel() -> bool:
        try:
            teste = sqlite3.connect(":memory:")
            try:
                teste.execute("CREATE VIRTUAL TABLE _probe USING fts5(x)")
                return True
            finally:
                teste.close()
        except sqlite3.Error:
            return False

    def aplicar_schema(self, schema_path: CaminhoDB) -> Dict[str, Any]:
        caminho = Path(schema_path)
        try:
            sql = caminho.read_text(encoding="utf-8")
        except OSError as exc:
            raise DatabaseError("schema ilegível em %s: %s" % (caminho, exc))

        conn = self.conexao()
        try:
            conn.executescript(sql)
        except sqlite3.Error as exc:
            raise DatabaseError("erro ao aplicar schema %s: %s" % (caminho, exc))

        fts = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='fatos_fts'"
        ).fetchone()
        if fts is None:
            raise DatabaseError(
                "FTS5 não criado; verifique se o SQLite do sistema tem FTS5 "
                "(python3 -c \"import sqlite3; sqlite3.connect(':memory:').execute('CREATE VIRTUAL TABLE t USING fts5(x)')\")"
            )

        self._reconstruir_fts_uma_vez(conn)
        try:
            conn.execute("PRAGMA optimize")
        except sqlite3.Error:
            pass
        conn.commit()

        versao = conn.execute(
            "SELECT valor FROM schema_meta WHERE chave='versao'"
        ).fetchone()
        return {"schema": str(caminho), "versao": versao["valor"] if versao else None}

    @staticmethod
    def _reconstruir_fts_uma_vez(conn: sqlite3.Connection) -> None:
        """Reconstrói o índice externo apenas na primeira execução.

        O FTS5 com content='fatos' não indexa linhas gravadas antes da criação
        dos triggers. A flag em schema_meta evita reconstruir a cada boot.
        """
        linha = conn.execute(
            "SELECT valor FROM schema_meta WHERE chave='fts_rebuild'"
        ).fetchone()
        if linha is None:
            conn.execute("INSERT INTO schema_meta (chave, valor) VALUES ('fts_rebuild','0')")
            linha = {"valor": "0"}
        if str(linha["valor"]) != "0":
            return
        conn.execute("INSERT INTO fatos_fts (fatos_fts) VALUES ('rebuild')")
        conn.execute("UPDATE schema_meta SET valor='1' WHERE chave='fts_rebuild'")
        conn.commit()

    @classmethod
    def abrir_configurado(cls, cfg: Config) -> "Database":
        db = cls(cfg.db_path)
        db.aplicar_schema(cfg.resolver_schema())
        return db

    # -- consultas ---------------------------------------------------------
    def executar(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Executa DML e devolve lastrowid (0 quando não aplicável)."""
        conn = self.conexao()
        try:
            cur = conn.execute(sql, tuple(params))
            conn.commit()
            return int(cur.lastrowid or 0)
        except sqlite3.Error as exc:
            conn.rollback()
            raise DatabaseError("erro SQL: %s | %s" % (exc, sql.splitlines()[0][:120]))

    def executar_contagem(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Executa DML e devolve o número de linhas afetadas (DELETE/UPDATE)."""
        conn = self.conexao()
        try:
            cur = conn.execute(sql, tuple(params))
            conn.commit()
            return int(cur.rowcount or 0)
        except sqlite3.Error as exc:
            conn.rollback()
            raise DatabaseError("erro SQL: %s | %s" % (exc, sql.splitlines()[0][:120]))

    def executarmuitos(self, sql: str, linhas: Iterable[Sequence[Any]]) -> int:
        conn = self.conexao()
        try:
            cur = conn.executemany(sql, [tuple(l) for l in linhas])
            conn.commit()
            return int(cur.rowcount or 0)
        except sqlite3.Error as exc:
            conn.rollback()
            raise DatabaseError("erro SQL em lote: %s" % exc)

    def consultar(self, sql: str, params: Sequence[Any] = ()) -> List[sqlite3.Row]:
        try:
            return list(self.conexao().execute(sql, tuple(params)).fetchall())
        except sqlite3.Error as exc:
            raise DatabaseError("erro de consulta: %s" % exc)

    def consultar_um(self, sql: str, params: Sequence[Any] = ()) -> Optional[sqlite3.Row]:
        try:
            return self.conexao().execute(sql, tuple(params)).fetchone()
        except sqlite3.Error as exc:
            raise DatabaseError("erro de consulta: %s" % exc)

    def escalar(self, sql: str, params: Sequence[Any] = (), padrao: Any = None) -> Any:
        linha = self.consultar_um(sql, params)
        if linha is None:
            return padrao
        return linha[0]

    # -- manutenção --------------------------------------------------------
    def estatisticas(self, integridade: bool = False) -> Dict[str, Any]:
        dados: Dict[str, Any] = {"caminho": str(self.caminho)}
        for tabela in (
            "fatos",
            "cache_respostas",
            "audios",
            "conversas",
            "mensagens",
            "gatilhos_uso",
            "metricas",
        ):
            try:
                dados[tabela] = int(
                    self.escalar("SELECT COUNT(*) FROM %s" % tabela, (), 0) or 0
                )
            except DatabaseError:
                dados[tabela] = None
        total = 0
        for sufixo in ("", "-wal", "-shm"):
            try:
                total += os.path.getsize(str(self.caminho) + sufixo)
            except OSError:
                pass
        dados["bytes"] = total
        dados["fts5"] = self.fts5_disponivel()
        if integridade:
            try:
                dados["integrity"] = str(self.escalar("PRAGMA quick_check", (), "?"))
            except DatabaseError:
                dados["integrity"] = "erro"
        return dados

    def otimizar(self) -> None:
        try:
            self.conexao().execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.conexao().execute("PRAGMA optimize")
            self.conexao().commit()
        except sqlite3.Error:
            pass
