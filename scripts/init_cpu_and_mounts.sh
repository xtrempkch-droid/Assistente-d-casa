#!/usr/bin/env bash
# =============================================================================
# init_cpu_and_mounts.sh - prepara a bancada/produção a cada boot.
#
# Responsabilidades (idempotentes):
#   1. governador de CPU = performance e THP = madvise;
#   2. montagem/validação de /memoria (ext4, noatime) e /models;
#   3. criação da árvore RW em /memoria e permissões do usuário do serviço;
#   4. bootstrap dos JSON editáveis (config/frases/datas) sem sobrescrever;
#   5. criação/migração do SQLite (WAL + FTS5) via `assistente.main initdb`.
#
# Uso:
#   sudo ./scripts/init_cpu_and_mounts.sh            # produção
#   sudo ./scripts/init_cpu_and_mounts.sh --seed     # + fatos de exemplo
#   ./scripts/init_cpu_and_mounts.sh --bench         # bancada, sem root/mount
#
# Em produção é chamado por assistente-init.service (Type=oneshot, Before=...).
# Falhas de hardware/montagem não abortam o boot: viram avisos, para que o SSH
# continue disponível para manutenção.
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

RAIZ="${ASSISTENTE_ROOT:-/opt/assistente}"
# Bancada: se /opt/assistente não existe, usa a raiz do próprio repositório.
if [[ ! -d "$RAIZ" ]]; then
    RAIZ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
fi
MEMORIA="${ASSISTENTE_MEMORIA:-/memoria}"
MODELOS="${ASSISTENTE_MODELOS:-/models}"
USUARIO="${ASSISTENTE_USER:-assistente}"
CPU_ENV="${ASSISTENTE_CPU_ENV:-/etc/assistente/cpu.env}"
# shellcheck disable=SC1090  # arquivo gerado no build; ausente na bancada
[[ -r "$CPU_ENV" ]] && . "$CPU_ENV"
GOVERNADOR="${ASSISTENTE_GOVERNADOR:-${ASSISTENTE_GOVERNOR:-performance}}"
MODO_BANCADA=0
APLICAR_SEED=0

log()  { printf '[init %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
aviso(){ printf '[init %s] AVISO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
erro() { printf '[init %s] ERRO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
morrer(){ erro "$*"; exit 1; }

uso() {
    sed -n '2,26p' "$0" | sed 's/^# \{0,1\}//'
}

for arg in "$@"; do
    case "$arg" in
        --bench)  MODO_BANCADA=1 ;;
        --seed)   APLICAR_SEED=1 ;;
        -h|--help) uso; exit 0 ;;
        *) morrer "argumento desconhecido: $arg (use --help)" ;;
    esac
done

if [[ $MODO_BANCADA -eq 0 && $EUID -ne 0 ]]; then
    morrer "rode como root (ou use --bench para testar sem privilégios)"
fi
[[ -d "$RAIZ" ]] || morrer "raiz do projeto não encontrada: $RAIZ"

