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
#   sudo ./deploy/install/criar_usb_instalador.sh --perfil-cpu epyc-16c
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
#
# Topologia de CPU: use --perfil-cpu NOME (ou perfil_ativo="auto" no
# config/hardware.json) para gerar a imagem para outra máquina. O padrão é o
# Xeon E5-2673 v3 do AGENTS.md.
# =============================================================================
set -euo pipefail
IFS=$'\n\t'
export DEBIAN_FRONTEND=noninteractive

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SAIDA="${ASSISTENTE_OUT:-$REPO/build/out}/assistente-instalador.img"
TAMANHO="5G"
SUITE="bookworm"
SQUASHFS="${ASSISTENTE_OUT:-$REPO/build/out}/assistente-root.squashfs"
ROOTFS="${ASSISTENTE_ROOTFS:-$REPO/build/rootfs}"
CACHE_DIR="${ASSISTENTE_DEBOOTSTRAP_CACHE:-}"
CHAVE_ARQ=""
CHAVE_TEXTO="${ASSISTENTE_SSH_KEY:-}"
CHAVE_PADRAO="${ASSISTENTE_SSH_KEY_FILE:-$REPO/deploy/install/chave.pub}"
PULAR_ROOTFS=0
PERFIL_CPU="${ASSISTENTE_CPU_PERFIL:-}"
DRY=0
SEM_EFI=0
SEM_BIOS=0

log(){ printf '[usb %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
aviso(){ printf '[usb %s] AVISO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
morrer(){ printf '[usb %s] ERRO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

validar_chave() {
    local arquivo="$1" linha invalidas=0 validas=0
    [[ -s "$arquivo" ]] || return 1
    while IFS= read -r linha || [[ -n "$linha" ]]; do
        linha="${linha%$'\r'}"
        [[ -z "${linha// }" ]] && continue
        if [[ "$linha" =~ ^(ssh-ed25519|ssh-rsa|ecdsa-sha2-[a-z0-9-]+|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)[[:space:]]+[A-Za-z0-9+/=]+ ]]; then
            validas=$((validas + 1))
        else
            printf 'linha de chave inválida: %.60s\n' "$linha" >&2
            invalidas=$((invalidas + 1))
        fi
    done < "$arquivo"
    [[ $invalidas -eq 0 && $validas -gt 0 ]]
}

# Lê o major:minor que o KERNEL registrou para a partição (vazio se não existe).
particao_sysfs() {  # particao_sysfs <disco> <n>
    cat "/sys/block/$(basename "$1")/$(basename "$(partdev "$1" "$2")")/dev" 2>/dev/null
}

# Major:minor decimal do node em /dev.
node_dev() {  # node_dev <caminho>
    local saida
    saida="$(stat -c '%Hr %Lr' "$1" 2>/dev/null || true)"
    if [[ "$saida" =~ ^[0-9]+\ [0-9]+$ ]]; then
        printf '%s:%s' "${saida%% *}" "${saida##* }"
        return 0
    fi
    # coreutils antigo: %t/%T em hexadecimal.
    saida="$(stat -c '%t %T' "$1" 2>/dev/null || true)"
    [[ -n "$saida" ]] || return 1
    printf '%d:%d' "$((16#${saida%% *}))" "$((16#${saida##* }))"
}

# Node pronto = existe E aponta para o mesmo device que o kernel registrou.
# Sem a comparação, um node velho de outro loop (mesmo nome, minor diferente)
# faz o mkfs/fsck falhar com "No such device or address".
particao_pronta() {  # particao_pronta <disco> <n>
    local part mm real
    part="$(partdev "$1" "$2")"
    [[ -b "$part" ]] || return 1
    mm="$(particao_sysfs "$1" "$2")"
    [[ -n "$mm" ]] || return 0          # kernel sem sysfs: confia no node
    real="$(node_dev "$part")" || return 0
    [[ "$real" == "$mm" ]]
}

# Garante que os nodes /dev/<disco>N existam e correspondam ao kernel.
# `partprobe` só atualiza a tabela: quem cria os arquivos em /dev é o udev.
# Em container/live sem udev os nodes podem faltar ou estar desatualizados.
aguardar_particoes() {  # aguardar_particoes <disco> <n> [n...]
    local disco="$1"; shift
    local n part mm major minor faltando
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        faltando=0
        for n in "$@"; do
            particao_pronta "$disco" "$n" || faltando=1
        done
        (( faltando == 0 )) && return 0
        for n in "$@"; do
            part="$(partdev "$disco" "$n")"
            particao_pronta "$disco" "$n" && continue
            mm="$(particao_sysfs "$disco" "$n")"
            [[ -n "$mm" ]] || continue   # kernel ainda não registrou
            major="${mm%%:*}"; minor="${mm##*:}"
            rm -f "$part" 2>/dev/null
            mknod "$part" b "$major" "$minor" 2>/dev/null \
                || mknod -m 0660 "$part" b "$major" "$minor" 2>/dev/null || true
            chmod 0660 "$part" 2>/dev/null || true
        done
        partprobe "$disco" 2>/dev/null || true
        command -v partx >/dev/null 2>&1 && partx -a "$disco" 2>/dev/null || true
        udevadm settle 2>/dev/null || true
        sleep 1
    done
    for n in "$@"; do
        particao_pronta "$disco" "$n" || return 1
    done
    return 0
}

perfil_ativo() {  # nome do perfil marcado em hardware.json
    python3 - "$1" <<'PY'
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        print(json.load(fh).get("perfil_ativo", "indefinido"))
except Exception:
    print("indefinido")
PY
}

uso() { sed -n '2,/^set -euo pipefail/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --saida) SAIDA="$2"; shift 2 ;;
        --tamanho) TAMANHO="$2"; shift 2 ;;
        --suite) SUITE="$2"; shift 2 ;;
        --squashfs) SQUASHFS="$2"; shift 2 ;;
        --ssh-key-arquivo) CHAVE_ARQ="$2"; shift 2 ;;
        --ssh-key) CHAVE_TEXTO="$2"; shift 2 ;;
        --cache-dir) CACHE_DIR="$2"; shift 2 ;;
        --perfil-cpu) PERFIL_CPU="$2"; shift 2 ;;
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

