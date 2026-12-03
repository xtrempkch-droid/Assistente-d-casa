"""Testes de relógio, datas comemorativas e gatilhos."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from assistente.config import Config, JsonFile
from assistente.db import Database
from assistente.relogio import (
    data_extenso,
    evento_do_dia,
    faixa_do_dia,
    hora_por_extenso,
)
from assistente.triggers import ContextoGatilho, MotorGatilhos


class ClimaFake:
    def __init__(self, info=None):
        self.info = info

    def descrever_em_cache(self):
        return self.info

    def descrever(self, dados=None):
        return self.info


def base_cfg(tmp: str) -> Config:
    return Config(
        {
            "gatilhos": {
                "habilitado": True,
                "espera_min_s": 0.0,
                "espera_max_s": 30,
                "cooldown_global_s": 0.0,
                "max_por_resposta": 5,
                "requer_espera_real": True,
            },
            "reasoning": {"min_caracteres": 180},
            "cache": {},
            "caminhos": {"memoria": "/memoria"},
        },
        memoria_override=tmp,
    )


class TestRelogio(unittest.TestCase):
    def test_formatos(self):
        dt = datetime(2026, 12, 25, 14, 30)
        self.assertEqual(data_extenso(dt), "25 de dezembro de 2026")
        self.assertIn("quatorze horas e trinta minutos", hora_por_extenso(dt))
        self.assertEqual(hora_por_extenso(datetime(2026, 1, 1, 0, 0)), "É meia-noite.")
        self.assertEqual(faixa_do_dia(datetime(2026, 1, 1, 3, 0), {"madrugada": [0, 5]}), "madrugada")

    def test_evento_fixo_e_periodo(self):
        datas = {
            "fixas": [{"mes": 12, "dia": 25, "nome": "Natal", "frases": ["Feliz Natal!"]}],
            "periodos": [{"de": [12, 20], "ate": [1, 6], "nome": "Festas", "frases": ["Boas festas."]}],
        }
        ev = evento_do_dia(datetime(2026, 12, 25), datas)
        self.assertEqual(ev["nome"], "Natal")
        ev = evento_do_dia(datetime(2027, 1, 2), datas)
        self.assertEqual(ev["nome"], "Festas")
        self.assertIsNone(evento_do_dia(datetime(2026, 7, 1), datas))


class TestGatilhos(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = base_cfg(self.tmp.name)
        self.cfg.garantir_diretorios()
        self.db = Database.abrir_configurado(self.cfg)
        self.frases = JsonFile(
            self.cfg.config_dir / "frases.json",
            {},
        )
        self.datas = JsonFile(self.cfg.config_dir / "datas.json", {})
        frases = {
            "espera": {"cooldown_s": 0, "sem_repeticao": 2, "frases": ["A", "B"]},
            "hora": {"cooldown_s": 1800, "sem_repeticao": 2, "faixas": {"noite": [18, 24]}, "frases": {"noite": ["Boa noite."]}},
            "clima": {"cooldown_s": 3600, "sem_repeticao": 2, "frases": ["{temperatura} graus, {descricao}."]},
            "datas": {"cooldown_s": 86400, "sem_repeticao": 2, "frases": ["Hoje é {data}, {evento}."]},
        }
        (self.cfg.config_dir / "frases.json").write_text(__import__("json").dumps(frases), encoding="utf-8")
        self.datas_path = self.cfg.config_dir / "datas.json"
        self.datas_path.write_text(
            __import__("json").dumps(
                {"fixas": [{"mes": 12, "dia": 25, "nome": "Natal", "frases": ["Feliz Natal!"]}]}
            ),
            encoding="utf-8",
        )
        self.agora = datetime(2026, 12, 25, 20, 0)
        self.weather = ClimaFake(
            {"cidade": "São Paulo", "temperatura": 23, "descricao": "céu limpo", "chuva": False}
        )

    def tearDown(self):
        self.db.fechar_todas()
        self.tmp.cleanup()

    def motor(self):
        return MotorGatilhos(
            self.cfg,
            self.db,
            self.weather,
            self.frases,
            self.datas,
            agora_fn=lambda: self.agora,
            random_fn=lambda opcoes: opcoes[0],
        )

    def ctx(self):
        return ContextoGatilho(
            pergunta="Explique a teoria da relatividade com detalhes",
            reasoning=True,
            espera_estimada_s=5.0,
        )

    def test_prioridade_data_clima_hora_espera(self):
        motor = self.motor()
        g1 = motor.proximo(self.ctx(), 0)
        self.assertEqual(g1.categoria, "datas")
        self.assertIn("Natal", g1.frase)
        g2 = motor.proximo(self.ctx(), 1)
        self.assertEqual(g2.categoria, "clima")
        self.assertIn("23 graus", g2.frase)
        g3 = motor.proximo(self.ctx(), 2)
        self.assertEqual(g3.categoria, "hora")
        g4 = motor.proximo(self.ctx(), 3)
        self.assertEqual(g4.categoria, "espera")
        self.assertIn(g4.frase, ("A", "B"))

    def test_sem_repeticao(self):
        # Isola a categoria "espera": sem data/clima/hora, a rotação é testável.
        (self.cfg.config_dir / "frases.json").write_text(
            __import__("json").dumps(
                {"espera": {"cooldown_s": 0, "sem_repeticao": 2, "frases": ["A", "B"]}}
            ),
            encoding="utf-8",
        )
        (self.cfg.config_dir / "datas.json").write_text("{}", encoding="utf-8")
        self.weather = ClimaFake(None)
        motor = self.motor()
        vistos = []
        for i in range(3):
            g = motor.proximo(self.ctx(), i)
            self.assertIsNotNone(g)
            vistos.append(g.frase)
        self.assertEqual(set(vistos[:2]), {"A", "B"})

    def test_cooldown_bloqueia(self):
        self.frases = JsonFile(self.cfg.config_dir / "frases.json", {})
        frases = self.frases.dados()
        frases = {"espera": {"cooldown_s": 999, "sem_repeticao": 2, "frases": ["A", "B"]}}
        (self.cfg.config_dir / "frases.json").write_text(__import__("json").dumps(frases), encoding="utf-8")
        motor = self.motor()
        self.assertIsNotNone(motor.proximo(self.ctx(), 0))
        self.assertIsNone(motor.proximo(self.ctx(), 1))

    def test_nao_dispara_sem_espera_real(self):
        motor = self.motor()
        ctx = ContextoGatilho(pergunta="Oi", espera_estimada_s=0.1)
        self.assertFalse(motor.elegivel(ctx))
        ctx2 = ContextoGatilho(pergunta="Oi", busca_web=True, espera_estimada_s=5.0)
        self.assertTrue(motor.elegivel(ctx2))


if __name__ == "__main__":
    unittest.main()
