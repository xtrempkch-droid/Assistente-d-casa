"""CLI do Assistente de Casa (stdlib apenas).

Comandos:
    serve     sobe o servidor HTTP NDJSON (porta 8787 por padrão)
    ask       executa um turno local (texto + áudio local opcional)
    say       sintetiza um texto para WAV (bancada de TTS)
    initdb    aplica db/schema.sql em /memoria/db/memoria.db
    doctor    diagnóstico de bancada (CPU, ALSA, banco, modelo, TTS)
    facts     gerencia fatos pessoais/da casa
    cache     estatísticas/limpeza do cache de respostas
    version   imprime a versão
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, List, Optional

from . import __version__
from .app import Aplicacao
from .cache import ResponseCache
from .config import REPO_ROOT, Config, ConfigError
from .db import Database, DatabaseError
from .logging_setup import configurar_logging
from .queueing import Trabalho
from .server import ServidorAssistente, construir_turnos
from .tts import ErroTTS

LOG = logging.getLogger("assistente.main")


def _carregar(args: argparse.Namespace) -> Config:
    try:
        cfg = Config.load(getattr(args, "config", None))
    except ConfigError as exc:
        print("ERRO de configuração: %s" % exc, file=sys.stderr)
        raise SystemExit(2)
    configurar_logging(cfg)
    return cfg


# -----------------------------------------------------------------------------
# serve
# -----------------------------------------------------------------------------
def cmd_serve(args: argparse.Namespace) -> int:
    cfg = _carregar(args)
    cfg.garantir_diretorios()
    try:
        app = Aplicacao(cfg)
    except (ConfigError, DatabaseError) as exc:
        LOG.error("não foi possível inicializar: %s", exc)
        return 2

    app.manutencao()
    app.iniciar_aquecimento()
    turnos = construir_turnos(cfg)
    app.despachante.configurar_registrador(turnos.registrar)

    host = args.host or str(cfg.get("servidor.host", "0.0.0.0"))
    porta = int(args.port or cfg.get_int("servidor.port", 8787))
    token = str(cfg.get("servidor.token", "") or "")

    try:
        servidor = ServidorAssistente((host, porta), app, turnos, token)
    except OSError as exc:
        LOG.error("não foi possível abrir %s:%d: %s", host, porta, exc)
        app.fechar()
        return 2

    app.fila.iniciar()
    cpus: List[int] = []
    try:
        cpus = sorted(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        pass
    modelo = cfg.models_dir / "ativo.gguf"
    alvo_modelo = ""
    try:
        alvo_modelo = str(modelo.resolve(strict=True))
    except (OSError, RuntimeError):
        pass
    LOG.info("Assistente de Casa %s", __version__)
    LOG.info("HTTP em http://%s:%d (NDJSON)", host, porta)
    LOG.info("CPUs deste processo: %s (esperado: [11])", cpus)
    LOG.info("modelo ativo: %s", alvo_modelo or "AUSENTE — rode scripts/swap_gguf.sh")
    LOG.info("TTS: %s", app.tts.motores or "nenhum motor disponível")
    if not token:
        LOG.warning("servidor SEM token; use apenas em rede doméstica confiável")

    parar = threading.Event()

    def _sinal(numero: int, _quadro: Any) -> None:
        LOG.info("sinal %s recebido; encerrando", numero)
        parar.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _sinal)
        except (ValueError, OSError):
            pass

    thread = threading.Thread(target=servidor.serve_forever, name="http", daemon=True)
    thread.start()
    try:
        while not parar.wait(0.5):
            pass
    except KeyboardInterrupt:
        parar.set()
    finally:
        LOG.info("parando servidor")
        servidor.shutdown()
        servidor.server_close()
        thread.join(timeout=5.0)
        turnos.limpar()
        app.fechar()
    return 0


# -----------------------------------------------------------------------------
# ask
# -----------------------------------------------------------------------------
def cmd_ask(args: argparse.Namespace) -> int:
    cfg = _carregar(args)
    cfg.garantir_diretorios()
    try:
        app = Aplicacao(cfg)
    except (ConfigError, DatabaseError) as exc:
        print("ERRO: %s" % exc, file=sys.stderr)
        return 2

    texto = " ".join(args.texto).strip()
    if not texto:
        print("ERRO: pergunta vazia", file=sys.stderr)
        app.fechar()
        return 2
    audio = "none" if args.no_tts else args.audio
    if audio == "network":
        print(
            "AVISO: 'ask' sem servidor HTTP não publica áudio na rede; "
            "use 'serve' + terminal/cliente_terminal.py.",
            file=sys.stderr,
        )
    trabalho = Trabalho(
        tipo="ask",
        texto=texto,
        terminal="cli",
        modo_audio=audio,
        conversa_id=args.conversa,
        opcoes={
            "stream_tokens": bool(args.tokens),
            "no_cache": bool(args.no_cache),
            "sem_busca": bool(args.sem_busca),
            "aguardar_audio": audio in ("local", "both"),
        },
    )
    thread = threading.Thread(
        target=app.pipeline.processar, args=(trabalho,), name="cli-turno", daemon=True
    )
    thread.start()

    limite = time.monotonic() + float(args.timeout)
    codigo = 0
    try:
        while time.monotonic() < limite:
            try:
                evento = trabalho.eventos.get(timeout=1.0)
            except queue.Empty:
                continue
            tipo = evento.get("event")
            if args.json:
                print(json.dumps(evento, ensure_ascii=False))
            elif tipo == "sentence":
                print(str(evento.get("text") or "").strip())
            elif tipo == "search":
                print(
                    "[busca] %s resultado(s) em %s ms"
                    % (evento.get("results"), evento.get("ms")),
                    file=sys.stderr,
                )
            elif tipo == "warning":
                print("[aviso] %s" % evento.get("message"), file=sys.stderr)
            elif tipo == "error":
                print("[erro] %s" % evento.get("message"), file=sys.stderr)
                codigo = 1
            elif tipo == "done":
                if not args.json:
                    print(
                        "[turno] %s ms | frases=%s | áudios=%s | cache=%s | busca=%s"
                        % (
                            evento.get("total_ms"),
                            evento.get("sentences"),
                            evento.get("audios"),
                            evento.get("cached"),
                            evento.get("search"),
                        ),
                        file=sys.stderr,
                    )
            if tipo in ("done", "error"):
                break
        else:
            print("ERRO: timeout aguardando resposta", file=sys.stderr)
            trabalho.cancelado.set()
            codigo = 1
    finally:
        trabalho.cancelado.set()
        try:
            thread.join(timeout=8.0)
        except RuntimeError:
            pass
        app.fechar()
    return codigo


# -----------------------------------------------------------------------------
# say
# -----------------------------------------------------------------------------
def cmd_say(args: argparse.Namespace) -> int:
    cfg = _carregar(args)
    cfg.garantir_diretorios()
    try:
        app = Aplicacao(cfg)
    except (ConfigError, DatabaseError) as exc:
        print("ERRO: %s" % exc, file=sys.stderr)
        return 2
    texto = " ".join(args.texto).strip()
    try:
        pronto = app.tts.sintetizar(texto)
    except ErroTTS as exc:
        print("ERRO de TTS: %s" % exc, file=sys.stderr)
        app.fechar()
        return 1
    print("wav: %s" % pronto.caminho)
    print("duração: %d ms | motor: %s | RTF: %.2f | cache: %s" % (
        pronto.duracao_ms, pronto.engine, pronto.rtf, pronto.cache
    ))
    if args.out:
        destino = Path(args.out).expanduser()
        destino.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(str(pronto.caminho), str(destino))
        print("copiado para: %s" % destino)
    app.fechar()
    return 0


# -----------------------------------------------------------------------------
# initdb
# -----------------------------------------------------------------------------
def cmd_initdb(args: argparse.Namespace) -> int:
    cfg = _carregar(args)
    cfg.garantir_diretorios()
    try:
        schema = Path(args.schema).expanduser() if args.schema else cfg.resolver_schema()
        db = Database(cfg.db_path)
        info = db.aplicar_schema(schema)
        if args.seed:
            semente = Path(args.seed_file).expanduser() if args.seed_file else (
                (REPO_ROOT / "db" / "seed.sql")
            )
            if not semente.is_file():
                semente = Path("/opt/assistente/db/seed.sql")
            if semente.is_file():
                con = db.conexao()
                con.executescript(semente.read_text(encoding="utf-8"))
                con.commit()
                info["seed"] = str(semente)
        estatisticas = db.estatisticas(integridade=True)
        print(json.dumps({"schema": info, "db": estatisticas}, ensure_ascii=False, indent=2))
        db.fechar_todas()
        return 0
    except (ConfigError, DatabaseError, OSError) as exc:
        print("ERRO ao inicializar banco: %s" % exc, file=sys.stderr)
        return 1


# -----------------------------------------------------------------------------
# doctor
# -----------------------------------------------------------------------------
def _cpus_do_perfil(cfg: Config) -> List[int]:
    """CPUs esperadas para o orquestrador.

    Precedência: ASSISTENTE_ORQUESTRADOR_CPU (exportado por
    /etc/assistente/cpu.env via start_assistant.sh) > config.json > 11.
    """
    texto = str(os.environ.get("ASSISTENTE_ORQUESTRADOR_CPU", "") or "").strip()
    if not texto:
        texto = str(cfg.get("cpu.orquestrador", "") or "").strip()
    ids: List[int] = []
    for parte in texto.split(","):
        parte = parte.strip()
        if not parte:
            continue
        if "-" in parte:
            inicio, fim = parte.split("-", 1)
            try:
                ids.extend(range(int(inicio), int(fim) + 1))
            except ValueError:
                return [11]
        else:
            try:
                ids.append(int(parte))
            except ValueError:
                return [11]
    return sorted(set(ids)) or [11]


def _checar_escrita(diretorio: Path) -> Optional[str]:
    try:
        diretorio.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=str(diretorio), prefix=".doctor-", delete=True):
            return None
    except OSError as exc:
        return str(exc)


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = _carregar(args)
    falhas = 0
    avisos = 0

    def ok(mensagem: str) -> None:
        print("[OK]    " + mensagem)

    def aviso(mensagem: str) -> None:
        nonlocal avisos
        avisos += 1
        print("[AVISO] " + mensagem)

    def falha(mensagem: str) -> None:
        nonlocal falhas
        falhas += 1
        print("[FALHA] " + mensagem)

    print("config: %s" % (cfg.fonte or "?"))
    print("memória: %s" % cfg.memoria)
    print("banco:   %s" % cfg.db_path)

    for diretorio in cfg.diretorios_necessarios():
        erro = _checar_escrita(diretorio)
        if erro:
            falha("sem escrita em %s: %s" % (diretorio, erro))
        else:
            ok("escrita em %s" % diretorio)

    try:
        app = Aplicacao(cfg)
    except Exception as exc:  # noqa: BLE001 - doctor deve explicar a falha
        falha("não foi possível montar a aplicação: %s" % exc)
        print("\n%d falha(s), %d aviso(s)" % (falhas, avisos))
        return 1

    try:
        estatisticas = app.db.estatisticas(integridade=True)
        if estatisticas.get("fts5"):
            ok("SQLite com FTS5; integridade=%s" % estatisticas.get("integrity"))
        else:
            falha("SQLite sem FTS5; a busca de fatos não funciona")
        ok(
            "fatos=%s cache=%s áudios=%s conversas=%s"
            % (
                estatisticas.get("fatos"),
                estatisticas.get("cache_respostas"),
                estatisticas.get("audios"),
                estatisticas.get("conversas"),
            )
        )
    except Exception as exc:  # noqa: BLE001
        falha("banco: %s" % exc)

    modelo = cfg.models_dir / "ativo.gguf"
    try:
        alvo = modelo.resolve(strict=True)
        ok("modelo ativo: %s (%.1f GB)" % (alvo, alvo.stat().st_size / (1024 ** 3)))
    except (OSError, RuntimeError):
        aviso("modelo ausente em %s (use scripts/swap_gguf.sh)" % modelo)

    if app.llm.saude():
        ok("llama.cpp respondendo em %s" % app.llm.base_url)
    else:
        aviso("llama.cpp não responde em %s/health" % app.llm.base_url)

    if not app.tts.disponivel:
        falha("nenhum motor de TTS habilitado (o assistente só responderá texto)")
    for motor in app.tts.diagnostico():
        if motor.get("ok"):
            ok("TTS %s (%s): %s" % (motor["nome"], motor["modo"], motor.get("alvo")))
        elif motor["modo"] == "http":
            aviso(
                "TTS %s inacessível em %s (fallback pode cobrir)"
                % (motor["nome"], motor.get("alvo"))
            )
        else:
            falha("TTS %s: %s" % (motor["nome"], motor.get("erro") or "indisponível"))

    aplay = str(cfg.get("audio.aplay", "") or shutil.which("aplay") or "")
    if aplay and (Path(aplay).exists() or shutil.which(aplay)):
        ok("aplay: %s" % aplay)
        try:
            saida = subprocess.run(
                [aplay, "-l"], capture_output=True, text=True, timeout=3, check=False
            )
            if saida.stdout.strip():
                ok("placas ALSA visíveis (%d linha(s))" % len(saida.stdout.splitlines()))
            else:
                aviso("aplay -l não listou placas; confira ALSA/usuário no grupo audio")
        except Exception as exc:  # noqa: BLE001
            aviso("aplay -l falhou: %s" % exc)
    else:
        falha("aplay não encontrado; áudio local indisponível")

    if shutil.which("taskset"):
        ok("taskset disponível")
    else:
        falha("taskset ausente (util-linux)")

    try:
        afinidade = sorted(os.sched_getaffinity(0))
        ok("afinidade atual do processo: %s" % afinidade)
        esperado = _cpus_do_perfil(cfg)
        if afinidade != esperado:
            aviso(
                "afinidade difere do perfil: esperado %s, atual %s "
                "(systemd/taskset; ver /etc/assistente/cpu.env)"
                % (esperado, afinidade)
            )
        else:
            ok("afinidade coerente com o perfil de CPU (%s)" % esperado)
    except (AttributeError, OSError):
        aviso("não foi possível ler afinidade de CPU")

    try:
        isolados = Path("/sys/devices/system/cpu/isolated").read_text().strip()
        if isolados:
            ok("CPUs isoladas no kernel: %s" % isolados)
        else:
            aviso("nenhum CPU isolado (confira cmdline/isolcpus)")
    except OSError:
        aviso("sem /sys/devices/system/cpu/isolated")

    if not str(cfg.get("servidor.token", "") or "").strip():
        aviso("servidor.token vazio (aceitável só em rede confiável)")

    if app.busca.cfg.get_bool("busca_web.habilitada", True):
        ok("busca web habilitada (%s)" % cfg.get("busca_web.provedor"))
    else:
        aviso("busca web desabilitada")

    if args.online:
        try:
            clima = app.weather.obter(forcar=True)
            if clima:
                ok("Open-Meteo: %s" % app.weather.frase_curta())
            else:
                aviso("Open-Meteo indisponível")
        except Exception as exc:  # noqa: BLE001
            aviso("clima: %s" % exc)
        try:
            resultados = app.busca.buscar("teste de conectividade", limite=2)
            ok("busca web: %d resultado(s)" % len(resultados))
        except Exception as exc:  # noqa: BLE001
            aviso("busca web: %s" % exc)

    app.fechar()
    print("\n%d falha(s), %d aviso(s)" % (falhas, avisos))
    if falhas and args.strict:
        return 1
    return 0


# -----------------------------------------------------------------------------
# facts / cache
# -----------------------------------------------------------------------------
def _banco_simples(cfg: Config) -> Database:
    cfg.garantir_diretorios()
    db = Database(cfg.db_path)
    db.aplicar_schema(cfg.resolver_schema())
    return db


def cmd_facts(args: argparse.Namespace) -> int:
    cfg = _carregar(args)
    try:
        db = _banco_simples(cfg)
    except (ConfigError, DatabaseError) as exc:
        print("ERRO: %s" % exc, file=sys.stderr)
        return 1
    from .memory import FactsStore

    fatos = FactsStore(db)
    if args.acao == "list":
        for fato in fatos.listar(args.limite):
            print(
                "%4s  %-12s %-22s %s"
                % (fato["id"], fato["categoria"], fato.get("chave") or "-", fato["texto"])
            )
        print("\n%d fato(s)" % fatos.contar())
    elif args.acao == "add":
        texto = " ".join(args.texto).strip()
        try:
            fato_id = fatos.adicionar(
                texto,
                categoria=args.categoria,
                chave=args.chave,
                origem="cli",
            )
        except ValueError as exc:
            print("ERRO: %s" % exc, file=sys.stderr)
            return 1
        print("fato %d guardado" % fato_id)
    elif args.acao == "rm":
        print("%d fato(s) removido(s)" % fatos.remover(args.identificador))
    elif args.acao == "forget":
        print("%d fato(s) esquecido(s)" % fatos.esquecer(" ".join(args.termo)))
    db.fechar_todas()
    return 0


def cmd_cache(args: argparse.Namespace) -> int:
    cfg = _carregar(args)
    try:
        db = _banco_simples(cfg)
    except (ConfigError, DatabaseError) as exc:
        print("ERRO: %s" % exc, file=sys.stderr)
        return 1
    cache = ResponseCache(db, cfg)
    if args.acao == "stats":
        print(json.dumps(cache.estatisticas(), ensure_ascii=False, indent=2))
    elif args.acao == "clear":
        print("%d entrada(s) removida(s)" % cache.limpar())
    elif args.acao == "expire":
        print("%d entrada(s) expirada(s) removida(s)" % cache.limpar_expirados())
    elif args.acao == "prune":
        print("%d entrada(s) podada(s)" % cache.podar())
    db.fechar_todas()
    return 0


def cmd_version(_args: argparse.Namespace) -> int:
    print("assistente %s (Python %s)" % (__version__, sys.version.split()[0]))
    try:
        import sqlite3

        print("sqlite %s | FTS5=%s" % (sqlite3.sqlite_version, Database.fts5_disponivel()))
    except Exception:
        pass
    return 0


# -----------------------------------------------------------------------------
# argparse
# -----------------------------------------------------------------------------
def construir_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="assistente",
        description="Assistente de voz doméstico 100%% local (CPU, stdlib)",
    )
    parser.add_argument("--version", action="version", version="assistente " + __version__)
    sub = parser.add_subparsers(dest="comando", required=True)

    comum = argparse.ArgumentParser(add_help=False)
    comum.add_argument("--config", default=None, help="caminho do config.json")

    serve = sub.add_parser("serve", parents=[comum], help="sobe o servidor HTTP")
    serve.add_argument("--host", default=None)
    serve.add_argument("--port", type=int, default=None)
    serve.set_defaults(func=cmd_serve)

    ask = sub.add_parser("ask", parents=[comum], help="executa um turno local")
    ask.add_argument("texto", nargs="+")
    ask.add_argument("--audio", choices=("local", "network", "both", "none"), default="local")
    ask.add_argument("--no-tts", action="store_true", help="não sintetiza (equivale a --audio none)")
    ask.add_argument("--json", action="store_true", help="imprime eventos NDJSON")
    ask.add_argument("--tokens", action="store_true", help="imprime tokens do LLM")
    ask.add_argument("--no-cache", action="store_true")
    ask.add_argument("--sem-busca", action="store_true")
    ask.add_argument("--conversa", default=None)
    ask.add_argument("--timeout", type=float, default=180.0)
    ask.set_defaults(func=cmd_ask)

    say = sub.add_parser("say", parents=[comum], help="sintetiza texto para WAV")
    say.add_argument("texto", nargs="+")
    say.add_argument("--out", default=None, help="copia o WAV para este caminho")
    say.set_defaults(func=cmd_say)

    initdb = sub.add_parser("initdb", parents=[comum], help="aplica o schema SQLite")
    initdb.add_argument("--schema", default=None)
    initdb.add_argument("--seed", action="store_true", help="aplica db/seed.sql")
    initdb.add_argument("--seed-file", default=None)
    initdb.set_defaults(func=cmd_initdb)

    doctor = sub.add_parser("doctor", parents=[comum], help="diagnóstico de bancada")
    doctor.add_argument("--online", action="store_true", help="testa clima/busca na rede")
    doctor.add_argument("--strict", action="store_true", help="retorna erro se houver falhas")
    doctor.set_defaults(func=cmd_doctor)

    facts = sub.add_parser("facts", parents=[comum], help="memória de fatos")
    facts_sub = facts.add_subparsers(dest="acao", required=True)
    facts_list = facts_sub.add_parser("list", parents=[comum])
    facts_list.add_argument("--limite", type=int, default=50)
    facts_list.set_defaults(func=cmd_facts)
    facts_add = facts_sub.add_parser("add", parents=[comum])
    facts_add.add_argument("texto", nargs="+")
    facts_add.add_argument("--categoria", default="geral")
    facts_add.add_argument("--chave", default=None)
    facts_add.set_defaults(func=cmd_facts)
    facts_rm = facts_sub.add_parser("rm", parents=[comum])
    facts_rm.add_argument("identificador")
    facts_rm.set_defaults(func=cmd_facts)
    facts_forget = facts_sub.add_parser("forget", parents=[comum])
    facts_forget.add_argument("termo", nargs="+")
    facts_forget.set_defaults(func=cmd_facts)

    cache = sub.add_parser("cache", parents=[comum], help="cache de respostas")
    cache_sub = cache.add_subparsers(dest="acao", required=True)
    for acao in ("stats", "clear", "expire", "prune"):
        item = cache_sub.add_parser(acao, parents=[comum])
        item.set_defaults(func=cmd_cache)

    version = sub.add_parser("version", help="versão")
    version.set_defaults(func=cmd_version)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = construir_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\ninterrompido", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
