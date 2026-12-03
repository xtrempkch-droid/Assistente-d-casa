"""Testes de TTS (motor de silêncio) e do pipeline completo com dublês."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from assistente.cache import ResponseCache
from assistente.config import Config, JsonFile
from assistente.db import Database
from assistente.memory import FactsStore
from assistente.pipeline import PipelineAssistente
from assistente.queueing import Trabalho
from assistente.triggers import MotorGatilhos
from assistente.tts import SintetizadorTTS

RAIZ = Path(__file__).resolve().parents[2]
SCRIPT_SILENCIO = RAIZ / "scripts" / "tts_silencio.py"


class ClimaFake:
    def para_prompt(self):
        return ""

    def descrever_em_cache(self):
        return None


class BuscaFake:
    def buscar(self, texto, limite=None):
        raise AssertionError("busca não deveria ser chamada neste teste")

    def formatar_para_prompt(self, resultados, max_itens=None, max_chars=None):
        return ""


class LlmFake:
    def __init__(self, pedacos):
        self.pedacos = pedacos
        self.chamadas = 0
        self.ultimas_mensagens = []

    def conversar_stream(self, mensagens, **kwargs):
        self.chamadas += 1
        self.ultimas_mensagens = mensagens
        for pedaco in self.pedacos:
            yield pedaco

    def saude(self):
        return True


class DespachanteFake:
    def __init__(self):
        self.entregues = []

    def iniciar_turno(self, modo):
        return modo

    def entregar(self, caminho, turno, seq, modo):
        self.entregues.append((str(caminho), turno, seq, modo))
        return "http://teste/v1/audio/%s/%04d.wav" % (turno, seq)

    def aguardar_local(self, timeout=30):
        return True

    def estatisticas(self):
        return {}

    def fechar(self):
        pass


def montar_cfg(tmp: str) -> Config:
    return Config(
        {
            "caminhos": {"memoria": "/memoria"},
            "identidade": {"timezone": "America/Sao_Paulo"},
            "llama": {"base_url": "http://127.0.0.1:9", "max_tokens": 64},
            "cache": {"habilitado": True, "ttl_estavel_s": 3600, "ttl_temporal_s": 60},
            "gatilhos": {"habilitado": False},
            "busca_web": {"habilitada": False},
            "tts": {
                "motor_primario": "silencio",
                "fallback": "silencio",
                "voz": "teste",
                "idioma": "pt-br",
                "sample_rate": 24000,
                "cpu_affinity": "",
                "max_chars_por_sintese": 20,
                "timeout_s": 10,
                "engines": {
                    "silencio": {
                        "enabled": True,
                        "modo": "command",
                        "input": "file",
                        "voice": "teste",
                        "timeout_s": 10,
                        "command": [
                            sys.executable,
                            str(SCRIPT_SILENCIO),
                            "{text_file}",
                            "{out_wav}",
                        ],
                    }
                },
            },
        },
        memoria_override=tmp,
    )


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = montar_cfg(self.tmp.name)
        self.cfg.garantir_diretorios()
        self.db = Database.abrir_configurado(self.cfg)

    def tearDown(self):
        self.db.fechar_todas()
        self.tmp.cleanup()


class TestTTS(Base):
    def test_sintetiza_cache_e_limpeza(self):
        tts = SintetizadorTTS(self.cfg, self.db)
        self.assertTrue(tts.disponivel)
        pronto = tts.sintetizar("Olá mundo, esta é uma frase longa para dividir em blocos.")
        self.assertTrue(pronto.caminho.is_file())
        self.assertGreater(pronto.duracao_ms, 0)
        self.assertEqual(pronto.engine, "silencio")
        self.assertFalse(pronto.cache)
        self.assertEqual(self.db.escalar("SELECT COUNT(*) FROM audios", (), 0), 1)

        novamente = tts.sintetizar("Olá mundo, esta é uma frase longa para dividir em blocos.")
        self.assertTrue(novamente.cache)
        self.assertEqual(novamente.caminho, pronto.caminho)
        self.assertEqual(self.db.escalar("SELECT SUM(hits) FROM audios", (), 0), 1)

        self.db.executar("UPDATE audios SET criado_em = 0")
        removidos = tts.limpar_cache(max_mb=0, max_dias=1)
        self.assertEqual(removidos, 1)
        self.assertFalse(pronto.caminho.exists())


class TestPipeline(Base):
    def montar(self, pedacos):
        self.cache = ResponseCache(self.db, self.cfg)
        self.fatos = FactsStore(self.db)
        self.weather = ClimaFake()
        self.busca = BuscaFake()
        self.llm = LlmFake(pedacos)
        self.tts = SintetizadorTTS(self.cfg, self.db)
        self.frases = JsonFile(self.cfg.config_dir / "frases.json", {})
        self.datas = JsonFile(self.cfg.config_dir / "datas.json", {})
        self.gatilhos = MotorGatilhos(
            self.cfg, self.db, self.weather, self.frases, self.datas
        )
        self.despachante = DespachanteFake()
        self.pipeline = PipelineAssistente(
            self.cfg,
            self.db,
            self.cache,
            self.fatos,
            self.weather,
            self.busca,
            self.llm,
            self.tts,
            self.gatilhos,
            self.despachante,
        )

    def executar(self, texto, audio="none", tipo="ask", opcoes=None):
        trabalho = Trabalho(
            tipo=tipo,
            texto=texto,
            modo_audio=audio,
            opcoes=dict(opcoes or {}),
        )
        self.pipeline.processar(trabalho)
        eventos = []
        while not trabalho.eventos.empty():
            eventos.append(trabalho.eventos.get_nowait())
        return eventos

    def texto_das_frases(self, eventos):
        return " ".join(
            e.get("text", "") for e in eventos if e.get("event") == "sentence"
        )

    def test_think_filtrado_e_cache(self):
        self.montar(["<thi", "nk>segredo interno</thi", "nk> Resposta: 42. Fim."])
        eventos = self.executar("Explique a resposta.", audio="none")
        frases = self.texto_das_frases(eventos)
        self.assertIn("Resposta", frases)
        self.assertNotIn("segredo", frases)
        self.assertTrue(any(e.get("event") == "done" for e in eventos))
        self.assertIsNotNone(self.cache.obter("Explique a resposta."))
        self.assertEqual(self.llm.chamadas, 1)

        eventos2 = self.executar("Explique a resposta.", audio="none")
        self.assertTrue(any(e.get("event") == "meta" and e.get("cached") for e in eventos2))
        self.assertEqual(self.llm.chamadas, 1)

    def test_comando_de_memoria(self):
        self.montar(["não deveria ser chamado"])
        eventos = self.executar("Guarda isso: o portão abre com 1234")
        self.assertEqual(self.llm.chamadas, 0)
        self.assertIn("Anotado", self.texto_das_frases(eventos))
        achados = self.fatos.buscar("portão")
        self.assertTrue(achados)

    def test_audio_rede(self):
        self.montar(["não deveria ser chamado"])
        eventos = self.executar("Oi", audio="network")
        self.assertTrue(self.despachante.entregues)
        audios = [e for e in eventos if e.get("event") == "audio"]
        self.assertTrue(audios)
        self.assertIsNotNone(audios[0].get("url"))

    def test_audio_none_nao_sintetiza(self):
        self.montar(["Oi"])
        eventos = self.executar("Oi", audio="none")
        self.assertFalse(self.despachante.entregues)
        self.assertFalse([e for e in eventos if e.get("event") == "audio"])

    def test_fatos_entram_no_prompt(self):
        self.montar(["A senha está no caderno."])
        self.fatos.adicionar("A senha do Wi-Fi é Casa-Silva", categoria="casa")
        self.executar("Qual é a senha do wi-fi?")
        sistema = self.llm.ultimas_mensagens[0]["content"]
        self.assertIn("Casa-Silva", sistema)


if __name__ == "__main__":
    unittest.main()
