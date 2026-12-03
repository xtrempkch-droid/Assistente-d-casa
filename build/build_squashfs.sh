#!/usr/bin/env bash
# =============================================================================
# build_squashfs.sh - monta a imagem imutável (root SquashFS) do assistente.
#
# Pré-requisitos:
#   1. build/rootfs com um Debian mínimo (debootstrap) - ver build/README.md;
#   2. mksquashfs (squashfs-tools);
#   3. executar na máquina de build, NUNCA no sistema em produção.
#
# O script NÃO instala pacotes nem roda debootstrap por você: ele apenas
# compõe rootfs + overlay + código do repositório e gera o .squashfs.
#
# Uso:
#   sudo ./build_squashfs.sh [saida.squashfs] [--fstab]
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROOTFS="$REPO/build/rootfs"
OVERLAY="$REPO/build/overlay"
SAIDA=""
COM_FSTAB=0

for arg in "$@"; do
    case "$arg" in
        --fstab) COM_FSTAB=1 ;;
        -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) SAIDA="$arg" ;;
    esac
done
SAIDA="${SAIDA:-$REPO/build/out/assistente-root.squashfs}"

log(){ printf '[build %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
morrer(){ printf '[build %s] ERRO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

command -v mksquashfs >/dev/null 2>&1 || morrer "mksquashfs ausente (apt install squashfs-tools)"
[[ -d "$ROOTFS" ]] || morrer "rootfs ausente: $ROOTFS (ver build/README.md)"
if [[ ! -f "$ROOTFS/etc/os-release" ]]; then
    morrer "$ROOTFS não parece um rootfs Debian (falta etc/os-release). Rode debootstrap primeiro."
fi

ESTAGIO="$(mktemp -d /tmp/assistente-build.XXXXXX)"
trap 'rm -rf "$ESTAGIO"' EXIT

log "copiando rootfs base"
cp -a "$ROOTFS/." "$ESTAGIO/"

log "aplicando overlay do sistema"
cp -a "$OVERLAY/." "$ESTAGIO/"
# .keep existe só para o Git versionar a estrutura de overlay.
find "$ESTAGIO" -name '.keep' -delete

log "instalando código e configuração em /opt/assistente"
install -d -m 0755 "$ESTAGIO/opt/assistente"
cp -a "$REPO/orchestrator" "$REPO/db" "$REPO/scripts" "$REPO/config" \
      "$REPO/docs" "$REPO/terminals" "$REPO/AGENTS.md" "$REPO/README.md" \
      "$ESTAGIO/opt/assistente/"
find "$ESTAGIO/opt/assistente" -type d -name '__pycache__' -prune -exec rm -rf {} +
find "$ESTAGIO/opt/assistente" -type f -name '*.pyc' -delete
chmod 0755 "$ESTAGIO/opt/assistente/scripts/"*.sh

log "instalando units systemd e arquivos de /etc"
install -d -m 0755 "$ESTAGIO/etc/systemd/system"
cp -a "$REPO/deploy/systemd/." "$ESTAGIO/etc/systemd/system/"
cp -a "$REPO/deploy/etc/." "$ESTAGIO/etc/"
install -d -m 0755 "$ESTAGIO/etc/systemd/system/multi-user.target.wants"
for unit in assistente-init.service assistente-llama.service assistente.service; do
    ln -sfn "/etc/systemd/system/$unit" \
        "$ESTAGIO/etc/systemd/system/multi-user.target.wants/$unit"
done

if [[ "$COM_FSTAB" -eq 1 ]]; then
    install -m 0644 "$REPO/boot/fstab.example" "$ESTAGIO/etc/fstab"
    log "AVISO: /etc/fstab copiado com UUIDs placeholder; edite antes do boot"
fi

# Garante que dados persistentes nunca entrem na imagem.
for proibido in memoria models; do
    if [[ -e "$ESTAGIO/$proibido" ]]; then
        morrer "$ESTAGIO/$proibido existe; remova do rootfs (dados vão em partições separadas)"
    fi
done

mkdir -p "$(dirname "$SAIDA")"
log "gerando $SAIDA"
mksquashfs "$ESTAGIO" "$SAIDA" \
    -comp zstd -Xcompression-level 15 \
    -noappend -all-root -no-progress

log "imagem: $SAIDA ($(du -h "$SAIDA" | cut -f1))"
log "sha256: $(sha256sum "$SAIDA" | awk '{print $1}')"
log "próximo passo: copiar para a partição de boot e configurar GRUB (boot/grub.cfg.example)"