TEMP_CHAVE=""
trap '[[ -n "$TEMP_CHAVE" ]] && rm -f "$TEMP_CHAVE"' EXIT
if [[ -z "$CHAVE_ARQ" && -n "$CHAVE_TEXTO" ]]; then
    TEMP_CHAVE="$(mktemp /tmp/assistente-chave.XXXXXX)"
    printf '%s\n' "$CHAVE_TEXTO" > "$TEMP_CHAVE"
    chmod 0600 "$TEMP_CHAVE"
    CHAVE_ARQ="$TEMP_CHAVE"
fi
if [[ -z "$CHAVE_ARQ" && -r "$CHAVE_PADRAO" ]]; then
    CHAVE_ARQ="$CHAVE_PADRAO"
fi
if [[ -n "$CHAVE_ARQ" && ! -r "$CHAVE_ARQ" ]]; then
    morrer "chave pública ilegível: $CHAVE_ARQ"
fi
if [[ -n "$CHAVE_ARQ" ]] && ! validar_chave "$CHAVE_ARQ"; then
    morrer "chave SSH inválida (use ssh-ed25519, ssh-rsa ou ecdsa)"
fi

# Valida o perfil ANTES de gastar 20 minutos de debootstrap.
if [[ -n "$PERFIL_CPU" ]]; then
    [[ -r "$REPO/scripts/perfil_cpu.py" ]] || morrer "resolvedor ausente: scripts/perfil_cpu.py"
    perfil_json="$(python3 "$REPO/scripts/perfil_cpu.py" mostrar --perfil "$PERFIL_CPU" \
        --config "$REPO/config/hardware.json")" \
        || morrer "perfil de CPU inválido: $PERFIL_CPU (veja: scripts/perfil_cpu.py listar)"
    # `auto` lê a topologia DESTA máquina. Em build cruzado (CI, notebook) o
    # aviso do resolvedor é a única chance de notar o perfil errado antes do
    # debootstrap — não engolir.
    aviso_perfil="$(printf '%s' "$perfil_json" | python3 -c \
        'import json,sys; print(json.load(sys.stdin).get("aviso", ""))')"
    [[ -z "$aviso_perfil" ]] || aviso "$aviso_perfil"
    export ASSISTENTE_CPU_PERFIL="$PERFIL_CPU"
fi

