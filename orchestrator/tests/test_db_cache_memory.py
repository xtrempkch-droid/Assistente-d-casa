"""Testes de configuração, SQLite, cache e memória."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from assistente.cache import ResponseCache
from assistente.config import Config, JsonFile
from assistente.db import Database
from assistente.memory import FactsStore, detectar_comando


def dados_minimos() -> dict:
    return {
        "cache": {"habilitado": True, "ttl_estavel_s": 3600, "ttl_temporal_s": 60, "max_entradas": 10},
        "gatilhos": {"arquivo_frases": "/memoria/config/frases.json", "arquivo_datas": "/memoria/config/datas.json"},
        "logging": {"arquivo": "/memoria/log/assistente.log", "nivel": "DEBUG"},
        "tts": {"engines": {}, "motor_primario": "x", "fallback": "y"},
        "caminhos": {"memoria": "/memoria", "schema": "/opt/assistente/db/schema.sql"},
        "identidade": {"latitude": -23.5, "longitude": -46.6, "cidade": "São Paulo"},
    }


class BaseDB(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Config(dados_minimos(), memoria_override=self.tmp.name)
        self.cfg.garantir_diretorios()
        self.db = Database.abrir_configurado(self.cfg)

    def tearDown(self):
        self.db.fechar_todas()
        self.tmp.cleanup()


class TestConfig(unittest.TestCase):
    def test_rebase_de_caminhos(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(dados_minimos(), memoria_override=tmp)
            self.assertEqual(str(cfg.db_path), str(Path(tmp) / "db" / "memoria.db"))
            self.assertEqual(str(cfg.log_dir), str(Path(tmp) / "log"))
            self.assertEqual(
                cfg.get("gatilhos.arquivo_frases"),
                str(Path(tmp) / "config" / "frases.json"),
            )
            self.assertEqual(cfg.get("logging.arquivo"), str(Path(tmp) / "log" / "assistente.log"))
            self.assertTrue(cfg.resolver_schema().is_file())

    def test_json_file_ignora_quebrado(self):
        with tempfile.TemporaryDirectory() as tmp:
            caminho = Path(tmp) / "f.json"
            caminho.write_text('{"a": 1}', encoding="utf-8")
            doc = JsonFile(caminho)
            self.assertEqual(doc.get("a"), 1)
            caminho.write_text("{quebrado", encoding="utf-8")
            os.utime(caminho, (1, 1))
            self.assertEqual(doc.get("a"), 1)  # mantém a última versão boa
            self.assertIsNotNone(doc.ultimo_erro)

    def test_config_inexistente(self):
        with self.assertRaises(Exception):
            Config.load("/caminho/que/nao/existe.json")


class TestMemory(BaseDB):
    def test_fts_busca_sem_acento(self):
        fatos = FactsStore(self.db)
        fatos.adicionar("A senha do Wi-Fi é Casa-Silva", categoria="casa", chave="casa.wifi")
        achados = fatos.buscar("qual é a senha do wifi", 4)
        self.assertTrue(achados)
        self.assertEqual(achados[0]["chave"], "casa.wifi")

    def test_upsert_por_chave(self):
        fatos = FactsStore(self.db)
        fatos.adicionar("Wi-Fi antigo", chave="casa.wifi")
        fatos.adicionar("Wi-Fi novo", chave="casa.wifi")
        self.assertEqual(fatos.contar(), 1)
        self.assertIn("novo", fatos.listar()[0]["texto"])

    def test_esquecer(self):
        fatos = FactsStore(self.db)
        fatos.adicionar("O gato se chama Frajola", categoria="pessoa")
        self.assertEqual(fatos.esquecer("frajola"), 1)
        self.assertEqual(fatos.contar(), 0)

    def test_comandos(self):
        self.assertEqual(detectar_comando("Guarda isso: o portão abre com 1234").acao, "guardar")
        self.assertEqual(detectar_comando("Lembra que a Ana gosta de café").acao, "guardar")
        self.assertEqual(detectar_comando("Esquece o wi-fi").acao, "esquecer")
        self.assertIsNone(detectar_comando("Qual é a senha do wi-fi?"))


class TestCache(BaseDB):
    def test_hit_e_ttl(self):
        relogio = [1000.0]
        cache = ResponseCache(self.db, self.cfg, relogio=lambda: relogio[0])
        cache.guardar("Qual a capital da França?", "Paris.", classe="estavel")
        self.assertIsNotNone(cache.obter("qual a capital da franca"))
        cache.guardar("Como está o tempo?", "Chovendo.", classe="temporal")
        self.assertIsNotNone(cache.obter("Como está o tempo?"))
        relogio[0] += 61
        self.assertIsNone(cache.obter("Como está o tempo?"))
        self.assertIsNotNone(cache.obter("Qual a capital da França?"))

    def test_chave_inclui_modelo(self):
        cache = ResponseCache(self.db, self.cfg)
        k1 = cache.chave("Oi")
        k2 = cache.chave("Oi", assinatura="outro.gguf")
        self.assertNotEqual(k1, k2)

    def test_podar(self):
        cache = ResponseCache(self.db, self.cfg, relogio=lambda: 1000.0)
        for i in range(15):
            cache.guardar("pergunta %d" % i, "resposta %d" % i)
        self.assertLessEqual(cache.estatisticas()["total"], 10)

    def test_classe_temporal(self):
        self.assertEqual(ResponseCache.classe_para(True, "oi"), "temporal")
        self.assertEqual(ResponseCache.classe_para(False, "quem descobriu o brasil"), "estavel")
        self.assertEqual(ResponseCache.classe_para(False, "qual a cotação do dólar"), "temporal")


class TestSchema(BaseDB):
    def test_fts5_e_wal(self):
        self.assertTrue(Database.fts5_disponivel())
        modo = self.db.escalar("PRAGMA journal_mode", (), "")
        self.assertEqual(str(modo).lower(), "wal")
        tabelas = {
            r["name"]
            for r in self.db.consultar("SELECT name FROM sqlite_master WHERE type='table'")
        }
        for esperada in ("fatos", "cache_respostas", "audios", "conversas", "metricas"):
            self.assertIn(esperada, tabelas)

    def test_trigger_fts_mantem_indice(self):
        self.db.executar("INSERT INTO fatos (texto, categoria) VALUES (?, ?)", ("casa azul", "casa"))
        achados = FactsStore(self.db).buscar("azul", 4)
        self.assertEqual(len(achados), 1)


if __name__ == "__main__":
    unittest.main()
