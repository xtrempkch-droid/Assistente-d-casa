"""Testes de áudio local (fila), despacho e armazenamento de turnos."""

from __future__ import annotations

import struct
import tempfile
import unittest
import wave
from pathlib import Path

from assistente.audio import DespachanteAudio, FilaAudioLocal, normalizar_modo
from assistente.config import Config
from assistente.server import Turnos


def gerar_wav(caminho: Path, segundos: float = 0.05, taxa: int = 8000) -> Path:
    caminho.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(caminho), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(taxa)
        wav.writeframes(struct.pack("<h", 0) * int(taxa * segundos))
    return caminho


def cfg_audio(tmp: str, **audio) -> Config:
    dados = {
        "caminhos": {"memoria": "/memoria"},
        "audio": {"aplay": "/bin/true", "alsa_device": "default", "fila_max": 4, "barge_in": True},
        "servidor": {"retencao_turnos_s": 60, "max_audio_mb_por_turno": 1},
        "tts": {"engines": {}},
        "gatilhos": {},
        "cache": {},
    }
    dados["audio"].update(audio)
    return Config(dados, memoria_override=tmp)


class TestModos(unittest.TestCase):
    def test_normalizacao(self):
        self.assertEqual(normalizar_modo("rede"), "network")
        self.assertEqual(normalizar_modo("alsa"), "local")
        self.assertEqual(normalizar_modo("xyz", "network"), "network")
        self.assertEqual(normalizar_modo(None, "none"), "none")


class TestFilaLocal(unittest.TestCase):
    def test_ordem_e_aguardar(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = cfg_audio(tmp)
            cfg.garantir_diretorios()
            a = gerar_wav(cfg.tmp_dir / "a.wav")
            b = gerar_wav(cfg.tmp_dir / "b.wav")
            fila = FilaAudioLocal(cfg)
            self.assertTrue(fila.disponivel)
            self.assertTrue(fila.enfileirar(a))
            self.assertTrue(fila.enfileirar(b))
            self.assertTrue(fila.aguardar(timeout=3.0))
            fila.parar_tudo()
            fila.fechar()

    def test_aplay_ausente(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = cfg_audio(tmp, aplay="/caminho/inexistente")
            fila = FilaAudioLocal(cfg)
            self.assertFalse(fila.disponivel)
            self.assertFalse(fila.enfileirar(Path("/tmp/x.wav")))
            fila.fechar()


class TestDespachante(unittest.TestCase):
    def test_rede_publica_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = cfg_audio(tmp)
            cfg.garantir_diretorios()
            wav = gerar_wav(cfg.tmp_dir / "a.wav")
            despachante = DespachanteAudio(cfg)
            registros = []
            despachante.configurar_registrador(
                lambda turno, seq, caminho: registros.append((turno, seq, caminho)) or "url/%d" % seq
            )
            modo = despachante.iniciar_turno("network")
            self.assertEqual(modo, "network")
            url = despachante.entregar(wav, "a" * 32, 0, modo)
            self.assertEqual(url, "url/0")
            self.assertEqual(len(registros), 1)
            despachante.fechar()


class TestTurnos(unittest.TestCase):
    def test_registrar_e_validar(self):
        with tempfile.TemporaryDirectory() as tmp:
            raiz = Path(tmp) / "turnos"
            turnos = Turnos(raiz, retencao_s=60, max_bytes=1024 * 1024)
            origem = gerar_wav(Path(tmp) / "origem.wav")
            turno = "b" * 32
            url = turnos.registrar(turno, 0, origem)
            self.assertEqual(url, "/v1/audio/%s/0000.wav" % turno)
            caminho = turnos.caminho(turno, "0000.wav")
            self.assertIsNotNone(caminho)
            self.assertEqual(caminho.read_bytes(), origem.read_bytes())
            self.assertIsNone(turnos.caminho(turno, "../../etc/passwd"))
            self.assertIsNone(turnos.caminho("../../etc", "0000.wav"))
            self.assertIsNone(turnos.caminho("c" * 32, "0000.wav"))
            turnos.limpar()


if __name__ == "__main__":
    unittest.main()
