#!/usr/bin/env python3
"""Cliente de terminal remoto para o Assistente de Casa (stdlib only).

Roda em qualquer Linux da casa (notebook, Raspberry Pi, TV box) com Python 3.9
e `aplay`. Envia a pergunta por HTTP, imprime a resposta em streaming e baixa
os WAVs do turno para tocar localmente (modo network).

Exemplos:
    python3 terminals/cliente_terminal.py --server http://casa.local:8787
    python3 terminals/cliente_terminal.py --once "que horas são?"
    python3 terminals/cliente_terminal.py --audio network --save-dir /tmp/audios

O modo `local` deixa o servidor tocar na placa da casa; o terminal só recebe
texto. O modo `network` manda o áudio para este terminal tocar.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, Iterator, Optional

PADRAO_SERVIDOR = os.environ.get("ASSISTENTE_URL", "http://casa.local:8787")
PADRAO_TOKEN = os.environ.get("ASSISTENTE_TOKEN", "")


def _cabecalhos(token: str) -> Dict[str, str]:
    cabecalhos = {"Content-Type": "application/json", "Accept": "application/x-ndjson"}
    if token:
        cabecalhos["Authorization"] = "Bearer " + token
    return cabecalhos


def perguntar(
    servidor: str,
    token: str,
    texto: str,
    audio: str,
    conversa: Optional[str],
    timeout: float,
) -> Iterator[Dict[str, object]]:
    corpo = json.dumps(
        {
            "text": texto,
            "audio": audio,
            "terminal": socket.gethostname(),
            "conversation_id": conversa or "",
            "stream_tokens": False,
        }
    ).encode("utf-8")
    requisicao = urllib.request.Request(
        servidor.rstrip("/") + "/v1/ask",
        data=corpo,
        headers=_cabecalhos(token),
        method="POST",
    )
    try:
        with urllib.request.urlopen(requisicao, timeout=timeout) as resposta:
            for linha in resposta:
                linha = linha.strip()
                if not linha:
                    continue
                try:
                    evento = json.loads(linha)
                except json.JSONDecodeError:
                    continue
                yield evento
    except urllib.error.HTTPError as exc:
        detalhe = exc.read(500).decode("utf-8", "replace")
        raise RuntimeError("HTTP %d: %s" % (exc.code, detalhe))
    except urllib.error.URLError as exc:
        raise RuntimeError("servidor inacessível (%s): %s" % (servidor, exc.reason))


def baixar(servidor: str, token: str, url: str, destino: Path, timeout: float = 30.0) -> Path:
    if url.startswith("http://") or url.startswith("https://"):
        alvo = url
    else:
        alvo = servidor.rstrip("/") + "/" + url.lstrip("/")
    requisicao = urllib.request.Request(alvo, headers=_cabecalhos(token))
    with urllib.request.urlopen(requisicao, timeout=timeout) as resposta:
        destino.write_bytes(resposta.read())
    return destino


def tocar(caminho: Path, player: str) -> None:
    try:
        subprocess.run(
            [player, "-q", str(caminho)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
            check=False,
        )
    except FileNotFoundError:
        print("AVISO: %s não encontrado; áudio salvo em %s" % (player, caminho), file=sys.stderr)
    except subprocess.TimeoutExpired:
        print("AVISO: reprodução excedeu 120s", file=sys.stderr)


def um_turno(
    servidor: str,
    token: str,
    texto: str,
    audio: str,
    conversa: Optional[str],
    pasta: Path,
    player: str,
    tocar_audio: bool,
    timeout: float,
) -> Optional[str]:
    conversa_atual = conversa
    imprimiu = False
    try:
        for evento in perguntar(servidor, token, texto, audio, conversa, timeout):
            tipo = evento.get("event")
            if tipo == "start":
                conversa_atual = str(evento.get("conversation_id") or conversa_atual or "") or None
            elif tipo == "sentence":
                frase = str(evento.get("text") or "").strip()
                if frase:
                    print(frase, flush=True)
                    imprimiu = True
            elif tipo == "audio":
                url = evento.get("url")
                if not url or audio not in ("network", "both"):
                    continue
                seq = int(evento.get("seq") or 0)
                destino = pasta / ("%02d.wav" % seq)
                try:
                    baixar(servidor, token, str(url), destino)
                except Exception as exc:  # noqa: BLE001 - áudio é best-effort
                    print("AVISO: falha ao baixar áudio: %s" % exc, file=sys.stderr)
                    continue
                if tocar_audio:
                    tocar(destino, player)
            elif tipo == "warning":
                print("[aviso] %s" % evento.get("message"), file=sys.stderr)
            elif tipo == "error":
                print("[erro] %s" % evento.get("message"), file=sys.stderr)
                return conversa_atual
            elif tipo == "done":
                if not imprimiu:
                    print("(sem texto)", file=sys.stderr)
                print(
                    "[turno] %s ms | frases=%s | áudios=%s | cache=%s"
                    % (
                        evento.get("total_ms"),
                        evento.get("sentences"),
                        evento.get("audios"),
                        evento.get("cached"),
                    ),
                    file=sys.stderr,
                )
                break
    except KeyboardInterrupt:
        return conversa_atual
    except RuntimeError as exc:
        print("ERRO: %s" % exc, file=sys.stderr)
    return conversa_atual


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Terminal remoto do Assistente de Casa (texto + áudio WAV via HTTP)"
    )
    parser.add_argument("--server", default=PADRAO_SERVIDOR, help="base URL do servidor")
    parser.add_argument("--token", default=PADRAO_TOKEN, help="token bearer (se configurado)")
    parser.add_argument("--audio", choices=("local", "network", "both", "none"), default="network")
    parser.add_argument("--once", default=None, help="faz uma pergunta e sai")
    parser.add_argument("--conversation", default=None, help="id de conversa para contexto")
    parser.add_argument("--save-dir", default=None, help="mantém os WAVs neste diretório")
    parser.add_argument("--player", default="aplay")
    parser.add_argument("--no-play", action="store_true", help="baixa mas não reproduz")
    parser.add_argument("--timeout", type=float, default=180.0)
    args = parser.parse_args(argv)

    if args.audio in ("network", "both") and not shutil.which(args.player):
        print("AVISO: %s não encontrado; áudios serão só baixados" % args.player, file=sys.stderr)

    pasta = Path(args.save_dir).expanduser() if args.save_dir else Path(tempfile.mkdtemp(prefix="assistente-"))
    pasta.mkdir(parents=True, exist_ok=True)
    conversa = args.conversation

    if args.once:
        um_turno(
            args.server, args.token, args.once, args.audio, conversa,
            pasta, args.player, not args.no_play, args.timeout,
        )
    else:
        print("Assistente de Casa - terminal remoto. Digite 'sair' para encerrar.", file=sys.stderr)
        try:
            while True:
                try:
                    texto = input("Você: ").strip()
                except EOFError:
                    break
                if not texto:
                    continue
                if texto.lower() in ("sair", "exit", "quit"):
                    break
                conversa = um_turno(
                    args.server, args.token, texto, args.audio, conversa,
                    pasta, args.player, not args.no_play, args.timeout,
                )
        except KeyboardInterrupt:
            print("", file=sys.stderr)

    if not args.save_dir:
        shutil.rmtree(str(pasta), ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
