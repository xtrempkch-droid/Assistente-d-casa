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
#   sudo ./build_squashfs.sh [saida.squashfs] [--fstab=partlabel|uuid|nenhum]
#   sudo ./build_squashfs.sh [saida.squashfs] [--fstab]      # compat: uuid
#   sudo ./build_squashfs.sh --perfil=epyc-16c               # outra CPU
#
# --perfil sobrescreve o perfil_ativo de config/hardware.json só neste build.
# Ver docs/HARDWARE.md.
#
# --fstab=partlabel (padrão) grava deploy/install/fstab.squashfs: é o modo do
# sistema instalado em disco, com /boot, /models e /memoria por PARTLABEL.
# --fstab=uuid usa boot/fstab.example (placeholders; para inspeção manual).
# --fstab=nenhum não grava /etc/fstab (boot de bancada).
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROOTFS="${ASSISTENTE_ROOTFS:-$REPO/build/rootfs}"
OVERLAY="$REPO/build/overlay"
SAIDA=""
FSTAB_MODO="partlabel"
PERFIL_CPU=""

for arg in "$@"; do
    case "$arg" in
        --fstab) FSTAB_MODO="uuid" ;;
        --fstab=*) FSTAB_MODO="${arg#*=}" ;;
        --perfil=*) PERFIL_CPU="${arg#*=}" ;;
        -h|--help) sed -n '2,26p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) SAIDA="$arg" ;;
    esac
done
SAIDA="${SAIDA:-${ASSISTENTE_OUT:-$REPO/build/out}/assistente-root.squashfs}"

log(){ printf '[build %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
morrer(){ printf '[build %s] ERRO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

case "$FSTAB_MODO" in
    partlabel|uuid|nenhum) ;;
    *) morrer "valor inválido para --fstab: $FSTAB_MODO (use partlabel, uuid ou nenhum)" ;;
esac

command -v mksquashfs >/dev/null 2>&1 || morrer "mksquashfs ausente (apt install squashfs-tools)"
[[ -d "$ROOTFS" ]] || morrer "rootfs ausente: $ROOTFS (ver build/README.md)"
if [[ ! -f "$ROOTFS/etc/os-release" ]]; then
    morrer "$ROOTFS não parece um rootfs Debian (falta etc/os-release). Rode debootstrap primeiro."
fi

if [[ -n "$PERFIL_CPU" ]]; then
    python3 "$REPO/scripts/perfil_cpu.py" mostrar --perfil "$PERFIL_CPU" \
        --config "$REPO/config/hardware.json" >/dev/null \
        || morrer "perfil de CPU inválido: $PERFIL_CPU (veja: scripts/perfil_cpu.py listar)"
    export ASSISTENTE_CPU_PERFIL="$PERFIL_CPU"
    log "perfil de CPU: $PERFIL_CPU (via --perfil)"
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
      "$REPO/docs" "$REPO/terminals" "$REPO/deploy" \
      "$REPO/AGENTS.md" "$REPO/README.md" \
      "$ESTAGIO/opt/assistente/"
find "$ESTAGIO/opt/assistente" -type d -name '__pycache__' -prune -exec rm -rf {} +
find "$ESTAGIO/opt/assistente" -type f -name '*.pyc' -delete
chmod 0755 "$ESTAGIO/opt/assistente/scripts/"*.sh

log "instalando units systemd e arquivos de /etc"
install -d -m 0755 "$ESTAGIO/etc/systemd/system"
find "$REPO/deploy/systemd" -maxdepth 1 -type f -name '*.service' \
    -exec install -m 0644 {} "$ESTAGIO/etc/systemd/system/" \;
cp -a "$REPO/deploy/etc/." "$ESTAGIO/etc/"
# O Git não preserva 0440; o sudo exige modo correto no sudoers.
if [[ -d "$ESTAGIO/etc/sudoers.d" ]]; then
    chmod 0750 "$ESTAGIO/etc/sudoers.d"
    chmod 0440 "$ESTAGIO/etc/sudoers.d/assistente-gguf" 2>/dev/null || true
fi
install -d -m 0755 "$ESTAGIO/etc/systemd/system/multi-user.target.wants"
for unit in assistente-init.service assistente-llama.service \
            assistente.service assistente-hostkeys.service; do
    ln -sfn "/etc/systemd/system/$unit" \
        "$ESTAGIO/etc/systemd/system/multi-user.target.wants/$unit"
done
# Garante SSH e rede mesmo se o rootfs base não os habilitou.
for unit in ssh.service systemd-networkd.service; do
    if [[ -e "$ESTAGIO/lib/systemd/system/$unit" ]]; then
        ln -sfn "/lib/systemd/system/$unit" \
            "$ESTAGIO/etc/systemd/system/multi-user.target.wants/$unit"
    fi
done

# Topologia de CPU: resolve config/hardware.json e grava cpu.env, drop-ins de
# CPUAffinity e a cmdline do kernel. Precisa rodar DEPOIS das units, porque só
# cria drop-in para unidade existente. /etc é read-only em runtime: isto só
# pode acontecer no build.
if [[ -x "$REPO/scripts/aplicar_perfil_cpu.sh" ]]; then
    log "aplicando perfil de CPU ($(basename "${ASSISTENTE_HARDWARE:-$REPO/config/hardware.json}"))"
    "$REPO/scripts/aplicar_perfil_cpu.sh" --root "$ESTAGIO" \
        --config "${ASSISTENTE_HARDWARE:-$REPO/config/hardware.json}"
else
    log "AVISO: aplicar_perfil_cpu.sh ausente; topologia fixa do AGENTS.md"
fi

# Dados persistentes nunca entram na imagem; só os pontos de montagem vazios.
for proibido in memoria models; do
    if [[ -d "$ESTAGIO/$proibido" && -n "$(ls -A "$ESTAGIO/$proibido" 2>/dev/null)" ]]; then
        morrer "$ESTAGIO/$proibido não está vazio; dados vão em partições separadas"
    fi
done
install -d -m 0755 "$ESTAGIO/memoria" "$ESTAGIO/models"

case "$FSTAB_MODO" in
    partlabel)
        install -m 0644 "$REPO/deploy/install/fstab.squashfs" "$ESTAGIO/etc/fstab"
        log "/etc/fstab: PARTLABEL=boot/models/memoria (modo instalado)"
        ;;
    uuid)
        install -m 0644 "$REPO/boot/fstab.example" "$ESTAGIO/etc/fstab"
        log "AVISO: /etc/fstab com UUIDs placeholder; edite antes do boot"
        ;;
    nenhum)
        log "sem /etc/fstab (modo bancada)"
        ;;
esac

# /etc é somente leitura: machine-id vazio faz o systemd usar id transitório.
: > "$ESTAGIO/etc/machine-id"
chmod 0444 "$ESTAGIO/etc/machine-id"

mkdir -p "$(dirname "$SAIDA")"
log "gerando $SAIDA"
mksquashfs "$ESTAGIO" "$SAIDA" \
    -comp zstd -Xcompression-level 15 \
    -noappend -all-root -no-progress

log "imagem: $SAIDA ($(du -h "$SAIDA" | cut -f1))"
log "sha256: $(sha256sum "$SAIDA" | awk '{print $1}')"
log "próximo passo: deploy/install/criar_usb_instalador.sh (pendrive) ou instalar_em_disco.sh"
