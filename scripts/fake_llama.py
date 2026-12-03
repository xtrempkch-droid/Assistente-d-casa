#!/usr/bin/env python3
"""Servidor llama.cpp falso para bancada (stdlib only).

Simula /health e /v1/chat/completions em SSE, com um <think> no meio, para
validar o pipeline sem baixar modelo. NUNCA use em produção.

    python3 scripts/fake_llama.py --port 18080
    # em outro terminal:
    ASSISTENTE_MEMORIA=/tmp/bench python3 orchestrator/run.py ask \
        --config /tmp/bench/bench-config.json "Qual é a capital da França?"
"""

from __future__ import annotations

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RESPOSTA = [
    "<thi",
    "nk>estou apenas simulando o monólogo interno</thi",
    "nk> Olá! ",
    "Esta é uma resposta de bancada com **Markdown** e R$ 10,00. ",
    "O pipeline deve limpar e falar isso em voz alta.",
]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    atraso = 0.0

    def log_message(self, formato, *args):
        print("[fake-llama] " + (formato % args), flush=True)

    def do_GET(self):
        if self.path == "/health":
            corpo = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        tamanho = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(tamanho)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        for pedaco in RESPOSTA:
            if Handler.atraso > 0:
                time.sleep(Handler.atraso)
            evento = {"choices": [{"delta": {"content": pedaco}}]}
            self.wfile.write(("data: " + json.dumps(evento) + "\n\n").encode())
            self.wfile.flush()
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True


def main() -> int:
    parser = argparse.ArgumentParser(description="llama.cpp falso para bancada")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument(
        "--delay", type=float, default=0.0,
        help="atraso em segundos entre chunks (testa gatilhos de espera)"
    )
    args = parser.parse_args()
    Handler.atraso = max(0.0, args.delay)
    servidor = ThreadingHTTPServer((args.host, args.port), Handler)
    print(
        "[fake-llama] http://%s:%d (health, /v1/chat/completions SSE)"
        % (args.host, args.port),
        flush=True,
    )
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        servidor.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
