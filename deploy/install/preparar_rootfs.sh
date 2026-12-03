#!/usr/bin/env bash
# =============================================================================
# preparar_rootfs.sh - cria o rootfs Debian mínimo que vira SquashFS.
#
# Roda na MÁQUINA DE BUILD (Debian/Ubuntu), como root, e produz:
#   build/rootfs/   -> sistema de arquivos base (kernel, systemd, python3,
#                      ALSA, SSH, firmware)
#
# Depois use build/build_squashfs.sh para compor overlay+código e gerar a
# imagem. No alvo, o kernel/initrd são copiados do squashfs para /boot.
#
# Uso:
#   sudo ./deploy/install/preparar_rootfs.sh
#   sudo ./deploy/install/preparar_rootfs.sh --suite bookworm --mirror URL
#   ./deploy/install/preparar_rootfs.sh --dry-run
#
# Requisitos: debootstrap, chroot, qemu? Não: é build nativo x86_64.
# =============================================================================
set -euo pipefail
IFS=$'\n\t'
export DEBIAN_FRONTEND=noninteractive

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ROOTFS="${ASSISTENTE_ROOTFS:-$REPO/build/rootfs}"
SUITE="bookworm"
MIRROR="http://deb.debian.org/debian"
COMPONENTES="${ASSISTENTE_COMPONENTES:-main,contrib,non-free-firmware}"
CACHE_DIR="${ASSISTENTE_DEBOOTSTRAP_CACHE:-}"
FORCAR=0
DRY=0

PACOTES="systemd,systemd-sysv,initramfs-tools,linux-image-amd64,python3,\
alsa-utils,curl,ca-certificates,openssh-server,util-linux,procps,iproute2,\
kmod,less,nano,firmware-linux-free,firmware-realtek,intel-microcode"

log(){ printf '[rootfs %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
aviso(){ printf '[rootfs %s] AVISO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
morrer(){ printf '[rootfs %s] ERRO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

uso() { sed -n '2,/^set -euo pipefail/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --suite) SUITE="$2"; shift 2 ;;
        --mirror) MIRROR="$2"; shift 2 ;;
        --cache-dir) CACHE_DIR="$2"; shift 2 ;;
        --forcar) FORCAR=1; shift ;;
        --dry-run) DRY=1; shift ;;
        -h|--help) uso; exit 0 ;;
        *) morrer "argumento desconhecido: $1" ;;
    esac
done

if [[ $DRY -eq 1 ]]; then
    echo "rootfs:   $ROOTFS"
    echo "cache:    ${CACHE_DIR:-<nenhum>}"
    echo "debootstrap --variant=minbase --components=$COMPONENTES --include=$PACOTES $SUITE $ROOTFS $MIRROR"
    echo "chroot $ROOTFS: criar usuário assistente, timezone, initramfs squashfs"
    command -v debootstrap >/dev/null 2>&1 || echo "FALTANDO: debootstrap (apt install debootstrap)"
    exit 0
fi

if [[ $EUID -ne 0 ]]; then
    morrer "rode como root (ou use --dry-run)"
fi
command -v debootstrap >/dev/null 2>&1 || morrer "debootstrap ausente (apt install debootstrap)"

if [[ -d "$ROOTFS" && -n "$(ls -A "$ROOTFS" 2>/dev/null)" ]]; then
    if [[ $FORCAR -eq 1 ]]; then
        log "--forcar: removendo rootfs anterior"
        [[ $DRY -eq 1 ]] || rm -rf "$ROOTFS"
    else
        morrer "build/rootfs já existe; use --forcar para recriar (leva alguns minutos)"
    fi
fi

mkdir -p "$(dirname "$ROOTFS")"
DEBOOT_ARGS=(--variant=minbase --components="$COMPONENTES" --include="$PACOTES")
if [[ -n "$CACHE_DIR" ]]; then
    mkdir -p "$CACHE_DIR"
    DEBOOT_ARGS+=(--cache-dir="$CACHE_DIR")
    log "cache de .deb: $CACHE_DIR"
fi
log "debootstrap $SUITE em $ROOTFS (pode baixar ~150 MB)"
debootstrap "${DEBOOT_ARGS[@]}" "$SUITE" "$ROOTFS" "$MIRROR"

log "configurando rootfs"
printf 'assistente\n' > "$ROOTFS/etc/hostname"
cat > "$ROOTFS/etc/hosts" <<'EOF'
127.0.0.1   localhost
127.0.1.1   assistente
::1         localhost ip6-localhost ip6-loopback
EOF

