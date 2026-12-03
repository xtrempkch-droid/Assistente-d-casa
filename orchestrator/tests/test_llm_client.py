"""Testes do cliente SSE do llama.cpp (servidor local de mentira)."""

from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from assistente.config import Config
from assistente.llm_client import ClienteLlama, ErroLLM


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    modo = "ok"

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/health":
            corpo = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        self.rfile.read(n)
        if self.modo == "erro":
            corpo = b'{"error":"modelo nao carregado"}'
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        partes = [
            'data: {"choices":[{"delta":{"content":"Olá"}}]}\n\n',
            'data: {"choices":[{"delta":{"content":", mundo"}}]}\n\n',
            ": comentário ignorado\n\n",
            "data: [DONE]\n\n",
        ]
        for parte in partes:
            self.wfile.write(parte.encode())
            self.wfile.flush()
        self.close_connection = True


class TestClienteLlama(unittest.TestCase):
    def setUp(self):
        _Handler.modo = "ok"
        self.httpd = HTTPServer(("127.0.0.1", 0), _Handler)
        self.porta = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.cfg = Config(
            {"llama": {"base_url": "http://127.0.0.1:%d" % self.porta, "max_tokens": 32}},
            memoria_override="/tmp/assistente-teste-llm",
        )
        self.cliente = ClienteLlama(self.cfg)

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)

    def test_stream(self):
        pedacos = list(
            self.cliente.conversar_stream([{"role": "user", "content": "oi"}])
        )
        self.assertEqual("".join(pedacos), "Olá, mundo")

    def test_health(self):
        self.assertTrue(self.cliente.saude())

    def test_erro_http(self):
        _Handler.modo = "erro"
        with self.assertRaises(ErroLLM):
            list(self.cliente.conversar_stream([{"role": "user", "content": "oi"}]))

    def test_url_invalida(self):
        cfg = Config({"llama": {"base_url": "ftp://x"}}, memoria_override="/tmp/x")
        with self.assertRaises(ErroLLM):
            ClienteLlama(cfg)


if __name__ == "__main__":
    unittest.main()
