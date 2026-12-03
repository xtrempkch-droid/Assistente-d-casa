"""Carregamento de configuração e de documentos JSON editáveis.

Decisões:
  * Um único config.json (copiado para /memoria/config) evita dezenas de
    arquivos e permite edição a quente. `frases.json` e `datas.json` são
    separados porque o usuário os edita com frequência e sem reiniciar.
  * ASSISTENTE_MEMORIA permite rodar a bancada/testes apontando para um
    diretório temporário sem tocar em /memoria. Todos os caminhos derivados
    são rebaseados de uma vez.
  * Nada de variáveis de ambiente para cada parâmetro: só o caminho do
    config e a raiz de memória (as duas coisas que mudam entre bancada e
    produção).
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

LOG = logging.getLogger("assistente.config")

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = Path("/memoria/config/config.json")


class ConfigError(RuntimeError):
    """Configuração ausente, ilegível ou inválida."""


def _candidatos(caminho: Optional[str]) -> List[Path]:
    if caminho:
        return [Path(caminho).expanduser()]
    env = os.environ.get("ASSISTENTE_CONFIG")
    if env:
        return [Path(env).expanduser()]
    return [DEFAULT_CONFIG_PATH, REPO_ROOT / "config" / "config.json"]


def _ler_json(caminho: Path) -> Dict[str, Any]:
    try:
        texto = caminho.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError("arquivo não encontrado: %s" % caminho)
    except OSError as exc:
        raise ConfigError("não foi possível ler %s: %s" % (caminho, exc))
    try:
        dados = json.loads(texto)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            "JSON inválido em %s (linha %d, coluna %d): %s"
            % (caminho, exc.lineno, exc.colno, exc.msg)
        )
    if not isinstance(dados, dict):
        raise ConfigError("a raiz de %s deve ser um objeto JSON" % caminho)
    return dados


class Config:
    """Acesso somente-leitura ao config.json, com recarga opcional."""

    def __init__(
        self,
        dados: Dict[str, Any],
        fonte: Optional[Path] = None,
        memoria_override: Optional[str] = None,
    ) -> None:
        if not isinstance(dados, dict):
            raise ConfigError("configuração deve ser um objeto")
        self._dados: Dict[str, Any] = copy.deepcopy(dados)
        self.fonte: Optional[Path] = Path(fonte) if fonte else None
        self._lock = threading.RLock()
        self._mtime_ns: Optional[int] = self._stat_fonte()

        override = memoria_override if memoria_override is not None else os.environ.get(
            "ASSISTENTE_MEMORIA"
        )
        self.memoria_override: Optional[str] = override or None
        if self.memoria_override:
            self._rebasing(Path(self.memoria_override).expanduser())

    # -- carga -------------------------------------------------------------
    @classmethod
    def load(cls, caminho: Optional[str] = None) -> "Config":
        erros = []
        for candidato in _candidatos(caminho):
            if candidato.is_file():
                LOG.debug("config carregada de %s", candidato)
                return cls(_ler_json(candidato), candidato)
            erros.append(str(candidato))
        raise ConfigError(
            "config.json não encontrado. Procurei em: %s. "
            "Use --config, ASSISTENTE_CONFIG ou /memoria/config/config.json."
            % ", ".join(erros)
        )

    def _stat_fonte(self) -> Optional[int]:
        if not self.fonte:
            return None
        try:
            return self.fonte.stat().st_mtime_ns
        except OSError:
            return None

    def recarregar(self) -> "Config":
        """Recarrega o arquivo; mantém o override de memória da bancada."""
        if not self.fonte:
            raise ConfigError("config sem arquivo de origem; recarga impossível")
        novo = Config.load(str(self.fonte))
        with self._lock:
            self._dados = novo._dados
            self._mtime_ns = self._stat_fonte()
            if self.memoria_override:
                self._rebasing(Path(self.memoria_override))
        LOG.info("configuração recarregada de %s", self.fonte)
        return self

    def recarregar_se_mudou(self) -> bool:
        atual = self._stat_fonte()
        if atual is None or atual == self._mtime_ns:
            return False
        try:
            self.recarregar()
            return True
        except ConfigError as exc:
            # Mantém a configuração anterior: um JSON no meio da edição não
            # deve derrubar o assistente.
            LOG.error("recarga ignorada: %s", exc)
            self._mtime_ns = atual
            return False

    def _rebasing(self, raiz: Path) -> None:
        caminhos = self._dados.setdefault("caminhos", {})
        caminhos["memoria"] = str(raiz)
        caminhos["db"] = str(raiz / "db" / "memoria.db")
        caminhos["config"] = str(raiz / "config")
        caminhos["audio"] = str(raiz / "audio")
        caminhos["cache"] = str(raiz / "cache")
        caminhos["logs"] = str(raiz / "log")
        caminhos["tmp"] = str(raiz / "tmp")
        schema = Path(str(caminhos.get("schema", "/opt/assistente/db/schema.sql")))
        if not schema.is_file() and (REPO_ROOT / "db" / "schema.sql").is_file():
            caminhos["schema"] = str(REPO_ROOT / "db" / "schema.sql")
        gatilhos = self._dados.setdefault("gatilhos", {})
        gatilhos["arquivo_frases"] = str(raiz / "config" / "frases.json")
        gatilhos["arquivo_datas"] = str(raiz / "config" / "datas.json")
        logging_cfg = self._dados.setdefault("logging", {})
        logging_cfg["arquivo"] = str(raiz / "log" / "assistente.log")
        LOG.debug("caminhos rebaseados para %s", raiz)

    # -- acesso ------------------------------------------------------------
    @property
    def dados(self) -> Dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._dados)

    def secao(self, nome: str) -> Dict[str, Any]:
        with self._lock:
            valor = self._dados.get(nome, {})
            return copy.deepcopy(valor) if isinstance(valor, dict) else {}

    def get(self, chave: str, padrao: Any = None) -> Any:
        with self._lock:
            atual: Any = self._dados
            for parte in chave.split("."):
                if not isinstance(atual, dict) or parte not in atual:
                    return padrao
                atual = atual[parte]
            return copy.deepcopy(atual)

    def get_int(self, chave: str, padrao: int = 0) -> int:
        try:
            return int(self.get(chave, padrao))
        except (TypeError, ValueError):
            LOG.warning("config %s não é inteiro; usando %s", chave, padrao)
            return padrao

    def get_float(self, chave: str, padrao: float = 0.0) -> float:
        try:
            return float(self.get(chave, padrao))
        except (TypeError, ValueError):
            LOG.warning("config %s não é número; usando %s", chave, padrao)
            return padrao

    def get_bool(self, chave: str, padrao: bool = False) -> bool:
        valor = self.get(chave, padrao)
        if isinstance(valor, bool):
            return valor
        if isinstance(valor, (int, float)):
            return bool(valor)
        if isinstance(valor, str):
            return valor.strip().lower() in ("1", "true", "sim", "yes", "on")
        return padrao

    # -- caminhos ----------------------------------------------------------
    @property
    def memoria(self) -> Path:
        return Path(str(self.get("caminhos.memoria", "/memoria")))

    @property
    def db_path(self) -> Path:
        return Path(str(self.get("caminhos.db", str(self.memoria / "db" / "memoria.db"))))

    @property
    def config_dir(self) -> Path:
        return Path(str(self.get("caminhos.config", str(self.memoria / "config"))))

    @property
    def audio_dir(self) -> Path:
        return Path(str(self.get("caminhos.audio", str(self.memoria / "audio"))))

    @property
    def cache_dir(self) -> Path:
        return Path(str(self.get("caminhos.cache", str(self.memoria / "cache"))))

    @property
    def log_dir(self) -> Path:
        return Path(str(self.get("caminhos.logs", str(self.memoria / "log"))))

    @property
    def tmp_dir(self) -> Path:
        return Path(str(self.get("caminhos.tmp", str(self.memoria / "tmp"))))

    @property
    def models_dir(self) -> Path:
        return Path(str(self.get("caminhos.modelos", "/models")))

    def resolver_schema(self) -> Path:
        """schema.sql: config > instalação > repositório (para a bancada)."""
        candidatos: Iterable[Path] = [
            Path(str(self.get("caminhos.schema", ""))),
            Path("/opt/assistente/db/schema.sql"),
            REPO_ROOT / "db" / "schema.sql",
        ]
        for candidato in candidatos:
            if str(candidato) and candidato.is_file():
                return candidato
        raise ConfigError(
            "db/schema.sql não encontrado; procurei em %s"
            % ", ".join(str(c) for c in candidatos if str(c))
        )

    def diretorios_necessarios(self) -> List[Path]:
        return [
            self.memoria,
            self.db_path.parent,
            self.config_dir,
            self.audio_dir,
            self.cache_dir,
            self.log_dir,
            self.tmp_dir,
        ]

    def garantir_diretorios(self) -> None:
        for caminho in self.diretorios_necessarios():
            try:
                caminho.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ConfigError("não foi possível criar %s: %s" % (caminho, exc))

    def descricao_segura(self) -> Dict[str, Any]:
        """Resumo para logs, sem token/segredos."""
        servidor = self.secao("servidor")
        return {
            "fonte": str(self.fonte) if self.fonte else None,
            "memoria": str(self.memoria),
            "db": str(self.db_path),
            "servidor": {
                "host": servidor.get("host"),
                "port": servidor.get("port"),
                "token_definido": bool(str(servidor.get("token", "")).strip()),
            },
            "llama": self.get("llama.base_url"),
            "audio_padrao": self.get("audio.modo_padrao"),
        }


class JsonFile:
    """JSON editável a quente (frases.json, datas.json).

    Recarrega quando o mtime muda. Se o arquivo ficar inválido durante a
    edição, mantém a última versão boa e expõe `ultimo_erro` para diagnóstico.
    """

    def __init__(self, caminho: Path, padrao: Optional[Dict[str, Any]] = None) -> None:
        self.caminho = Path(caminho)
        self._padrao: Dict[str, Any] = copy.deepcopy(padrao or {})
        self._dados: Dict[str, Any] = copy.deepcopy(self._padrao)
        self._mtime_ns: Optional[int] = None
        self._lock = threading.RLock()
        self.ultimo_erro: Optional[str] = None
        self.recarregar()

    def recarregar(self) -> None:
        with self._lock:
            try:
                stat = self.caminho.stat()
            except OSError:
                if self._mtime_ns is not None:
                    LOG.warning("%s desapareceu; mantendo última versão", self.caminho)
                self._mtime_ns = None
                return
            if self._mtime_ns == stat.st_mtime_ns:
                return
            try:
                dados = json.loads(self.caminho.read_text(encoding="utf-8"))
                if not isinstance(dados, dict):
                    raise ValueError("raiz deve ser objeto JSON")
                self._dados = dados
                self._mtime_ns = stat.st_mtime_ns
                self.ultimo_erro = None
                LOG.info("%s recarregado", self.caminho)
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                self.ultimo_erro = str(exc)
                self._mtime_ns = stat.st_mtime_ns
                LOG.error("erro em %s (mantendo versão anterior): %s", self.caminho, exc)

    def dados(self) -> Dict[str, Any]:
        self.recarregar()
        with self._lock:
            return copy.deepcopy(self._dados)

    def get(self, chave: str, padrao: Any = None) -> Any:
        atual: Any = self.dados()
        for parte in chave.split("."):
            if not isinstance(atual, dict) or parte not in atual:
                return padrao
            atual = atual[parte]
        return copy.deepcopy(atual)