ln -sf /usr/share/zoneinfo/America/Sao_Paulo "$ROOTFS/etc/localtime"
printf 'America/Sao_Paulo\n' > "$ROOTFS/etc/timezone"

# Usuário do serviço: shell /bin/bash somente para manutenção via chave,
# sem sudo amplo (apenas swap_gguf.sh), no grupo audio.
chroot "$ROOTFS" groupadd -f audio 2>/dev/null || true
if ! grep -q '^assistente:' "$ROOTFS/etc/passwd"; then
    chroot "$ROOTFS" useradd -m -d /home/assistente -s /bin/bash -G audio assistente
fi
# Root sem senha (login apenas pelo console físico; SSH root já é proibido).
chroot "$ROOTFS" passwd -l root >/dev/null 2>&1 || true

# Diretórios de montagem (o fstab PARTLABEL aponta para eles).
install -d -m 0755 "$ROOTFS/models" "$ROOTFS/memoria"

# squashfs precisa estar no initramfs para montar o root. NÃO use
# MODULES="squashfs": isso substituiria o "most" e poderia deixar de fora
# ahci/nvme, tornando o disco invisível no boot. Adicione o módulo à lista.
if ! grep -qx 'squashfs' "$ROOTFS/etc/initramfs-tools/modules" 2>/dev/null; then
    printf 'squashfs\n' >> "$ROOTFS/etc/initramfs-tools/modules"
fi

# Chaves de host não ficam no rootfs: são geradas em /memoria no primeiro boot.
rm -f "$ROOTFS"/etc/ssh/ssh_host_*

# machine-id vazio: systemd usa id transitório porque /etc é somente leitura.
: > "$ROOTFS/etc/machine-id"

# Rede via systemd-networkd (DHCP em qualquer interface com en*/eth*).
# O root é imutável, então o DNS fica estático em /etc/resolv.conf.
install -d -m 0755 "$ROOTFS/etc/systemd/network" \
    "$ROOTFS/etc/systemd/system/multi-user.target.wants"
cat > "$ROOTFS/etc/systemd/network/20-wired.network" <<'EOF'
[Match]
Name=en* eth*
[Network]
DHCP=yes
EOF
cat > "$ROOTFS/etc/resolv.conf" <<'EOF'
nameserver 1.1.1.1
nameserver 8.8.8.8
EOF
ln -sfn /lib/systemd/system/systemd-networkd.service \
    "$ROOTFS/etc/systemd/system/multi-user.target.wants/systemd-networkd.service"
# Evita conflito se ifupdown estiver presente no rootfs base.
if [[ -e "$ROOTFS/lib/systemd/system/networking.service" ]]; then
    ln -sfn /dev/null "$ROOTFS/etc/systemd/system/networking.service"
fi
# SSH habilitado (chaves são geradas em /memoria no primeiro boot).
ln -sfn /lib/systemd/system/ssh.service \
    "$ROOTFS/etc/systemd/system/multi-user.target.wants/ssh.service"
# Sem desktop: multi-user é o alvo padrão.
ln -sfn /lib/systemd/system/multi-user.target \
    "$ROOTFS/etc/systemd/system/default.target"

log "gerando initramfs (com squashfs)"
for fs in dev dev/pts proc sys; do
    mkdir -p "$ROOTFS/$fs"
done
cleanup() {
    umount "$ROOTFS/dev/pts" 2>/dev/null || true
    umount "$ROOTFS/dev" 2>/dev/null || true
    umount "$ROOTFS/proc" 2>/dev/null || true
    umount "$ROOTFS/sys" 2>/dev/null || true
}
trap cleanup EXIT
mount --bind /dev "$ROOTFS/dev"
mount -t devpts devpts "$ROOTFS/dev/pts"
mount -t proc proc "$ROOTFS/proc"
mount -t sysfs sysfs "$ROOTFS/sys"
chroot "$ROOTFS" update-initramfs -u -k all

log "limpando caches do apt"
chroot "$ROOTFS" apt-get clean
rm -rf "$ROOTFS/var/lib/apt/lists"/* "$ROOTFS/tmp"/*

cleanup
trap - EXIT

[[ -f "$ROOTFS/etc/os-release" ]] || morrer "rootfs incompleto (sem /etc/os-release)"
shopt -s nullglob
kernels=("$ROOTFS"/boot/vmlinuz-*)
shopt -u nullglob
(( ${#kernels[@]} > 0 )) || morrer "rootfs sem kernel em /boot"

tamanho=$(du -sh "$ROOTFS" | cut -f1)
log "rootfs pronto: $ROOTFS ($tamanho)"
log "próximo passo: sudo $REPO/build/build_squashfs.sh --fstab=partlabel"
