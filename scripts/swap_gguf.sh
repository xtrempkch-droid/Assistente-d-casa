#!/usr/bin/env bash
# =============================================================================
# swap_gguf.sh - a ÚNICA manutenção rotineira prevista no projeto.
#
# Troca /models/ativo.gguf de forma atômica, com validação de magic GGUF,
# espaço em disco, health check do llama.cpp e rollback automático.
#
# Uso (via SSH, como root ou com sudo):
#   ./swap_gguf.sh /memoria/tmp/novo-modelo.gguf
#   ./swap_gguf.sh --status
#   ./swap_gguf.sh --rollback
#
# Envie o .gguf para /memoria/tmp, nunca para /tmp: no sistema imutável /tmp
# é tmpfs de 256 MB (RAM) e não cabe um modelo de 2-3 GB.
#
# Requisitos: systemd (assistente-llama.service), curl, sha256sum.
# Nada é apagado: modelos antigos continuam em /models para rollback manual.
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

MODELOS="${ASSISTENTE_MODELOS:-/models}"
CONFIG="${ASSISTENTE_CONFIG:-/memoria/config/config.json}"
SERVICO="${ASSISTENTE_LLAMA_SERVICE:-assistente-llama.service}"
ATIVO="$MODELOS/ativo.gguf"
ANTERIOR="$MODELOS/.ativo.anterior"
TEMPO_HEALTH=120

ACAO="swap"
ORIGEM=""
ATUALIZAR_ANTERIOR=1
PARCIAL=""

log(){ printf '[swap %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
aviso(){ printf '[swap %s] AVISO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
morrer(){ printf '[swap %s] ERRO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }
trap '[[ -n "$PARCIAL" ]] && rm -f "$PARCIAL"' EXIT

uso() {
    cat <<'TXT'
Uso:
  swap_gguf.sh <arquivo.gguf>   troca o modelo ativo
                                (envie o .gguf para /memoria/tmp, nunca /tmp)
  swap_gguf.sh --status         mostra modelo, serviço e saúde
  swap_gguf.sh --rollback       volta ao modelo anterior (.ativo.anterior)
TXT
}

case "${1:-}" in
    -h|--help) uso; exit 0 ;;
    --status)  ACAO="status" ;;
    --rollback)
        ACAO="rollback"
        ATUALIZAR_ANTERIOR=0
        ORIGEM="$(readlink -f "$ANTERIOR" 2>/dev/null || true)"
        [[ -n "$ORIGEM" && -r "$ORIGEM" ]] || morrer "sem modelo anterior válido em $ANTERIOR"
        ;;
    "") uso; exit 1 ;;
    *) ORIGEM="$1" ;;
esac

URL_LLAMA="$(python3 - "$CONFIG" <<'PY' 2>/dev/null || true
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        print(json.load(fh).get("llama", {}).get("base_url", "http://127.0.0.1:8080").rstrip("/"))
except Exception:
    print("http://127.0.0.1:8080")
PY
)"
URL_LLAMA="${URL_LLAMA:-http://127.0.0.1:8080}"

saude_ok() { curl -fsS --max-time 2 "$URL_LLAMA/health" >/dev/null 2>&1; }

esperar_saude() {
    local limite=$((SECONDS + ${1:-$TEMPO_HEALTH}))
    while (( SECONDS < limite )); do
        saude_ok && return 0
        systemctl is-active --quiet "$SERVICO" || return 1
        sleep 2
    done
    return 1
}

validar_gguf() {
    local arq="$1"
    [[ -f "$arq" ]] || morrer "arquivo não existe: $arq"
    [[ -r "$arq" ]] || morrer "sem permissão de leitura: $arq"
    local magic
    magic="$(head -c 4 "$arq" || true)"
    [[ "$magic" == "GGUF" ]] || morrer "$arq não parece um GGUF (magic='$magic')"
    local bytes
    bytes="$(stat -c '%s' "$arq")"
    (( bytes > 1048576 )) || aviso "modelo muito pequeno ($bytes bytes); confirme que é intencional"
}

mostrar_status() {
    if [[ -L "$ATIVO" ]]; then
        log "ativo -> $(readlink "$ATIVO")"
        log "resolvido: $(readlink -f "$ATIVO")"
        log "tamanho: $(du -h "$(readlink -f "$ATIVO")" | cut -f1)"
    else
        aviso "$ATIVO não é um symlink"
    fi
    if [[ -e "$ANTERIOR" ]]; then
        log "anterior -> $(readlink "$ANTERIOR")"
    fi
    if systemctl is-active --quiet "$SERVICO"; then
        if saude_ok; then
            log "serviço ativo e /health OK em $URL_LLAMA"
        else
            aviso "serviço ativo, mas /health falhou em $URL_LLAMA"
        fi
    else
        aviso "serviço $SERVICO parado"
    fi
    echo "--- modelos em $MODELOS ---"
    find "$MODELOS" -maxdepth 1 -type f -name '*.gguf' -printf '%10s  %f\n' 2>/dev/null | sort -n || true
}

