#!/usr/bin/env bash
# =============================================================================
# criar_usb_instalador.sh - gera uma IMAGEM de pendrive que instala o sistema.
#
# A imagem é um disco GPT bootável (UEFI + BIOS) com:
#   p1 bios_grub (1M)
#   p2 ESP (512M, FAT32)
#   p3 live    (ext4, Debian mínimo + instalador + squashfs do sistema)
#
# No pendrive, o sistema live abre o instalador automaticamente no tty1.
# Você escolhe o disco interno e ele grava o SquashFS, /boot, /models e
# /memoria, instala o GRUB e configura o SSH.
#
# Uso (na máquina de BUILD, como root):
#   sudo ./deploy/install/criar_usb_instalador.sh
#   sudo ./deploy/install/criar_usb_instalador.sh --saida /tmp/casa.img --tamanho 6G
#   sudo ./deploy/install/criar_usb_instalador.sh --pular-rootfs   # usa squashfs pronto
#   ./deploy/install/criar_usb_instalador.sh --dry-run             # só o plano
#
# Depois grave no pendrive (CUIDADO: apaga o pendrive inteiro):
#   sudo dd if=build/out/assistente-instalador.img of=/dev/sdX bs=8M \
#            status=progress conv=fsync
#   sync
#
# Requisitos no build (Debian/Ubuntu):
#   debootstrap squashfs-tools gdisk parted dosfstools e2fsprogs \
#   grub-pc-bin grub-efi-amd64-bin rsync util-linux
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SAIDA="$REPO/build/out/assistente-instalador.img"
TAMANHO="5G"
SQUASHFS="$REPO/build/out/assistente-root.squashfs"
ROOTFS="$REPO/build/rootfs"
PULAR_ROOTFS=0
DRY=0
SEM_EFI=0
SEM_BIOS=0

log(){ printf '[usb %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
aviso(){ printf '[usb %s] AVISO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
morrer(){ printf '[usb %s] ERRO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

uso() { sed -n '2,/^set -euo pipefail/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --saida) SAIDA="$2"; shift 2 ;;
        --tamanho) TAMANHO="$2"; shift 2 ;;
        --squashfs) SQUASHFS="$2"; shift 2 ;;
        --pular-rootfs) PULAR_ROOTFS=1; shift ;;
        --sem-efi) SEM_EFI=1; shift ;;
        --sem-bios) SEM_BIOS=1; shift ;;
        --dry-run) DRY=1; shift ;;
        -h|--help) uso; exit 0 ;;
        *) morrer "argumento desconhecido: $1 (use --help)" ;;
    esac
done

TAM_MIB=$(( $(numfmt --from=iec "$TAMANHO") / 1048576 ))
[[ $TAM_MIB -gt 0 ]] || morrer "tamanho inválido: $TAMANHO"

