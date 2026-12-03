#!/usr/bin/env bash
# =============================================================================
# instalar_em_disco.sh - instala o Assistente de Casa no disco, no estilo de um
# instalador Linux. Roda a partir do pendrive gerado por criar_usb_instalador.sh
# (ou de qualquer Debian live com o squashfs ao lado).
#
# O que ele faz:
#   SATA: GPT com bios_grub + ESP + /boot + raiz SquashFS + /models
#   NVMe (ou 2o disco): /memoria ext4
#   - grava a imagem SquashFS direto na particao (root imutavel)
#   - copia kernel/initramfs do squashfs para /boot
#   - instala GRUB UEFI (removivel) e BIOS
#   - grava chaves SSH e authorized_keys persistentes em /memoria
#
# Uso:
#   sudo ./instalar_em_disco.sh                    # interativo
#   sudo ./instalar_em_disco.sh --disco /dev/sda --memoria /dev/nvme0n1 \
#        --ssh-key-arquivo /root/id_ed25519.pub --sim
#   ./instalar_em_disco.sh --disco /dev/sda --dry-run   # só mostra o plano
#
# ATENÇÃO: apaga TODOS os dados dos discos escolhidos. Confira com lsblk.
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

AQUI="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SQUASHFS="${ASSISTENTE_SQUASHFS:-$AQUI/assistente-root.squashfs}"
DISCO=""
MEM_DISCO=""
MEM_SATA_MIB=0          # >0 = cria /memoria no proprio SATA (sem NVMe)
CHAVE_ARQ=""
CHAVE_TEXTO="${ASSISTENTE_SSH_KEY:-}"
CHAVE_PADRAO="$AQUI/chave.pub"
SIM=0
DRY=0
SEM_EFI=0
SEM_BIOS=0

log(){ printf '[instalador %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
aviso(){ printf '[instalador %s] AVISO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
morrer(){ printf '[instalador %s] ERRO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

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

uso() { sed -n '2,/^set -euo pipefail/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --disco) DISCO="$2"; shift 2 ;;
        --memoria) MEM_DISCO="$2"; shift 2 ;;
        --memoria-no-sata) MEM_SATA_MIB="$2"; shift 2 ;;
        --squashfs) SQUASHFS="$2"; shift 2 ;;
        --ssh-key-arquivo) CHAVE_ARQ="$2"; shift 2 ;;
        --ssh-key) CHAVE_TEXTO="$2"; shift 2 ;;
        --sem-efi) SEM_EFI=1; shift ;;
        --sem-bios) SEM_BIOS=1; shift ;;
        --sim) SIM=1; shift ;;
        --dry-run) DRY=1; shift ;;
        -h|--help) uso; exit 0 ;;
        *) morrer "argumento desconhecido: $1 (use --help)" ;;
    esac
done

# A chave pode vir do argumento, do ambiente, da mídia (chave.pub gerada pelo
# workflow) ou ser digitada. SSH é obrigatório: sem chave, não instala.
if [[ -z "$CHAVE_ARQ" && -z "$CHAVE_TEXTO" && -r "$CHAVE_PADRAO" ]]; then
    CHAVE_ARQ="$CHAVE_PADRAO"
fi
trap '[[ -n "${TEMP_CHAVE:-}" ]] && rm -f "$TEMP_CHAVE"' EXIT
if [[ -n "$CHAVE_ARQ" ]]; then
    [[ -r "$CHAVE_ARQ" ]] || morrer "chave pública ilegível: $CHAVE_ARQ"
    validar_chave "$CHAVE_ARQ" || morrer "chave SSH inválida em $CHAVE_ARQ"
fi
if [[ -z "$CHAVE_ARQ" && -n "$CHAVE_TEXTO" ]]; then
    TEMP_CHAVE_TXT="$(mktemp /tmp/assistente-chave.XXXXXX)"
    printf '%s\n' "$CHAVE_TEXTO" > "$TEMP_CHAVE_TXT"
    if ! validar_chave "$TEMP_CHAVE_TXT"; then
        rm -f "$TEMP_CHAVE_TXT"
        morrer "chave SSH inválida em ASSISTENTE_SSH_KEY/--ssh-key"
    fi
    CHAVE_ARQ="$TEMP_CHAVE_TXT"
    TEMP_CHAVE="$TEMP_CHAVE_TXT"
fi