if [[ "$ACAO" == "status" ]]; then
    mostrar_status
    exit 0
fi

[[ $EUID -eq 0 ]] || morrer "execute como root (systemctl precisa de privilégio)"
command -v systemctl >/dev/null 2>&1 || morrer "systemd não encontrado"
command -v curl >/dev/null 2>&1 || morrer "curl não encontrado"
validar_gguf "$ORIGEM"

DESTINO="$MODELOS/$(basename "$ORIGEM")"
[[ -w "$MODELOS" ]] || morrer "$MODELOS não é gravável"

bytes_origem="$(stat -c '%s' "$ORIGEM")"
kb_livres="$(df -Pk "$MODELOS" | awk 'NR==2 {print $4}')"
kb_necessarios=$(( bytes_origem / 1024 + bytes_origem / 1024 / 20 + 1024 ))
if (( kb_livres < kb_necessarios )); then
    morrer "espaço insuficiente em $MODELOS: livres=${kb_livres}KB necessários≈${kb_necessarios}KB"
fi

# Modelo mlockado precisa caber na RAM disponível (sem contar swap).
if [[ -r /proc/meminfo ]]; then
    kb_ram="$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)"
    if (( kb_ram > 0 && bytes_origem / 1024 > kb_ram * 70 / 100 )); then
        aviso "modelo usa mais de 70% da RAM disponível (${kb_ram}KB); --mlock pode falhar"
    fi
fi

log "origem: $ORIGEM ($(du -h "$ORIGEM" | cut -f1))"
hash_origem="$(sha256sum "$ORIGEM" | awk '{print $1}')"
log "sha256 origem: $hash_origem"

# Cópia atômica: escreve em .tmp e renomeia (nunca deixa GGUF truncado).
PARCIAL="$DESTINO.tmp.$$"
log "copiando para $DESTINO"
cp --reflink=auto --sparse=always "$ORIGEM" "$PARCIAL"
sync "$PARCIAL" 2>/dev/null || sync
hash_destino="$(sha256sum "$PARCIAL" | awk '{print $1}')"
[[ "$hash_origem" == "$hash_destino" ]] || morrer "hash divergente após cópia; destino descartado"
mv -f "$PARCIAL" "$DESTINO"
PARCIAL=""

ativo_resolvido="$(readlink -f "$ATIVO" 2>/dev/null || true)"
if [[ "$ATUALIZAR_ANTERIOR" -eq 1 && -n "$ativo_resolvido" && -r "$ativo_resolvido" && "$ativo_resolvido" != "$(readlink -f "$DESTINO")" ]]; then
    ln -sfn "$(basename "$ativo_resolvido")" "$ANTERIOR"
    log "anterior registrado: $(basename "$ativo_resolvido")"
fi

log "parando $SERVICO"
systemctl stop "$SERVICO"
limite=$((SECONDS + 30))
while systemctl is-active --quiet "$SERVICO"; do
    (( SECONDS >= limite )) && morrer "serviço não parou em 30s; abortando sem trocar o symlink"
    sleep 1
done

# Rename de symlink é atômico no mesmo diretório; -T evita tratar o alvo como dir.
ln -s "$(basename "$DESTINO")" "$MODELOS/.ativo.novo.$$"
mv -Tf "$MODELOS/.ativo.novo.$$" "$ATIVO"
log "ativo -> $(basename "$DESTINO")"

log "iniciando $SERVICO"
systemctl start "$SERVICO"

if esperar_saude "$TEMPO_HEALTH"; then
    log "modelo carregado e /health OK"
    log "modelo ativo: $(readlink -f "$ATIVO")"
    log "sha256: $(sha256sum "$(readlink -f "$ATIVO")" | awk '{print $1}')"
    exit 0
fi

aviso "novo modelo não passou no health check; iniciando rollback"
systemctl --no-pager --lines=20 status "$SERVICO" 2>&1 | tail -20 >&2 || true
if [[ -r "$ANTERIOR" ]]; then
    anterior="$(readlink -f "$ANTERIOR")"
    ln -s "$(basename "$anterior")" "$MODELOS/.ativo.novo.$$"
    mv -Tf "$MODELOS/.ativo.novo.$$" "$ATIVO"
    log "symlink restaurado para $(basename "$anterior")"
    systemctl restart "$SERVICO"
    if esperar_saude 60; then
        log "rollback concluído e serviço saudável"
    else
        aviso "rollback também não ficou saudável; verifique o journal: journalctl -u $SERVICO -n 100"
    fi
else
    aviso "sem modelo anterior para rollback"
fi
exit 1
