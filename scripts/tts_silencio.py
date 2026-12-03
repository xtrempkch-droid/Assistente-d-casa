#!/usr/bin/env python3
"""Motor de TTS de bancada: gera silêncio WAV proporcional ao texto.

NÃO use em produção. Ele existe para testar todo o pipeline (fila, cache,
rede, latência) em máquinas sem Kokoro/Piper. Ative no config.json:

    "tts": {
      "motor_primario": "silencio",
      "fallback": "silencio",
      "engines": {
        "silencio": {
          "enabled": true,
          "modo": "command",
          "input": "file",
          "command": ["/usr/bin/python3",
                      "/opt/assistente/scripts/tts_silencio.py",
                      "{text_file}", "{out_wav}"],
          "voice": "teste"
        }
      }
    }

Contrato: lê UTF-8 de argv[1], escreve WAV PCM 16-bit mono 24 kHz em argv[2].
"""

from __future__ import annotations

import struct
import sys
import wave
from pathlib import Path


def main(argv: list) -> int:
    if len(argv) != 3:
        print("uso: tts_silencio.py <texto.txt> <saida.wav>", file=sys.stderr)
        return 2
    origem, destino = Path(argv[1]), Path(argv[2])
    try:
        texto = origem.read_text(encoding="utf-8")
    except OSError as exc:
        print("erro lendo texto: %s" % exc, file=sys.stderr)
        return 1
    # ~45 ms por caractere, com piso e teto: suficiente para medir filas.
    duracao = min(6.0, max(0.35, len(texto) * 0.045))
    taxa = 24000
    quadros = int(taxa * duracao)
    destino.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(destino), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(taxa)
        wav.writeframes(struct.pack("<h", 0) * quadros)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