[[ $DRY -eq 1 || $EUID -eq 0 ]] || morrer "rode como root (ou use --dry-run)"
[[ -f "$SQUASHFS" ]] || morrer "squashfs não encontrado: $SQUASHFS (use --squashfs)"
IMG_BYTES=$(stat -c '%s' "$SQUASHFS")
(( IMG_BYTES > 100 * 1024 * 1024 )) || morrer "$SQUASHFS parece pequeno demais ($IMG_BYTES bytes)"

for t in sgdisk partprobe mkfs.vfat mkfs.ext4 dd blkid lsblk mount umount ssh-keygen grub-install; do
    command -v "$t" >/dev/null 2>&1 || morrer "ferramenta ausente: $t"
done

partdev() {
    if [[ "$1" =~ [0-9]$ ]]; then echo "${1}p$2"; else echo "${1}$2"; fi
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


listar_discos() {
    lsblk -dno NAME,SIZE,MODEL,TYPE | awk '$4=="disk" {printf "  /dev/%-8s %-8s %s\n", $1, $2, substr($0, index($0,$3))}'
}

# -- seleção interativa -------------------------------------------------------
if [[ -z "$DISCO" ]]; then
    echo "Discos disponíveis (SATA de 250 GB será o alvo):"
    listar_discos
    echo
    read -r -p "Disco de instalação (ex.: /dev/sda): " DISCO
fi
[[ -n "$DISCO" ]] || morrer "nenhum disco informado"
[[ -b "$DISCO" ]] || morrer "$DISCO não é um dispositivo de bloco"
tipo_disco="$(lsblk -dno TYPE "$DISCO")"
if [[ "$tipo_disco" != "disk" ]]; then
    if [[ $DRY -eq 1 && "$tipo_disco" == "loop" ]]; then
        aviso "$DISCO é loop; aceito apenas em --dry-run (teste de particionamento)"
    else
        morrer "$DISCO não é um disco inteiro (passe /dev/sdX, não partição)"
    fi
fi

if [[ -z "$MEM_DISCO" && "$MEM_SATA_MIB" -eq 0 ]]; then
    echo
    echo "Discos para /memoria (NVMe recomendado):"
    listar_discos
    echo "  0) criar /memoria no próprio SATA (32 GiB) — menos ideal"
    read -r -p "Disco de /memoria (ex.: /dev/nvme0n1) ou 0: " escolha
    if [[ "$escolha" == "0" || -z "$escolha" ]]; then
        MEM_SATA_MIB=32768
    else
        MEM_DISCO="$escolha"
    fi
fi

if [[ -n "$MEM_DISCO" ]]; then
    [[ -b "$MEM_DISCO" ]] || morrer "$MEM_DISCO não é dispositivo de bloco"
    [[ "$(lsblk -dno TYPE "$MEM_DISCO")" == "disk" ]] || morrer "$MEM_DISCO deve ser um disco inteiro"
    [[ "$MEM_DISCO" != "$DISCO" ]] || morrer "/memoria precisa ser outro disco"
fi

# -- segurança: não apagar o pendrive do instalador ---------------------------
if [[ -r /proc/mounts ]]; then
    LIVE_SRC="$(findmnt -n -o SOURCE / 2>/dev/null || true)"
    if [[ -n "$LIVE_SRC" ]]; then
        LIVE_DISCO="$(lsblk -no PKNAME "$LIVE_SRC" 2>/dev/null | head -1 || true)"
        if [[ -n "$LIVE_DISCO" && "/dev/$LIVE_DISCO" == "$DISCO" ]]; then
            morrer "$DISCO é o disco do instalador em execução; escolha o disco interno"
        fi
        if [[ -n "$LIVE_DISCO" && "/dev/$LIVE_DISCO" == "$MEM_DISCO" ]]; then
            morrer "$MEM_DISCO é o disco do instalador em execução"
        fi
    fi
fi

for alvo in "$DISCO" ${MEM_DISCO:+"$MEM_DISCO"}; do
    if [[ -n "$(lsblk -nlo MOUNTPOINT "$alvo" | tr -d '[:space:]')" ]]; then
        morrer "$alvo tem partição montada; desmonte antes"
    fi
done

# -- dimensionamento ----------------------------------------------------------
IMG_MIB=$(( (IMG_BYTES + 1048575) / 1048576 ))
ROOT_MIB=$(( IMG_MIB + IMG_MIB / 5 + 64 ))
DISCO_MIB=$(( $(lsblk -bno SIZE "$DISCO" | head -1) / 1048576 ))
BASE_MIB=$(( 1 + 512 + 1024 + ROOT_MIB ))
if [[ -n "$MEM_DISCO" ]]; then
    MODELS_MIB=$(( DISCO_MIB - BASE_MIB - 8 ))
else
    MODELS_MIB=$(( DISCO_MIB - BASE_MIB - MEM_SATA_MIB - 8 ))
fi
(( MODELS_MIB > 2048 )) || morrer "espaço insuficiente: $DISCO tem ${DISCO_MIB} MiB, precisa de pelo menos $((BASE_MIB+2048)) MiB"
(( IMG_MIB < ROOT_MIB )) || morrer "cálculo inválido de tamanho"

P1="$(partdev "$DISCO" 1)"
P2="$(partdev "$DISCO" 2)"
P3="$(partdev "$DISCO" 3)"
P4="$(partdev "$DISCO" 4)"
P5="$(partdev "$DISCO" 5)"
P6="$(partdev "$DISCO" 6)"
if [[ -n "$MEM_DISCO" ]]; then
    MEM_PART="$(partdev "$MEM_DISCO" 1)"
else
    MEM_PART="$P6"
fi

echo
echo "=== PLANO DE INSTALAÇÃO ==="
echo "  squashfs:     $SQUASHFS ($(( IMG_MIB )) MiB)"
echo "  disco raiz:   $DISCO ($(( DISCO_MIB )) MiB)"
echo "    $P1  bios_grub   1 MiB"
echo "    $P2  ESP       512 MiB (FAT32)"
echo "    $P3  boot     1024 MiB (ext4, ro)"
echo "    $P4  raiz    $(( ROOT_MIB )) MiB (SquashFS)"
echo "    $P5  models  $(( MODELS_MIB )) MiB (ext4)"
if [[ -n "$MEM_DISCO" ]]; then
    echo "  memoria:      $MEM_DISCO -> $MEM_PART (ext4)"
else
    echo "    $P6  memoria $(( MEM_SATA_MIB )) MiB (ext4, no SATA)"
fi
echo "  UEFI: $([[ $SEM_EFI -eq 1 ]] && echo não || echo sim) | BIOS: $([[ $SEM_BIOS -eq 1 ]] && echo não || echo sim)"
echo "==========================="
echo

if [[ $DRY -eq 1 ]]; then
    if [[ -n "$CHAVE_ARQ" ]]; then
        log "chave SSH: $CHAVE_ARQ"
    else
        aviso "sem chave SSH: o build real vai abortar (SSH é obrigatório)"
    fi
    log "dry-run: nenhum comando destrutivo executado"
    exit 0
fi

if [[ $SIM -eq 0 ]]; then
    read -r -p "Digite o caminho do disco para confirmar a destruição dos dados ($DISCO): " confirmacao
    [[ "$confirmacao" == "$DISCO" ]] || morrer "confirmação não confere; abortado"
fi

# -- partição -----------------------------------------------------------------
modprobe loop 2>/dev/null || true
log "particionando $DISCO"
sgdisk --zap-all "$DISCO"
sgdisk -n 1:0:+1M -t 1:ef02 -c 1:bios "$DISCO"
sgdisk -n 2:0:+512M -t 2:ef00 -c 2:esp "$DISCO"
sgdisk -n 3:0:+1024M -t 3:8300 -c 3:boot "$DISCO"
sgdisk -n 4:0:+"${ROOT_MIB}"M -t 4:8300 -c 4:raiz "$DISCO"
if [[ -n "$MEM_DISCO" ]]; then
    sgdisk -n 5:0:0 -t 5:8300 -c 5:models "$DISCO"
else
    sgdisk -n 5:0:+"${MODELS_MIB}"M -t 5:8300 -c 5:models "$DISCO"
    sgdisk -n 6:0:0 -t 6:8300 -c 6:memoria "$DISCO"
fi
aguardar_particoes "$DISCO" 1 2 3 4 5 \
    || morrer "partições de $DISCO não apareceram em /dev (kernel/udev)"

log "formatando"
mkfs.vfat -F32 -n ESP "$P2" >/dev/null
mkfs.ext4 -q -F -L boot "$P3"
mkfs.ext4 -q -F -L models "$P5"

log "gravando squashfs em $P4"
dd if="$SQUASHFS" of="$P4" bs=4M conv=fsync status=progress
udevadm settle || true

if [[ -n "$MEM_DISCO" ]]; then
    log "preparando /memoria em $MEM_DISCO"
    sgdisk --zap-all "$MEM_DISCO"
    sgdisk -n 1:0:0 -t 1:8300 -c 1:memoria "$MEM_DISCO"
    aguardar_particoes "$MEM_DISCO" 1 \
        || morrer "partição de /memoria não apareceu em /dev"
fi
mkfs.ext4 -q -F -L memoria "$MEM_PART"

# -- montagem e bootloader ----------------------------------------------------
WORK="$(mktemp -d /tmp/assistente-install.XXXXXX)"
cleanup() {
    set +e
    [[ -n "${TEMP_CHAVE:-}" ]] && rm -f "$TEMP_CHAVE"
    for m in memoria esp raiz boot; do
        mountpoint -q "$WORK/$m" && umount "$WORK/$m"
    done
    rmdir "$WORK" 2>/dev/null
}
trap cleanup EXIT

mkdir -p "$WORK"/{boot,esp,raiz,memoria}
mount "$P3" "$WORK/boot"
mount -o loop,ro "$SQUASHFS" "$WORK/raiz"
mount "$P2" "$WORK/esp"
mount "$MEM_PART" "$WORK/memoria"

shopt -s nullglob
kernels=("$WORK/raiz/boot/vmlinuz-"*)
inits=("$WORK/raiz/boot/initrd.img-"*)
shopt -u nullglob
(( ${#kernels[@]} > 0 )) || morrer "squashfs sem kernel em /boot (rootfs incompleto)"
(( ${#inits[@]} > 0 )) || morrer "squashfs sem initramfs em /boot"
KERNEL="$(printf '%s\n' "${kernels[@]}" | sort -V | tail -1)"
INITRD="$(printf '%s\n' "${inits[@]}" | sort -V | tail -1)"
cp "$KERNEL" "$WORK/boot/vmlinuz"
cp "$INITRD" "$WORK/boot/initrd.img"
log "kernel: $(basename "$KERNEL")"

BOOT_OK=0
if [[ $SEM_EFI -eq 0 ]]; then
    if grub-install --target=x86_64-efi --efi-directory="$WORK/esp" \
        --boot-directory="$WORK/boot" --removable --no-nvram >/tmp/grub-efi.log 2>&1; then
        log "GRUB UEFI instalado (removível: /EFI/BOOT/BOOTX64.EFI)"
        BOOT_OK=1
    else
        aviso "GRUB UEFI falhou (veja /tmp/grub-efi.log)"
    fi
fi
if [[ $SEM_BIOS -eq 0 ]]; then
    if grub-install --target=i386-pc --boot-directory="$WORK/boot" \
        --recheck "$DISCO" >/tmp/grub-bios.log 2>&1; then
        log "GRUB BIOS instalado em $DISCO"
        BOOT_OK=1
    else
        aviso "GRUB BIOS falhou (veja /tmp/grub-bios.log)"
    fi
fi
(( BOOT_OK == 1 )) || morrer "nenhum bootloader foi instalado; disco NÃO está bootável"

# SquashFS NÃO tem UUID de filesystem (blkid só mostra TYPE). O identificador
# estável é o PARTUUID da partição GPT, que não muda ao regravar a imagem.
PARTUUID_RAIZ="$(blkid -s PARTUUID -o value "$P4" 2>/dev/null || true)"
if [[ -z "$PARTUUID_RAIZ" ]]; then
    PARTUUID_RAIZ="$(sgdisk -i 4 "$DISCO" | awk -F': ' 'tolower($1) ~ /partition unique guid/ {print $2}')"
fi
[[ -n "$PARTUUID_RAIZ" ]] || morrer "não foi possível ler o PARTUUID da raiz em $P4"
PARTUUID_RAIZ="${PARTUUID_RAIZ,,}"
UUID_BOOT="$(blkid -s UUID -o value "$P3")"
[[ -n "$UUID_BOOT" ]] || morrer "não foi possível ler o UUID de /boot em $P3"
# A topologia de CPU foi resolvida no build (config/hardware.json) e gravada
# dentro do SquashFS. O instalador apenas reaproveita: assim a mesma mídia
# instala o perfil que foi realmente construído, sem duplicar regras aqui.
CMDLINE_PERFIL=""
if [[ -r "$WORK/raiz/etc/assistente/kernel-cmdline.txt" ]]; then
    CMDLINE_PERFIL="$(tr -d '\n' < "$WORK/raiz/etc/assistente/kernel-cmdline.txt")"
fi
if [[ -z "$CMDLINE_PERFIL" ]]; then
    aviso "squashfs sem kernel-cmdline.txt; usando a topologia padrão do AGENTS.md"
    CMDLINE_PERFIL="isolcpus=0-10 nohz_full=0-10 rcu_nocbs=0-10 transparent_hugepage=madvise nowatchdog"
fi
PARAMS="ro rootfstype=squashfs $CMDLINE_PERFIL loglevel=4 quiet"
log "kernel: $PARAMS"

cat > "$WORK/boot/grub/grub.cfg" <<EOF
set default=0
set timeout=5

menuentry "Assistente de Casa (imutável)" {
    search --no-floppy --fs-uuid --set=root $UUID_BOOT
    linux /vmlinuz root=PARTUUID=$PARTUUID_RAIZ $PARAMS
    initrd /initrd.img
}

menuentry "Assistente de Casa (diagnóstico, log verboso)" {
    search --no-floppy --fs-uuid --set=root $UUID_BOOT
    linux /vmlinuz root=PARTUUID=$PARTUUID_RAIZ $PARAMS loglevel=7 systemd.log_level=debug
    initrd /initrd.img
}

menuentry "Assistente de Casa (sem isolamento de CPU)" {
    search --no-floppy --fs-uuid --set=root $UUID_BOOT
    linux /vmlinuz root=PARTUUID=$PARTUUID_RAIZ ro rootfstype=squashfs loglevel=5
    initrd /initrd.img
}

menuentry "Recuperação (shell root no console)" {
    search --no-floppy --fs-uuid --set=root $UUID_BOOT
    linux /vmlinuz root=PARTUUID=$PARTUUID_RAIZ ro rootfstype=squashfs init=/bin/bash
    initrd /initrd.img
}
EOF

# -- SSH em /memoria ----------------------------------------------------------
ENSURE="$AQUI/ensure_ssh_hostkeys.sh"
[[ -x "$ENSURE" ]] || ENSURE="$AQUI/../../scripts/ensure_ssh_hostkeys.sh"
if [[ -x "$ENSURE" ]]; then
    ASSISTENTE_MEMORIA="$WORK/memoria" ASSISTENTE_USER=assistente "$ENSURE" || \
        aviso "não foi possível pré-gerar chaves SSH (o serviço fará no 1o boot)"
else
    aviso "ensure_ssh_hostkeys.sh não encontrado; chaves serão geradas no 1o boot"
fi

CHAVES="$WORK/memoria/etc/ssh/authorized_keys/assistente"
install -d -m 0755 "$WORK/memoria/etc/ssh" "$(dirname "$CHAVES")"
if [[ ! -s "$WORK/memoria/etc/ssh/ssh_host_ed25519_key" ]]; then
    ssh-keygen -q -t ed25519 -N "" \
        -C "assistente@instalador" \
        -f "$WORK/memoria/etc/ssh/ssh_host_ed25519_key" \
        || morrer "não foi possível gerar a host key SSH"
    chmod 0600 "$WORK/memoria/etc/ssh/ssh_host_ed25519_key"
    chmod 0644 "$WORK/memoria/etc/ssh/ssh_host_ed25519_key.pub"
fi

if [[ -n "$CHAVE_ARQ" ]]; then
    cat "$CHAVE_ARQ" >> "$CHAVES"
elif [[ -n "$CHAVE_TEXTO" ]]; then
    printf '%s\n' "$CHAVE_TEXTO" >> "$CHAVES"
elif [[ -t 0 ]]; then
    read -r -p "Cole a chave pública SSH (obrigatória): " chave
    [[ -n "$chave" ]] && printf '%s\n' "$chave" >> "$CHAVES"
fi
if [[ ! -s "$CHAVES" ]]; then
    morrer "SSH é obrigatório: forneça --ssh-key-arquivo/--ssh-key ou embarque chave.pub na mídia"
fi
sort -u -o "$CHAVES" "$CHAVES"
validar_chave "$CHAVES" || morrer "a chave fornecida não é uma chave pública válida"
chmod 0644 "$CHAVES"
chown root:root "$CHAVES" 2>/dev/null || true
log "chave SSH gravada em /memoria/etc/ssh/authorized_keys/assistente"

cat > "$WORK/memoria/etc/instalacao.json" <<EOF
{
  "instalado_em": "$(date -Iseconds)",
  "disco": "$DISCO",
  "memoria": "${MEM_DISCO:-$MEM_SATA_MIB MiB no SATA}",
  "partuuid_raiz": "$PARTUUID_RAIZ",
  "hostname": "assistente"
}
EOF

sync
log "desmontando"
cleanup
trap - EXIT
sync

echo
log "instalação concluída"
log "remova o pendrive e reinicie; ajuste a ordem de boot no BIOS se necessário"
log "SSH: assistente@<ip> (somente chave pública), após o serviço subir"
log "se o sistema não bootar: use o menu 'sem isolamento' ou o console serial"
