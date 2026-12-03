#!/usr/bin/env bash
# =============================================================================
# start_assistant.sh - sobe o orquestrador Python (stdlib) no núcleo de serviço.
#
# * taskset -c 11: CPU de serviço (SO, rede, SSH, ALSA, SQLite, orquestrador);
#   o número vem de /etc/assistente/cpu.env (perfil de config/hardware.json),
#   com 11 como default do AGENTS.md para o Xeon E5-2673 v3;
# * Python do sistema, sem venv e sem pip (regra do projeto);
# * aguarda opcionalmente /health do llama.cpp antes de iniciar;
# * não usa PulseAudio/PipeWire: ALSA via aplay é chamado pelo Python.
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

RAIZ="${ASSISTENTE_ROOT:-/opt/assistente}"
CONFIG="${ASSISTENTE_CONFIG:-/memoria/config/config.json}"
CPU_ENV="${ASSISTENTE_CPU_ENV:-/etc/assistente/cpu.env}"
# shellcheck disable=SC1090  # arquivo gerado; pode não existir na bancada
[[ -r "$CPU_ENV" ]] && . "$CPU_ENV"
CPU="${ASSISTENTE_ORQUESTRADOR_CPU:-11}"
ESPERAR_LLAMA="${ASSISTENTE_ESPERAR_LLAMA:-1}"
TIMEOUT_LLAMA="${ASSISTENTE_TIMEOUT_LLAMA:-90}"

log(){ printf '[assistente %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
morrer(){ printf '[assistente %s] ERRO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

[[ -d "$RAIZ" ]] || morrer "raiz do projeto ausente: $RAIZ"
[[ -r "$CONFIG" ]] || morrer "config ausente: $CONFIG"
command -v taskset >/dev/null 2>&1 || morrer "taskset não encontrado (util-linux)"

PORT_LLAMA="$(python3 - "$CONFIG" <<'PY'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        url = json.load(fh).get("llama", {}).get("base_url", "http://127.0.0.1:8080")
    print(url.rstrip("/"))
except Exception:
    print("http://127.0.0.1:8080")
PY
)"

if [[ "$ESPERAR_LLAMA" == "1" && ! -r "${ASSISTENTE_MODELOS:-/models}/ativo.gguf" ]]; then
    log "modelo ausente em ${ASSISTENTE_MODELOS:-/models}/ativo.gguf; não vou aguardar o llama.cpp"
    ESPERAR_LLAMA=0
fi

if [[ "$ESPERAR_LLAMA" == "1" ]] && ! command -v curl >/dev/null 2>&1; then
    log "AVISO: curl ausente; não é possível aguardar o llama.cpp"
    ESPERAR_LLAMA=0
fi

if [[ "$ESPERAR_LLAMA" == "1" ]]; then
    log "aguardando llama.cpp em $PORT_LLAMA/health (até ${TIMEOUT_LLAMA}s)"
    limite=$((SECONDS + TIMEOUT_LLAMA))
    until curl -fsS --max-time 2 "$PORT_LLAMA/health" >/dev/null 2>&1; do
        if (( SECONDS >= limite )); then
            log "AVISO: llama.cpp ainda não respondeu; o orquestrador vai degradar com elegância"
            break
        fi
        sleep 1
    done
    if curl -fsS --max-time 2 "$PORT_LLAMA/health" >/dev/null 2>&1; then
        log "llama.cpp pronto"
    fi
fi

cd "$RAIZ"
export PYTHONPATH="$RAIZ/orchestrator${PYTHONPATH:+:$PYTHONPATH}"
export PYTHONUNBUFFERED=1
export PYTHONDONTWRITEBYTECODE=1
export ASSISTENTE_CONFIG="$CONFIG"

log "iniciando orquestrador no CPU $CPU"
exec taskset -c "$CPU" /usr/bin/python3 -m assistente.main serve --config "$CONFIG"
