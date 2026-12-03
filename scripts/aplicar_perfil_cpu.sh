#!/usr/bin/env bash
# =============================================================================
# aplicar_perfil_cpu.sh - grava a topologia de CPU escolhida dentro de um root.
#
# A partir de config/hardware.json (via scripts/perfil_cpu.py) gera:
#   etc/assistente/cpu.env            variáveis usadas pelos scripts de start
#   etc/assistente/kernel-cmdline.txt parâmetros de kernel para o GRUB
#   etc/assistente/perfil.txt         resumo legível (auditoria)
#   etc/systemd/system/<unit>.d/20-cpu.conf   CPUAffinity de cada serviço
#
# O root de destino é o palco do SquashFS durante o build (build_squashfs.sh)
# ou "/" em uma instalação Debian mutável. Em sistema imutável os drop-ins
# precisam ser gravados AQUI (build), porque /etc é somente leitura em runtime.
#
# Uso:
#   ./aplicar_perfil_cpu.sh --root build/estagio
#   ./aplicar_perfil_cpu.sh --root / --perfil desktop-8c
#   ./aplicar_perfil_cpu.sh --perfil auto --somente-cmdline
#   ./aplicar_perfil_cpu.sh --root /tmp/x --dry-run
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

AQUI="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$AQUI/.." && pwd)"
ROOT="/"
CONFIG="${ASSISTENTE_HARDWARE:-$REPO/config/hardware.json}"
PERFIL="${ASSISTENTE_CPU_PERFIL:-}"
SYSFS="${ASSISTENTE_SYSFS:-/sys}"
DRY=0
SOMENTE_CMDLINE=0

log(){ printf '[cpu %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
morrer(){ printf '[cpu %s] ERRO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

uso() { sed -n '2,/^set -euo pipefail/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --root) ROOT="$2"; shift 2 ;;
        --perfil) PERFIL="$2"; shift 2 ;;
        --config) CONFIG="$2"; shift 2 ;;
        --sysfs) SYSFS="$2"; shift 2 ;;
        --somente-cmdline) SOMENTE_CMDLINE=1; shift ;;
        --dry-run) DRY=1; shift ;;
        -h|--help) uso; exit 0 ;;
        *) morrer "argumento desconhecido: $1 (use --help)" ;;
    esac
done

[[ -r "$CONFIG" ]] || morrer "hardware.json não encontrado: $CONFIG"
[[ -d "$ROOT" ]] || morrer "root inexistente: $ROOT"
command -v python3 >/dev/null 2>&1 || morrer "python3 não encontrado"

RESOLVEDOR="$AQUI/perfil_cpu.py"
[[ -r "$RESOLVEDOR" ]] || morrer "resolvedor ausente: $RESOLVEDOR"

args=(--config "$CONFIG" --sysfs "$SYSFS")
[[ -n "$PERFIL" ]] && args+=(--perfil "$PERFIL")

# shellcheck disable=SC1090  # saída gerada por perfil_cpu.py, não um arquivo fixo
CPU_ENV="$(python3 "$RESOLVEDOR" shell "${args[@]}")"
CMDLINE="$(python3 "$RESOLVEDOR" cmdline "${args[@]}")"

if [[ $SOMENTE_CMDLINE -eq 1 ]]; then
    printf '%s\n' "$CMDLINE"
    exit 0
fi

# Carrega os valores resolvidos (ASSISTENTE_LLAMA_CPUS, ...).
eval "$CPU_ENV"

DEST="$ROOT/etc/assistente"
log "perfil: $ASSISTENTE_CPU_PERFIL (${ASSISTENTE_NUCLEOS_FISICOS} núcleos físicos)"
log "llama.cpp: CPUs $ASSISTENTE_LLAMA_CPUS ($ASSISTENTE_LLAMA_THREADS threads)"
log "TTS: CPUs $ASSISTENTE_TTS_CPUS | orquestrador: CPU $ASSISTENTE_ORQUESTRADOR_CPU"
log "kernel: $CMDLINE"

if [[ $DRY -eq 1 ]]; then
    log "dry-run: nada gravado em $DEST"
    exit 0
fi

install -d -m 0755 "$DEST"
printf '# Gerado por scripts/aplicar_perfil_cpu.sh a partir de config/hardware.json.\n%s\n' \
    "$CPU_ENV" > "$DEST/cpu.env"
chmod 0644 "$DEST/cpu.env"

printf '%s\n' "$CMDLINE" > "$DEST/kernel-cmdline.txt"
chmod 0644 "$DEST/kernel-cmdline.txt"

cat > "$DEST/perfil.txt" <<EOF
perfil:            $ASSISTENTE_CPU_PERFIL
núcleos físicos:   $ASSISTENTE_NUCLEOS_FISICOS
llama.cpp:         CPUs $ASSISTENTE_LLAMA_CPUS ($ASSISTENTE_LLAMA_THREADS threads)
TTS (Kokoro/Piper): CPUs $ASSISTENTE_TTS_CPUS
orquestrador/SO:   CPU $ASSISTENTE_ORQUESTRADOR_CPU
governador:        $ASSISTENTE_GOVERNADOR
isolados no kernel: $ASSISTENTE_CPU_ISOLADAS
cmdline:           $CMDLINE

Alterar a topologia exige regravar a imagem (o /etc é somente leitura):
edite config/hardware.json e rode build/build_squashfs.sh ou o workflow
"Instalador USB" novamente. Ver docs/HARDWARE.md.
EOF
chmod 0644 "$DEST/perfil.txt"

# -- drop-ins de CPUAffinity --------------------------------------------------
# O systemd não lê JSON: o perfil vira drop-in no momento do build.
dropin() {  # dropin <unidade> <cpus>
    local unidade="$1" cpus="$2" dir arquivo
    dir="$ROOT/etc/systemd/system/$unidade.d"
    # Só grava se a unidade existir no root de destino (evita lixo em /etc).
    local existe=0
    for base in "$ROOT/etc/systemd/system" "$ROOT/lib/systemd/system" \
                "$ROOT/usr/lib/systemd/system"; do
        [[ -e "$base/$unidade" ]] && existe=1 && break
    done
    if [[ $existe -eq 0 ]]; then
        log "unidade $unidade ausente em $ROOT; drop-in ignorado"
        return 0
    fi
    install -d -m 0755 "$dir"
    arquivo="$dir/20-cpu.conf"
    cat > "$arquivo" <<EOF
# Gerado por scripts/aplicar_perfil_cpu.sh (perfil $ASSISTENTE_CPU_PERFIL).
# Não edite à mão: a topologia vem de config/hardware.json e é gravada no build.
[Service]
CPUAffinity=$cpus
EOF
    chmod 0644 "$arquivo"
    log "drop-in: /etc/systemd/system/$unidade.d/20-cpu.conf (CPUAffinity=$cpus)"
}

dropin assistente-llama.service "$ASSISTENTE_LLAMA_CPUS"
dropin assistente-tts.service "$ASSISTENTE_TTS_CPUS"
dropin assistente.service "$ASSISTENTE_ORQUESTRADOR_CPU"

log "perfil aplicado em $DEST"
