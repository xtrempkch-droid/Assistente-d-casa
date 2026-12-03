#!/usr/bin/env bash
# =============================================================================
# check_audio.sh - valida a saída ALSA local (sem PulseAudio/PipeWire).
#
# Lista as placas e toca um tom suave de 440 Hz por 1 s no dispositivo ALSA
# configurado. Use antes de culpar o TTS.
#
# Uso:
#   ./check_audio.sh                 # lista e toca em "default"
#   ./check_audio.sh --list          # só lista
#   ./check_audio.sh --device plughw:1,0 --duration 2
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

DISPOSITIVO="${ASSISTENTE_ALSA_DEVICE:-default}"
DURACAO=1
TOCAR=1

while [[ $# -gt 0 ]]; do
    case "$1" in
        --device)   DISPOSITIVO="$2"; shift 2 ;;
        --duration) DURACAO="$2"; shift 2 ;;
        --list)     TOCAR=0; shift ;;
        -h|--help)
            sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'
            exit 0 ;;
        *) echo "argumento desconhecido: $1" >&2; exit 2 ;;
    esac
done

command -v aplay >/dev/null 2>&1 || { echo "aplay não encontrado (pacote alsa-utils)" >&2; exit 1; }

echo "=== placas de som ==="
aplay -l || true
echo
echo "=== dispositivos PCM ==="
aplay -L 2>/dev/null | head -40 || true

[[ "$TOCAR" -eq 1 ]] || exit 0

TMP="$(mktemp --suffix=.wav)"
trap 'rm -f "$TMP"' EXIT

python3 - "$TMP" "$DURACAO" <<'PY'
import math
import struct
import sys
import wave

caminho, duracao = sys.argv[1], float(sys.argv[2])
taxa = 48000
total = int(taxa * duracao)
fade = int(taxa * 0.03)
with wave.open(caminho, "wb") as wav:
    wav.setnchannels(1)
    wav.setsampwidth(2)
    wav.setframerate(taxa)
    quadros = bytearray()
    for i in range(total):
        amp = 0.22
        if i < fade:
            amp *= i / fade
        elif i > total - fade:
            amp *= max(0.0, (total - i) / fade)
        amostra = int(32767 * amp * math.sin(2 * math.pi * 440 * i / taxa))
        quadros += struct.pack("<h", amostra)
    wav.writeframes(bytes(quadros))
print("tom gerado:", caminho)
PY

echo "tocando em ALSA '$DISPOSITIVO'..."
aplay -q -D "$DISPOSITIVO" "$TMP"
echo "OK: áudio local funcional"