if [[ $DRY -eq 1 ]]; then
    echo "Plano:"
    echo "  rootfs:   $ROOTFS"
    echo "  squashfs: $SQUASHFS"
    echo "  cache:    ${CACHE_DIR:-<nenhum>}"
    echo "  imagem:   $SAIDA ($TAM_MIB MiB)"
    echo "  live:     Debian $SUITE + instalador + squashfs"
    echo "  boot:     GRUB UEFI removível + BIOS"
    echo "  chave SSH: ${CHAVE_ARQ:-AUSENTE (obrigatória para gerar a imagem)}"
    echo "  perfil CPU: ${PERFIL_CPU:-$(perfil_ativo "$REPO/config/hardware.json")}"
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
if [[ -z "$CHAVE_ARQ" ]]; then
    morrer "SSH é obrigatório: passe --ssh-key-arquivo, --ssh-key ou crie $CHAVE_PADRAO"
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
        args_rootfs=(--suite "$SUITE")
        [[ -n "$CACHE_DIR" ]] && args_rootfs+=(--cache-dir "$CACHE_DIR")
        "$REPO/deploy/install/preparar_rootfs.sh" "${args_rootfs[@]}"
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
# Espaço em disco: a imagem é esparsa, mas o conteúdo (live + squashfs) ocupa
# espaço real. Sem esta checagem o build morre no meio do debootstrap em um
# runner ou VM pequena.
DIR_SAIDA="$(dirname "$SAIDA")"
LIVRE_MIB=$(df -Pm "$DIR_SAIDA" | awk 'NR==2 {print $4}')
(( LIVRE_MIB >= TAM_MIB + 2048 )) || morrer \
    "espaço insuficiente em $DIR_SAIDA: ${LIVRE_MIB} MiB livres, precisa ~$((TAM_MIB + 2048)) MiB (imagem $TAM_MIB MiB + squashfs/rootfs)"

log "criando imagem esparsa de $TAMANHO em $SAIDA"
truncate -s "$TAMANHO" "$SAIDA"

LOOP=""
MNT=""
cleanup() {
    set +e
    [[ -n "${TEMP_CHAVE:-}" ]] && rm -f "$TEMP_CHAVE"
    if [[ -n "$MNT" && -d "$MNT" ]]; then
        for m in esp live; do
            mountpoint -q "$MNT/$m" && umount "$MNT/$m"
            rmdir "$MNT/$m" 2>/dev/null
        done
        rmdir "$MNT" 2>/dev/null
    fi
    [[ -n "$LOOP" ]] && losetup -d "$LOOP" 2>/dev/null
}
trap cleanup EXIT

modprobe loop 2>/dev/null || true
LOOP="$(losetup -Pf --show "$SAIDA")"
log "loop: $LOOP"
partdev() { if [[ "$1" =~ [0-9]$ ]]; then echo "${1}p$2"; else echo "${1}$2"; fi; }
P2="$(partdev "$LOOP" 2)"
P3="$(partdev "$LOOP" 3)"

log "particionando"
sgdisk --zap-all "$LOOP"
sgdisk -n 1:0:+1M -t 1:ef02 -c 1:bios "$LOOP"
sgdisk -n 2:0:+512M -t 2:ef00 -c 2:esp "$LOOP"
sgdisk -n 3:0:0 -t 3:8300 -c 3:live "$LOOP"
aguardar_particoes "$LOOP" 2 3 \
    || morrer "partições da imagem não apareceram em /dev após sgdisk"

mkfs.vfat -F32 -n ASSISTENTE "$P2" >/dev/null
mkfs.ext4 -q -F -L live "$P3"

MNT="$(mktemp -d /tmp/assistente-usb.XXXXXX)"
mkdir -p "$MNT/live" "$MNT/esp"
mount "$P3" "$MNT/live"
mount "$P2" "$MNT/esp"

# -- 3. sistema live mínimo ---------------------------------------------------
PACOTES="systemd,systemd-sysv,initramfs-tools,linux-image-amd64,\
grub-efi-amd64-bin,grub-pc-bin,grub2-common,mtools,gdisk,parted,\
dosfstools,e2fsprogs,squashfs-tools,util-linux,rsync,kbd,console-setup,\
openssh-client,curl,ca-certificates,nano,less,file,kmod,firmware-linux-free"

DEBOOT_ARGS=(--variant=minbase --include="$PACOTES")
if [[ -n "$CACHE_DIR" ]]; then
    mkdir -p "$CACHE_DIR"
    DEBOOT_ARGS+=(--cache-dir="$CACHE_DIR")
    log "cache de .deb: $CACHE_DIR"
