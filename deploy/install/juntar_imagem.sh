#!/usr/bin/env bash
# =============================================================================
# juntar_imagem.sh - reconstrói a imagem do pendrive a partir do que foi baixado.
#
# O GitHub Releases aceita no máximo 2 GiB por asset. Quando a imagem
# comprimida passa de 1,5 GiB, o workflow a fatia em partes e publica:
#
#   assistente-instalador.img.zst.parte-00
#   assistente-instalador.img.zst.parte-01
#   ...
#   SHA256SUMS.partes
#   SHA256SUMS
#
# Rode este script na pasta onde você baixou tudo:
#
#   chmod +x juntar_imagem.sh
#   ./juntar_imagem.sh
#   ./juntar_imagem.sh ~/Downloads/assistente-instalador
#
# O que ele faz:
#   1. confere que as partes estão contíguas (sem buraco na numeração);
#   2. valida o SHA256 de cada parte (SHA256SUMS.partes);
#   3. junta as partes em assistente-instalador.img.zst;
#   4. valida o SHA256 do .img.zst (SHA256SUMS);
#   5. descomprime e valida o SHA256 do .img final.
#
# Se a imagem veio inteira (sem partes), ele só valida e descomprime.
# Nada é apagado: as partes ficam onde estão.
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

ZST="assistente-instalador.img.zst"
IMG="assistente-instalador.img"

log(){ printf '[juntar %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
erro(){ printf '[juntar %s] ERRO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

uso() { sed -n '2,/^set -euo pipefail/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; }

case "${1:-}" in
    -h|--help) uso; exit 0 ;;
esac

DIR="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
[[ -d "$DIR" ]] || erro "pasta não encontrada: $DIR"
cd "$DIR"

command -v sha256sum >/dev/null 2>&1 || erro "sha256sum não encontrado (coreutils)"

# -- 1. localizar as partes ---------------------------------------------------
shopt -s nullglob
partes=(*.img.zst.parte-*)
shopt -u nullglob

if (( ${#partes[@]} > 0 )); then
    mapfile -t ordenadas < <(printf '%s\n' "${partes[@]}" | sort)
    log "${#ordenadas[@]} parte(s) encontradas"

    # Numeração contígua: 00, 01, 02... Um buraco aqui produz uma imagem
    # corrompida que só falharia depois do dd, no disco de destino.
    esperado=0
    for parte in "${ordenadas[@]}"; do
        sufixo="${parte##*.parte-}"
        [[ "$sufixo" =~ ^[0-9]+$ ]] || erro "nome de parte inesperado: $parte"
        atual=$((10#$sufixo))
        if (( atual != esperado )); then
            erro "parte faltando: esperava sufixo $(printf '%02d' "$esperado"), achei $sufixo"
        fi
        esperado=$((esperado + 1))
    done

    if [[ -f SHA256SUMS.partes ]]; then
        log "validando SHA256 das partes"
        sha256sum -c --quiet SHA256SUMS.partes || erro "parte corrompida (SHA256SUMS.partes)"
    else
        log "AVISO: SHA256SUMS.partes ausente; seguindo sem validar as partes"
    fi

    log "juntando em $ZST"
    cat "${ordenadas[@]}" > "$ZST"
else
    [[ -f "$ZST" ]] || erro "nem $ZST nem partes foram encontrados em $DIR"
    log "imagem inteira encontrada ($ZST)"
fi

# -- 2. validar o .img.zst ----------------------------------------------------
if [[ -f SHA256SUMS ]] && grep -q " $ZST\$" SHA256SUMS; then
    log "validando SHA256 de $ZST"
    grep " $ZST\$" SHA256SUMS | sha256sum -c --quiet - \
        || erro "$ZST não confere com SHA256SUMS"
else
    log "AVISO: SHA256SUMS ausente ou sem a linha de $ZST; seguindo sem validar"
fi

# -- 3. descomprimir ----------------------------------------------------------
command -v zstd >/dev/null 2>&1 || erro "zstd não encontrado (apt install zstd)"
log "descomprimindo (precisa de espaço livre igual ao tamanho da imagem)"
zstd -d -f -q "$ZST" -o "$IMG"

if [[ -f SHA256SUMS ]] && grep -q " $IMG\$" SHA256SUMS; then
    log "validando SHA256 de $IMG"
    grep " $IMG\$" SHA256SUMS | sha256sum -c --quiet - \
        || erro "$IMG não confere com SHA256SUMS"
fi

TAM_MIB=$(( $(stat -c '%s' "$IMG") / 1048576 ))
log "pronto: $IMG ($TAM_MIB MiB)"
cat <<EOF

Grave no pendrive (CUIDADO: apaga o pendrive inteiro):

    lsblk -o NAME,SIZE,MODEL,TRAN
    sudo dd if=$IMG of=/dev/sdX bs=8M status=progress conv=fsync
    sync

Confirme que /dev/sdX é o pendrive, não uma partição (/dev/sdX1) e não o
disco do sistema. Depois dê boot pelo pendrive na máquina de destino.
EOF