if [[ $DRY -eq 1 ]]; then
    echo "Plano:"
    echo "  rootfs:   $ROOTFS"
    echo "  squashfs: $SQUASHFS"
    echo "  imagem:   $SAIDA ($TAM_MIB MiB)"
    echo "  live:     Debian bookworm + instalador + squashfs"
    echo "  boot:     GRUB UEFI removível + BIOS"
    if [[ -f "$SQUASHFS" ]]; then
        echo "  squashfs existente: $(du -h "$SQUASHFS" | cut -f1)"
    else
        echo "  squashfs será construído"
    fi
    faltando=()
    for t in debootstrap mksquashfs sgdisk partprobe mkfs.vfat mkfs.ext4 \
             losetup rsync truncate blkid grub-install; do
        command -v "$t" >/dev/null 2>&1 || faltando+=("$t")
    done
    if [[ $SEM_EFI -eq 0 && ! -d /usr/lib/grub/x86_64-efi ]]; then
        faltando+=("grub-efi-amd64-bin")
    fi
    if [[ $SEM_BIOS -eq 0 && ! -d /usr/lib/grub/i386-pc ]]; then
        faltando+=("grub-pc-bin")
    fi
    if (( ${#faltando[@]} > 0 )); then
        printf '  FALTANDO:'
        printf ' %s' "${faltando[@]}"
        printf '\n'
    else
        echo "  ferramentas: OK"
    fi
    exit 0
fi

if [[ $EUID -ne 0 ]]; then
    morrer "rode como root"
fi

FERRAMENTAS=(debootstrap mksquashfs sgdisk partprobe mkfs.vfat mkfs.ext4 losetup rsync truncate blkid grub-install numfmt)
for t in "${FERRAMENTAS[@]}"; do
    command -v "$t" >/dev/null 2>&1 || morrer "ferramenta ausente: $t"
done
if [[ $SEM_EFI -eq 0 && ! -d /usr/lib/grub/x86_64-efi ]]; then
    morrer "módulos GRUB UEFI ausentes (apt install grub-efi-amd64-bin)"
fi
if [[ $SEM_BIOS -eq 0 && ! -d /usr/lib/grub/i386-pc ]]; then
    morrer "módulos GRUB BIOS ausentes (apt install grub-pc-bin)"
fi

# -- 1. squashfs do sistema ---------------------------------------------------
if [[ $PULAR_ROOTFS -eq 0 ]]; then
    if [[ ! -f "$ROOTFS/etc/os-release" ]]; then
        log "rootfs ausente; rodando preparar_rootfs.sh (debootstrap)"
        "$REPO/deploy/install/preparar_rootfs.sh"
    fi
    log "gerando SquashFS do sistema"
    "$REPO/build/build_squashfs.sh" --fstab=partlabel "$SQUASHFS"
fi
[[ -f "$SQUASHFS" ]] || morrer "squashfs não encontrado: $SQUASHFS"

IMG_MIB=$(( ( $(stat -c '%s' "$SQUASHFS") + 1048575 ) / 1048576 ))
MIN_MIB=$(( IMG_MIB + 1792 ))   # ~1.75 GiB para o live + margem
if (( TAM_MIB < MIN_MIB )); then
    morrer "imagem de ${TAM_MIB} MiB é pequena; use --tamanho $(( (MIN_MIB + 511) / 512 * 512 ))M ou maior"
fi

# -- 2. arquivo de imagem e loop ----------------------------------------------
mkdir -p "$(dirname "$SAIDA")"
if [[ -e "$SAIDA" ]]; then
    morrer "$SAIDA já existe; remova ou use --saida com outro nome"
fi
log "criando imagem esparsa de $TAMANHO em $SAIDA"
truncate -s "$TAMANHO" "$SAIDA"

LOOP=""
MNT=""
cleanup() {
    set +e
    if [[ -n "$MNT" && -d "$MNT" ]]; then
        for m in esp live; do mountpoint -q "$MNT/$m" && umount "$MNT/$m"; done
        rmdir "$MNT" 2>/dev/null
    fi
    [[ -n "$LOOP" ]] && losetup -d "$LOOP" 2>/dev/null
}
trap cleanup EXIT

modprobe loop 2>/dev/null || true
LOOP="$(losetup -Pf --show "$SAIDA")"
log "loop: $LOOP"
partprobe "$LOOP" 2>/dev/null || true
udevadm settle || true
sleep 1
if [[ "$LOOP" =~ [0-9]$ ]]; then
    P2="${LOOP}p2"; P3="${LOOP}p3"
else
    P2="${LOOP}2"; P3="${LOOP}3"
fi

log "particionando"
sgdisk --zap-all "$LOOP"
sgdisk -n 1:0:+1M -t 1:ef02 -c 1:bios "$LOOP"
sgdisk -n 2:0:+512M -t 2:ef00 -c 2:esp "$LOOP"
sgdisk -n 3:0:0 -t 3:8300 -c 3:live "$LOOP"
partprobe "$LOOP" 2>/dev/null || true
udevadm settle || true
sleep 1

mkfs.vfat -F32 -n ASSISTENTE "$P2" >/dev/null
mkfs.ext4 -q -F -L live "$P3"

MNT="$(mktemp -d /tmp/assistente-usb.XXXXXX)"
mkdir -p "$MNT/live" "$MNT/esp"
mount "$P3" "$MNT/live"
mount "$P2" "$MNT/esp"

# -- 3. sistema live mínimo ---------------------------------------------------
PACOTES="systemd,systemd-sysv,initramfs-tools,linux-image-amd64,\
grub-efi-amd64-bin,grub-pc-bin,gdisk,parted,dosfstools,e2fsprogs,\
squashfs-tools,util-linux,rsync,kbd,console-setup,openssh-client,\
curl,ca-certificates,nano,less,file,firmware-linux-free"

log "debootstrap do sistema live (pode baixar ~200 MB)"
DEBIAN_FRONTEND=noninteractive debootstrap --variant=minbase \
    --include="$PACOTES" bookworm "$MNT/live" http://deb.debian.org/debian

UUID_LIVE="$(blkid -s UUID -o value "$P3")"
[[ -n "$UUID_LIVE" ]] || morrer "sem UUID para a partição live"
chroot "$MNT/live" apt-get clean 2>/dev/null || true
rm -rf "$MNT/live/var/lib/apt/lists"/* "$MNT/live/tmp"/*

log "configurando o live"
printf 'instalador\n' > "$MNT/live/etc/hostname"
cat > "$MNT/live/etc/hosts" <<'EOF'
127.0.0.1   localhost
127.0.1.1   instalador
::1         localhost ip6-localhost ip6-loopback
EOF
cat > "$MNT/live/etc/fstab" <<EOF
UUID=$UUID_LIVE  /  ext4  rw,noatime,errors=remount-ro  0 1
EOF
ln -sf /usr/share/zoneinfo/America/Sao_Paulo "$MNT/live/etc/localtime"
printf 'America/Sao_Paulo\n' > "$MNT/live/etc/timezone"
cat > "$MNT/live/etc/default/keyboard" <<'EOF'
XKBMODEL="pc105"
XKBLAYOUT="br"
XKBVARIANT="abnt2"
XKBOPTIONS=""
BACKSPACE="guess"
EOF

# Root sem senha no live: o pendrive dá root a quem tem acesso físico.
chroot "$MNT/live" passwd -l root >/dev/null 2>&1 || true

# Instalador e squashfs na mídia.
install -d -m 0755 "$MNT/live/opt/instalador"
install -m 0755 "$REPO/deploy/install/instalar_em_disco.sh" "$MNT/live/opt/instalador/"
install -m 0755 "$REPO/scripts/ensure_ssh_hostkeys.sh" "$MNT/live/opt/instalador/"
install -m 0644 "$SQUASHFS" "$MNT/live/opt/instalador/assistente-root.squashfs"
cat > "$MNT/live/opt/instalador/LEIA-ME.txt" <<'EOF'
Instalador do Assistente de Casa
================================
O instalador abre automaticamente no tty1. Se precisar reabrir:

    /opt/instalador/instalar_em_disco.sh

Ele apaga os discos escolhidos. Confira com `lsblk` antes.
A instalação é offline; modelo .gguf, Piper e Kokoro são instalados depois.
EOF

# Autologin root no tty1 + execução automática do instalador.
install -d -m 0755 "$MNT/live/etc/systemd/system/getty@tty1.service.d"
cat > "$MNT/live/etc/systemd/system/getty@tty1.service.d/autologin.conf" <<'EOF'
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin root --noclear %I $TERM
EOF
cat > "$MNT/live/root/.bash_profile" <<'EOF'
if [ "$(tty)" = "/dev/tty1" ] && [ -z "${ASSISTENTE_INSTALADOR:-}" ]; then
    export ASSISTENTE_INSTALADOR=1
    /opt/instalador/instalar_em_disco.sh
    echo
    echo "Instalador encerrado. Shell de manutenção. Para reiniciar:"
    echo "  /opt/instalador/instalar_em_disco.sh"
fi
EOF
cat > "$MNT/live/etc/issue" <<'EOF'
Assistente de Casa - Instalador
Digite o disco interno quando solicitado. `lsblk` mostra os discos.
EOF

# -- 4. kernel e GRUB ---------------------------------------------------------
shopt -s nullglob
kernels=("$MNT/live/boot/vmlinuz-"*)
inits=("$MNT/live/boot/initrd.img-"*)
shopt -u nullglob
(( ${#kernels[@]} > 0 )) || morrer "live sem kernel"
(( ${#inits[@]} > 0 )) || morrer "live sem initramfs"
KERNEL_NOME="$(basename "$(printf '%s\n' "${kernels[@]}" | sort -V | tail -1)")"
INITRD_NOME="$(basename "$(printf '%s\n' "${inits[@]}" | sort -V | tail -1)")"
# Cópias reais (não symlinks): alguns firmwares/GRUB não resolvem links no /boot.
cp "$MNT/live/boot/$KERNEL_NOME" "$MNT/live/boot/vmlinuz"
cp "$MNT/live/boot/$INITRD_NOME" "$MNT/live/boot/initrd.img"

if [[ $SEM_EFI -eq 0 ]]; then
    log "instalando GRUB UEFI removível no ESP"
    grub-install --target=x86_64-efi --efi-directory="$MNT/esp" \
        --boot-directory="$MNT/live/boot" --removable --no-nvram
fi
if [[ $SEM_BIOS -eq 0 ]]; then
    log "instalando GRUB BIOS no loop"
    grub-install --target=i386-pc --boot-directory="$MNT/live/boot" \
        --recheck "$LOOP"
fi

mkdir -p "$MNT/live/boot/grub"
cat > "$MNT/live/boot/grub/grub.cfg" <<EOF
set default=0
set timeout=5

menuentry "Instalador do Assistente de Casa" {
    search --no-floppy --fs-uuid --set=root $UUID_LIVE
    linux /boot/vmlinuz root=UUID=$UUID_LIVE rw console=tty0 console=ttyS0,115200n8 loglevel=5
    initrd /boot/initrd.img
}

menuentry "Instalador (modo seguro, sem KMS)" {
    search --no-floppy --fs-uuid --set=root $UUID_LIVE
    linux /boot/vmlinuz root=UUID=$UUID_LIVE rw nomodeset console=tty0 loglevel=5
    initrd /boot/initrd.img
}
EOF

log "sincronizando e desmontando"
sync
umount "$MNT/esp"
umount "$MNT/live"
rmdir "$MNT"
MNT=""
losetup -d "$LOOP"
LOOP=""
trap - EXIT

log "imagem pronta: $SAIDA ($(du -h "$SAIDA" | cut -f1) alocados)"
log "sha256: $(sha256sum "$SAIDA" | awk '{print $1}')"
cat <<EOF

Grave no pendrive (substitua /dev/sdX pelo SEU pendrive, veja lsblk):
  sudo dd if="$SAIDA" of=/dev/sdX bs=8M status=progress conv=fsync
  sync

O pendrive contém um instalador; ele apaga os discos internos escolhidos.
Teste primeiro em uma VM (disco virtio/IDE) antes do hardware real.
EOF