fi
log "debootstrap do sistema live (pode baixar ~200 MB)"
DEBIAN_FRONTEND=noninteractive debootstrap "${DEBOOT_ARGS[@]}" \
    "$SUITE" "$MNT/live" http://deb.debian.org/debian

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
cat > "$MNT/live/opt/instalador/run_instalador.sh" <<'EOF'
#!/usr/bin/env bash
# Executado pelo instalador.service no tty1. Após o instalador, deixa um shell
# root de manutenção (sem login/PAM, já que o root do live é bloqueado).
set -u
/opt/instalador/instalar_em_disco.sh
echo
echo "Instalador encerrado. Shell de manutenção (root) no tty1."
echo "Para reinstalar: /opt/instalador/instalar_em_disco.sh"
exec /bin/bash
EOF
chmod 0755 "$MNT/live/opt/instalador/run_instalador.sh"
install -m 0644 "$SQUASHFS" "$MNT/live/opt/instalador/assistente-root.squashfs"
install -m 0644 "$CHAVE_ARQ" "$MNT/live/opt/instalador/chave.pub"
HASH_CHAVE="$(sha256sum "$MNT/live/opt/instalador/chave.pub" | awk '{print $1}')"
FINGERPRINT="$(ssh-keygen -lf "$MNT/live/opt/instalador/chave.pub" 2>/dev/null | awk '{print $2}' || true)"
log "chave SSH embutida: ${FINGERPRINT:-sha256:$HASH_CHAVE}"
cat > "$MNT/live/opt/instalador/LEIA-ME.txt" <<'EOF'
Instalador do Assistente de Casa
================================
O instalador abre automaticamente no tty1. Se precisar reabrir:

    /opt/instalador/instalar_em_disco.sh

Ele apaga os discos escolhidos. Confira com `lsblk` antes.
A instalação é offline; modelo .gguf, Piper e Kokoro são instalados depois.
EOF

# Instalador como serviço no tty1 (sem login/PAM): funciona mesmo com root
# bloqueado e garante que o instalador sempre abre após o boot.
install -d -m 0755 "$MNT/live/etc/systemd/system/multi-user.target.wants"
cat > "$MNT/live/etc/systemd/system/instalador.service" <<'EOF'
[Unit]
Description=Instalador do Assistente de Casa (tty1)
After=systemd-user-sessions.service
Conflicts=getty@tty1.service

[Service]
Type=idle
ExecStart=/opt/instalador/run_instalador.sh
StandardInput=tty
StandardOutput=tty
StandardError=tty
TTYPath=/dev/tty1
TTYReset=yes
TTYVHangup=yes
TTYVTDisallocate=no
Restart=no
KillMode=process

[Install]
WantedBy=multi-user.target
EOF
ln -sfn ../instalador.service "$MNT/live/etc/systemd/system/multi-user.target.wants/instalador.service"
# Sem desktop: o alvo padrão é multi-user, onde o instalador está pendurado.
ln -sfn /lib/systemd/system/multi-user.target \
    "$MNT/live/etc/systemd/system/default.target"
# Impede que o getty dispute o tty1 com o instalador.
ln -sfn /dev/null "$MNT/live/etc/systemd/system/getty@tty1.service"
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

BOOT_OK=0
if [[ $SEM_EFI -eq 0 ]]; then
    log "instalando GRUB UEFI removível no ESP"
    if grub-install --target=x86_64-efi --efi-directory="$MNT/esp" \
        --boot-directory="$MNT/live/boot" --removable --no-nvram; then
        BOOT_OK=1
    else
        aviso "GRUB UEFI falhou"
    fi
fi
if [[ $SEM_BIOS -eq 0 ]]; then
    log "instalando GRUB BIOS no loop"
    if grub-install --target=i386-pc --boot-directory="$MNT/live/boot" \
        --recheck "$LOOP"; then
        BOOT_OK=1
    else
        aviso "GRUB BIOS falhou"
    fi
fi
(( BOOT_OK == 1 )) || morrer "nenhum bootloader foi instalado"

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

# Em UEFI removível, o grubx64.efi procura grub.cfg em /EFI/BOOT na ESP.
# Este bridge aponta para o grub.cfg real na partição live.
if [[ -d "$MNT/esp/EFI/BOOT" ]]; then
    cat > "$MNT/esp/EFI/BOOT/grub.cfg" <<EOF
search --no-floppy --fs-uuid --set=root $UUID_LIVE
set prefix=(\$root)/boot/grub
configfile \$prefix/grub.cfg
EOF
fi

log "sincronizando e desmontando"
sync
umount "$MNT/esp"
umount "$MNT/live"
# rmdir só remove diretório vazio: os pontos de montagem esp/ e live/ ficam
# para trás depois do umount e precisam sair antes do diretório raiz.
rmdir "$MNT/esp" "$MNT/live" "$MNT" 2>/dev/null || true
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