# -----------------------------------------------------------------------------
# 1. CPU: governador e THP
# -----------------------------------------------------------------------------
configurar_cpu() {
    if [[ ! -d /sys/devices/system/cpu ]]; then
        aviso "/sys/devices/system/cpu ausente (container?). Pulando tuning de CPU."
        return 0
    fi

    local cpus=0
    local cpu governador_atual
    for cpu in /sys/devices/system/cpu/cpu[0-9]*; do
        [[ -r "$cpu/online" && "$(cat "$cpu/online")" == "0" ]] && continue
        if [[ -w "$cpu/cpufreq/scaling_governor" ]]; then
            governador_atual="$(cat "$cpu/cpufreq/scaling_governor")"
            if [[ "$governador_atual" != "$GOVERNADOR" ]]; then
                printf '%s' "$GOVERNADOR" > "$cpu/cpufreq/scaling_governor" 2>/dev/null || true
            fi
            cpus=$((cpus + 1))
        fi
        # Preferência de energia (intel_pstate/HWP); ausente em muitos Xeons.
        if [[ -w "$cpu/cpufreq/energy_performance_preference" ]]; then
            printf 'performance' > "$cpu/cpufreq/energy_performance_preference" 2>/dev/null || true
        fi
    done
    log "governador '$GOVERNADOR' aplicado em $cpus CPUs"

    if [[ -w /sys/kernel/mm/transparent_hugepage/enabled ]]; then
        printf 'madvise' > /sys/kernel/mm/transparent_hugepage/enabled 2>/dev/null || true
        log "THP = madvise"
    fi

    # Diagnóstico de isolamento (não falha se o kernel não tiver os parâmetros).
    local isolados
    isolados="$(cat /sys/devices/system/cpu/isolated 2>/dev/null || true)"
    if [[ -z "$isolados" ]]; then
        aviso "nenhum CPU isolado; confira ${ASSISTENTE_CMDLINE_KERNEL:-isolcpus=...} em /proc/cmdline (válido só após reboot)"
    else
        log "CPUs isoladas: $isolados"
    fi
}

# -----------------------------------------------------------------------------
# 2. Montagens
# -----------------------------------------------------------------------------
montar_memoria() {
    if findmnt -rn -o TARGET "$MEMORIA" >/dev/null 2>&1; then
        log "$MEMORIA já está montado"
    elif [[ $MODO_BANCADA -eq 1 ]]; then
        aviso "modo bancada: $MEMORIA não é ponto de montagem (ok para testes)"
    elif grep -qsE "[[:space:]]${MEMORIA}[[:space:]]" /etc/fstab; then
        log "montando $MEMORIA via fstab"
        mount "$MEMORIA" || aviso "falha ao montar $MEMORIA; seguindo em modo degradado"
    else
        aviso "$MEMORIA não está no fstab; crie a entrada conforme boot/fstab.example"
    fi

    if findmnt -rn -o TARGET "$MEMORIA" >/dev/null 2>&1; then
        local fstype opts
        fstype="$(findmnt -rn -o FSTYPE "$MEMORIA")"
        opts="$(findmnt -rn -o OPTIONS "$MEMORIA")"
        [[ "$fstype" == "ext4" ]] || aviso "$MEMORIA não é ext4 (encontrado: $fstype)"
        [[ "$opts" == *noatime* ]] || aviso "$MEMORIA sem noatime (opções: $opts)"
        log "ponto de montagem $MEMORIA: $fstype [$opts]"
    fi
}

verificar_modelos() {
    [[ -d "$MODELOS" ]] || { aviso "$MODELOS ausente"; return 0; }
    if [[ ! -e "$MODELOS/ativo.gguf" ]]; then
        aviso "$MODELOS/ativo.gguf não existe; rode scripts/swap_gguf.sh <arquivo.gguf>"
        return 0
    fi
    if [[ ! -r "$MODELOS/ativo.gguf" ]]; then
        aviso "sem leitura em $MODELOS/ativo.gguf"
        return 0
    fi
    local alvo
    alvo="$(readlink -f "$MODELOS/ativo.gguf" || true)"
    log "modelo ativo: $alvo ($(du -h "$MODELOS/ativo.gguf" 2>/dev/null | cut -f1))"
}

# -----------------------------------------------------------------------------
# 3. Árvore RW em /memoria
# -----------------------------------------------------------------------------
criar_diretorios() {
    local dono=()
    if id "$USUARIO" >/dev/null 2>&1; then
        dono=(-o "$USUARIO" -g "$USUARIO")
    elif [[ $MODO_BANCADA -eq 0 ]]; then
        aviso "usuário '$USUARIO' não existe; mantendo dono atual"
    fi

    install -d -m 0755 "$MEMORIA"
    local d
    for d in db audio cache log tmp config; do
        install -d -m 0750 "${dono[@]}" "$MEMORIA/$d"
    done
    install -d -m 0750 "${dono[@]}" "$MEMORIA/audio" "$MEMORIA/tmp"
    # Chaves SSH persistentes (o root é imutável; /etc não é gravável).
    install -d -m 0755 "$MEMORIA/etc" "$MEMORIA/etc/ssh" \
        "$MEMORIA/etc/ssh/authorized_keys"
    log "árvore criada: $MEMORIA/{db,audio,cache,log,tmp,config,etc/ssh}"
}

