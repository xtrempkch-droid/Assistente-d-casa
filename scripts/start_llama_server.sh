#!/usr/bin/env bash
# =============================================================================
# start_llama_server.sh - sobe o llama-server preso aos núcleos de llama.cpp.
#
# Regras do AGENTS.md aplicadas aqui (perfil padrão xeon-e5-2673v3):
#   * taskset -c 0-7 (8 núcleos físicos, sem hyper-threads 12-23);
#   * --mlock (modelo travado na RAM; LimitMEMLOCK=infinity no systemd);
#   * --cache-prompt (reaproveita o prefixo do prompt entre turnos);
#   * -t 8 coerente com os 8 núcleos;
#   * escuta apenas em 127.0.0.1 (o orquestrador é o único cliente).
#
# A topologia NÃO é fixa: /etc/assistente/cpu.env (gerado no build a partir de
# config/hardware.json) define ASSISTENTE_LLAMA_CPUS e ASSISTENTE_LLAMA_THREADS.
# Sem esse arquivo, valem os defaults do AGENTS.md.
#
# O modelo é sempre /models/ativo.gguf (symlink), permitindo troca atômica
# sem editar este script. Parâmetros vêm de /memoria/config/config.json.
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

CONFIG="${ASSISTENTE_CONFIG:-/memoria/config/config.json}"
MODELOS="${ASSISTENTE_MODELOS:-/models}"
BINARIO="${ASSISTENTE_LLAMA_BIN:-/models/llama-server}"
CPU_ENV="${ASSISTENTE_CPU_ENV:-/etc/assistente/cpu.env}"
LOG_DIR="${ASSISTENTE_LOG_DIR:-/memoria/log}"

# Perfil de CPU resolvido no build (isolcpus/affinity/threads).
# shellcheck disable=SC1090  # arquivo gerado; pode não existir na bancada
[[ -r "$CPU_ENV" ]] && . "$CPU_ENV"

CPUS="${ASSISTENTE_LLAMA_CPUS:-0-7}"

log(){ printf '[llama %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
morrer(){ printf '[llama %s] ERRO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

[[ -r "$CONFIG" ]] || morrer "config não encontrado: $CONFIG"
[[ -x "$BINARIO" ]] || morrer "llama-server não encontrado/executável em $BINARIO"
[[ -r "$MODELOS/ativo.gguf" ]] || morrer "modelo ausente: $MODELOS/ativo.gguf"

# Lê uma chave dotted do config.json sem depender de jq (Python stdlib).
cfg() {
    python3 - "$CONFIG" "$1" <<'PY'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        valor = json.load(fh)
    for parte in sys.argv[2].split("."):
        valor = valor[parte]
    if isinstance(valor, bool):
        print("true" if valor else "false")
    elif isinstance(valor, (int, float, str)):
        print(valor)
    else:
        print(json.dumps(valor, ensure_ascii=False))
except Exception as exc:  # chave ausente: usa default do chamador
    print("", file=sys.stderr)
    sys.exit(1)
PY
}

valor_ou() {  # valor_ou <chave> <default>
    cfg "$1" 2>/dev/null || printf '%s' "$2"
}

HOST="127.0.0.1"
PORTA="$(valor_ou llama.port 8080)"
THREADS="${ASSISTENTE_LLAMA_THREADS:-$(valor_ou llama.threads 8)}"
CTX="$(valor_ou llama.ctx 4096)"
MLOCK="$(valor_ou llama.mlock true)"
CACHE_PROMPT="$(valor_ou llama.cache_prompt true)"
ARGS_EXTRAS="$(valor_ou llama.args_extras '[]')"

ARGS=(
    --model "$MODELOS/ativo.gguf"
    --host "$HOST"
    --port "$PORTA"
    --threads "$THREADS"
    --threads-batch "$THREADS"
    --ctx-size "$CTX"
    --batch-size 512
    --ubatch-size 512
    --parallel 1
    --no-warmup
)
if [[ "$MLOCK" == "true" ]]; then
    ARGS+=(--mlock)
fi
if [[ "$CACHE_PROMPT" == "true" ]]; then
    ARGS+=(--cache-prompt)
fi

# args_extras permite habilitar flags específicas do binário (ex.: --jinja)
# sem alterar este script. Formato JSON: ["--jinja","--flash-attn"].
mapfile -t EXTRAS < <(python3 - "$ARGS_EXTRAS" <<'PY'
import json, sys
try:
    for item in json.loads(sys.argv[1]):
        print(item)
except Exception:
    pass
PY
)
if (( ${#EXTRAS[@]} > 0 )); then
    ARGS+=("${EXTRAS[@]}")
fi

if [[ -d "$LOG_DIR" && -w "$LOG_DIR" ]]; then
    # O journald captura stdout/stderr; este arquivo guarda a causa do último
    # crash para diagnóstico rápido em bancada.
    ULTIMO_ERR="$LOG_DIR/llama.ultimo.err"
else
    ULTIMO_ERR="/tmp/llama.ultimo.err"
fi

log "modelo: $(readlink -f "$MODELOS/ativo.gguf")"
log "porta: $HOST:$PORTA | threads: $THREADS | ctx: $CTX | mlock: $MLOCK | cache-prompt: $CACHE_PROMPT"
log "afinidade: taskset -c $CPUS"

cd "$MODELOS"
set +e
taskset -c "$CPUS" "$BINARIO" "${ARGS[@]}" 2> >(tee -a "$ULTIMO_ERR" >&2)
status=$?
set -e
exit "$status"
