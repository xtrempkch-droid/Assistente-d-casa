#!/usr/bin/env bash
# =============================================================================
# ensure_ssh_hostkeys.sh - cria chaves de host SSH persistentes em /memoria.
#
# Por que existe: no sistema imutável /etc é SquashFS somente leitura, então o
# sshd não consegue gravar ssh_host_*_key. As chaves ficam em /memoria/etc/ssh
# (configurado em sshd_config.d/20-assistente-keys.conf) e este script as gera
# no primeiro boot, antes de ssh.service.
#
# Uso:
#   sudo ./ensure_ssh_hostkeys.sh
#   ASSISTENTE_MEMORIA=/mnt/memoria ./ensure_ssh_hostkeys.sh   # instalador
#
# É idempotente: nunca sobrescreve chaves existentes.
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

MEMORIA="${ASSISTENTE_MEMORIA:-/memoria}"
DIR_SSH="$MEMORIA/etc/ssh"
DIR_KEYS="$DIR_SSH/authorized_keys"
USUARIO="${ASSISTENTE_USER:-assistente}"

log(){ printf '[hostkeys %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
aviso(){ printf '[hostkeys %s] AVISO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; }

if [[ ! -d "$MEMORIA" ]]; then
    aviso "$MEMORIA não existe; nada a fazer"
    exit 0
fi

install -d -m 0755 "$DIR_SSH" "$DIR_KEYS"
# O diretório é do root; o sshd lê como root e o usuário não precisa escrever.
chown root:root "$DIR_SSH" "$DIR_KEYS" 2>/dev/null || true

if ! command -v ssh-keygen >/dev/null 2>&1; then
    aviso "ssh-keygen ausente; sshd não vai iniciar sem HostKey"
    exit 1
fi

gerar() {
    local tipo="$1"
    local chave="$DIR_SSH/ssh_host_${tipo}_key"
    if [[ -s "$chave" ]]; then
        chmod 600 "$chave"
        [[ -f "$chave.pub" ]] && chmod 644 "$chave.pub"
        return 0
    fi
    log "gerando chave de host $tipo"
    ssh-keygen -q -t "$tipo" -N "" -C "assistente@$(cat /etc/hostname 2>/dev/null || echo assistente)" -f "$chave"
    chmod 600 "$chave"
    chmod 644 "$chave.pub"
}

gerar ed25519

# authorized_keys pode não existir ainda: cria vazio para o sshd não falhar.
alvo="$DIR_KEYS/$USUARIO"
if [[ ! -e "$alvo" ]]; then
    : > "$alvo"
    log "criado $alvo vazio; adicione a chave pública para habilitar o SSH"
fi
chmod 0644 "$alvo"

# Aviso se não houver nenhuma chave pública (o acesso SSH ficaria impossível).
if [[ ! -s "$alvo" ]]; then
    aviso "nenhuma chave em $alvo; SSH ficará sem acesso até você instalar uma"
fi

log "chaves prontas em $DIR_SSH"