# -----------------------------------------------------------------------------
# 4. Configuração editável (nunca sobrescreve o que o usuário mudou)
# -----------------------------------------------------------------------------
instalar_configs() {
    local origem="$RAIZ/config"
    [[ -d "$origem" ]] || { aviso "pasta $origem ausente"; return 0; }

    local dono=()
    if id "$USUARIO" >/dev/null 2>&1; then
        dono=(-o "$USUARIO" -g "$USUARIO")
    fi

    local src dst nome
    shopt -s nullglob
    for src in "$origem"/*.json; do
        nome="$(basename "$src")"
        dst="$MEMORIA/config/$nome"
        if [[ ! -e "$dst" ]]; then
            install -m 0640 "${dono[@]}" "$src" "$dst"
            log "config instalada: $dst"
        else
            if ! python3 -m json.tool "$dst" >/dev/null 2>&1; then
                erro "JSON inválido em $dst; corrija antes de reiniciar o serviço"
                return 1
            fi
        fi
    done
    shopt -u nullglob
}

# -----------------------------------------------------------------------------
# 5. SQLite (WAL + FTS5) - executado como usuário do serviço
# -----------------------------------------------------------------------------
como_usuario() {
    if [[ $EUID -eq 0 ]] && id "$USUARIO" >/dev/null 2>&1; then
        if command -v runuser >/dev/null 2>&1; then
            runuser -u "$USUARIO" -- "$@"
        else
            su -s /bin/sh "$USUARIO" -c "$(printf '%q ' "$@")"
        fi
    else
        "$@"
    fi
}

inicializar_db() {
    local cfg="$MEMORIA/config/config.json"
    local schema="$RAIZ/db/schema.sql"
    [[ -r "$cfg" ]] || { aviso "config ausente: $cfg; pulando initdb"; return 0; }
    [[ -r "$schema" ]] || { aviso "schema ausente: $schema; pulando initdb"; return 0; }

    local args=(python3 -m assistente.main initdb --config "$cfg" --schema "$schema")
    if [[ $APLICAR_SEED -eq 1 && -r "$RAIZ/db/seed.sql" ]]; then
        args+=(--seed)
    fi

    log "inicializando SQLite (WAL + FTS5)"
    if ( cd "$RAIZ" && como_usuario env PYTHONPATH="$RAIZ/orchestrator" PYTHONDONTWRITEBYTECODE=1 "${args[@]}" ); then
        log "SQLite pronto"
    else
        erro "falha ao inicializar o SQLite; o serviço não vai operar sem banco"
    fi
}

# -----------------------------------------------------------------------------
# 6. sysctl (somente produção e se o arquivo do pacote existir)
# -----------------------------------------------------------------------------
aplicar_sysctl() {
    [[ $MODO_BANCADA -eq 1 ]] && return 0
    if [[ -r /etc/sysctl.d/99-assistente.conf ]]; then
        sysctl -q -p /etc/sysctl.d/99-assistente.conf || aviso "falha ao aplicar sysctl"
        log "sysctl aplicado"
    fi
}

# -----------------------------------------------------------------------------
# Execução
# -----------------------------------------------------------------------------
log "raiz=$RAIZ memoria=$MEMORIA modelos=$MODELOS usuário=$USUARIO"

if [[ $MODO_BANCADA -eq 0 ]]; then
    configurar_cpu
    montar_memoria
    aplicar_sysctl
else
    log "modo bancada: pulando CPU/mount/sysctl"
fi

verificar_modelos
criar_diretorios
instalar_configs || true
inicializar_db

log "pronto. Próximo passo: systemctl start assistente-llama.service assistente.service"
