"""Testes de limpeza PT-BR, filtro <think> e segmentação de frases."""

from __future__ import annotations

import unittest

from assistente.text_utils import (
    FiltroThink,
    SegmentadorFrases,
    dividir_em_blocos,
    extrair_texto_visivel,
    limpar_markdown,
    limpar_para_tts,
    numero_para_palavras,
)


class TestNumeros(unittest.TestCase):
    def test_basicos(self):
        self.assertEqual(numero_para_palavras(0), "zero")
        self.assertEqual(numero_para_palavras(21), "vinte e um")
        self.assertEqual(numero_para_palavras(100), "cem")
        self.assertEqual(numero_para_palavras(101), "cento e um")
        self.assertEqual(numero_para_palavras(1000), "mil")
        self.assertEqual(numero_para_palavras(2026), "dois mil e vinte e seis")
        self.assertIn("um milhão", numero_para_palavras(1_000_000))

    def test_moeda_hora_percentual(self):
        self.assertEqual(
            limpar_para_tts("R$ 10,00"),
            "dez reais",
        )
        self.assertIn("quatorze horas e trinta minutos", limpar_para_tts("14h30"))
        self.assertIn("vinte e cinco por cento", limpar_para_tts("25%"))
        self.assertIn("três vírgula um quatro", limpar_para_tts("3,14"))

    def test_sigla_nao_come_palavra(self):
        texto = limpar_para_tts("São 8 horas e 46 minutos.")
        self.assertIn("minutos", texto)
        self.assertNotIn("mínimoutos", texto)


class TestMarkdown(unittest.TestCase):
    def test_remove_formatacao(self):
        texto = limpar_markdown("## Título\n**Negrito** e *itálico* [link](http://x)\n- item")
        self.assertNotIn("**", texto)
        self.assertNotIn("#", texto)
        self.assertNotIn("http", texto)
        self.assertIn("Título", texto)
        self.assertIn("Negrito", texto)
        self.assertIn("link", texto)

    def test_limpeza_completa(self):
        texto = limpar_para_tts("### Oi!\n- Custa R$ 1.234,56\n- 25% de desconto")
        self.assertIn("mil duzentos e trinta e quatro reais", texto)
        self.assertIn("vinte e cinco por cento", texto)
        self.assertNotIn("#", texto)
        self.assertNotIn("-", texto.split()[0])


class TestFiltroThink(unittest.TestCase):
    def test_tag_partida_entre_chunks(self):
        filtro = FiltroThink()
        saida = "".join(
            filtro.feed(p)
            for p in ["Vou pensar. <thi", "nk>segredo</thi", "nk> Resposta: 42."]
        )
        self.assertEqual(saida, "Vou pensar.  Resposta: 42.")
        self.assertEqual(filtro.flush(), "")

    def test_multiplos_blocos(self):
        filtro = FiltroThink()
        texto = "<think>a</think>Um. <thinking>b</thinking>Dois. <reasoning>c</reasoning>Três."
        saida = filtro.feed(texto) + filtro.flush()
        self.assertEqual(saida, "Um. Dois. Três.")

    def test_sem_fechamento(self):
        filtro = FiltroThink()
        self.assertEqual(filtro.feed("Olá <think>segredo"), "Olá ")
        self.assertEqual(filtro.flush(), "")

    def test_fechamento_orfao(self):
        filtro = FiltroThink()
        self.assertEqual(filtro.feed("A</think>B"), "AB")

    def test_extrair_texto_visivel(self):
        self.assertEqual(extrair_texto_visivel("<think>x</think>Oi"), "Oi")


class TestSegmentador(unittest.TestCase):
    def test_abreviacoes_e_iniciais(self):
        seg = SegmentadorFrases(min_chars=1)
        frases = seg.feed("O Sr. Silva chegou. J. Pedro saiu. Fim.")
        frases.extend(seg.flush())
        self.assertEqual(
            frases,
            ["O Sr. Silva chegou.", "J. Pedro saiu.", "Fim."],
        )

    def test_streaming_e_flush(self):
        seg = SegmentadorFrases(min_chars=8)
        emitidas = []
        for pedaco in ["Primeira frase. Segun", "da frase. Terceira"]:
            emitidas.extend(seg.feed(pedaco))
        emitidas.extend(seg.flush())
        self.assertEqual(
            emitidas,
            ["Primeira frase.", "Segunda frase.", "Terceira"],
        )

    def test_max_chars_forca_corte(self):
        seg = SegmentadorFrases(min_chars=1, max_chars=60)
        frases = seg.feed("palavra " * 40)
        self.assertTrue(frases)
        self.assertTrue(all(len(f) <= 60 for f in frases))

    def test_dividir_blocos(self):
        texto = "Uma frase curta. " * 20
        blocos = dividir_em_blocos(texto, 80)
        self.assertTrue(blocos)
        self.assertTrue(all(len(b) <= 80 for b in blocos))
        self.assertEqual(" ".join(blocos).replace("  ", " ").strip(), texto.strip())


if __name__ == "__main__":
    unittest.main()
