#!/usr/bin/env bash
# =============================================================================
# validar_imagem.sh - verifica a imagem do pendrive antes de publicá-la.
#
# Checa GPT, partições, FAT32/ESP, ext4 do live, GRUB UEFI+BIOS, kernel,
# instalador, chave SSH embutida e o SquashFS interno (systemd, SSH, fstab,
# sudoers e ausência de dados em /memoria e /models).
#
# Uso (root, pois usa loop/mount):
#   sudo ./validar_imagem.sh --imagem build/out/assistente-instalador.img
#   sudo ./validar_imagem.sh --imagem ... --sem-efi --sem-bios
#   ./validar_imagem.sh --imagem ... --dry-run    # só o plano
#
# Códigos: 0 tudo OK; 1 falha de validação; 2 uso/ambiente.
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

IMAGEM=""
EXIGIR_EFI=1
EXIGIR_BIOS=1
EXIGIR_CHAVE=1
DRY=0
LOOP=""
MNT=""

log(){ printf '[validar %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
falha(){ printf '[validar %s] FALHA: %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }
aviso(){ printf '[validar %s] AVISO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; }

uso() { sed -n '2,/^set -euo pipefail/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --imagem) IMAGEM="$2"; shift 2 ;;
        --sem-efi) EXIGIR_EFI=0; shift ;;
        --sem-bios) EXIGIR_BIOS=0; shift ;;
        --sem-chave) EXIGIR_CHAVE=0; shift ;;
        --dry-run) DRY=1; shift ;;
        -h|--help) uso; exit 0 ;;
        *) falha "argumento desconhecido: $1 (use --help)" ;;
    esac
done

[[ -n "$IMAGEM" ]] || falha "informe --imagem"
[[ -f "$IMAGEM" ]] || falha "imagem não encontrada: $IMAGEM"

if [[ $DRY -eq 1 ]]; then
    echo "imagem: $IMAGEM"
    echo "EFI: $EXIGIR_EFI | BIOS: $EXIGIR_BIOS | chave SSH: $EXIGIR_CHAVE"
    exit 0
fi

(( $(stat -c '%s' "$IMAGEM") > 1024 * 1024 * 1024 )) || falha "imagem pequena demais"

for t in losetup sgdisk partprobe blkid lsblk udevadm mount umount unsquashfs e2fsck fsck.vfat; do
    command -v "$t" >/dev/null 2>&1 || falha "ferramenta ausente: $t"
done
[[ $EUID -eq 0 ]] || falha "rode como root (usa losetup/mount)"

cleanup() {
    set +e
    if [[ -n "$MNT" && -d "$MNT" ]]; then
        mountpoint -q "$MNT/esp" && umount "$MNT/esp"
        mountpoint -q "$MNT/live" && umount "$MNT/live"
        rmdir "$MNT" 2>/dev/null
    fi
    [[ -n "$LOOP" ]] && losetup -d "$LOOP" 2>/dev/null
}
trap cleanup EXIT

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


partdev() { if [[ "$1" =~ [0-9]$ ]]; then echo "${1}p$2"; else echo "${1}$2"; fi; }

# Tipo GPT da partição. `lsblk PARTTYPE` lê o banco do udev, que pode estar
# vazio (container, live sem systemd-udevd). Cai para o próprio GPT via sgdisk.
tipo_particao() {  # tipo_particao <disco> <n>
    local disco="$1" n="$2" part tipo
    part="$(partdev "$disco" "$n")"
    tipo="$(lsblk -no PARTTYPE "$part" 2>/dev/null | tr 'A-F' 'a-f' | tr -d '[:space:]')"
    if [[ -z "$tipo" ]]; then
        tipo="$(sgdisk -i "$n" "$disco" 2>/dev/null \
            | awk -F': *' '/Partition GUID code/ {print $2}' \
            | awk '{print tolower($1)}')"
    fi
    printf '%s' "$tipo"
}

log "verificando tabela GPT"
sgdisk -v "$IMAGEM" | tail -3
sgdisk -p "$IMAGEM" | sed -n '1,12p'

modprobe loop 2>/dev/null || true
LOOP="$(losetup -Pf --show "$IMAGEM")"
P2="$(partdev "$LOOP" 2)"; P3="$(partdev "$LOOP" 3)"
aguardar_particoes "$LOOP" 1 2 3 \
    || falha "partições esperadas não existem em $LOOP (kernel/udev)"

tipo1="$(tipo_particao "$LOOP" 1)"
tipo2="$(tipo_particao "$LOOP" 2)"
[[ "$tipo1" == "21686148-6449-6e6f-744e-656564454649" ]] \
    || falha "p1 não é bios_grub (PARTTYPE=$tipo1)"
[[ "$tipo2" == "c12a7328-f81f-11d2-ba4b-00a0c93ec93b" ]] \
    || falha "p2 não é ESP (PARTTYPE=$tipo2)"
log "p1=bios_grub p2=ESP p3=live"

log "verificando sistemas de arquivos"
fsck.vfat -n "$P2" >/dev/null || falha "FAT32 da ESP inválida"
e2fsck -fn "$P3" >/dev/null || falha "ext4 do live inválido"

MNT="$(mktemp -d /tmp/validar-imagem.XXXXXX)"
mkdir -p "$MNT/live" "$MNT/esp"
mount -o ro "$P2" "$MNT/esp"
mount -o ro "$P3" "$MNT/live"

if [[ $EXIGIR_EFI -eq 1 ]]; then
    [[ -s "$MNT/esp/EFI/BOOT/BOOTX64.EFI" ]] || falha "BOOTX64.EFI ausente na ESP"
    [[ -s "$MNT/esp/EFI/BOOT/grub.cfg" ]] || falha "bridge grub.cfg ausente na ESP"
    grep -q '^search ' "$MNT/esp/EFI/BOOT/grub.cfg" || falha "bridge grub.cfg sem search"
    log "GRUB UEFI presente"
fi
if [[ $EXIGIR_BIOS -eq 1 ]]; then
    # boot.img no MBR começa com assinatura 0x55AA no offset 510.
    assinatura="$(dd if="$IMAGEM" bs=1 skip=510 count=2 status=none | od -An -tx1 | tr -d ' \n')"
    [[ "$assinatura" == "55aa" ]] || falha "MBR sem assinatura de boot (BIOS)"
    [[ -s "$MNT/live/boot/grub/i386-pc/core.img" ]] || aviso "core.img não encontrado no live"
    log "GRUB BIOS presente"
fi

[[ -s "$MNT/live/boot/vmlinuz" ]] || falha "kernel do live ausente"
[[ -s "$MNT/live/boot/initrd.img" ]] || falha "initramfs do live ausente"
[[ -s "$MNT/live/boot/grub/grub.cfg" ]] || falha "grub.cfg do live ausente"
UUID_LIVE="$(blkid -s UUID -o value "$P3")"
[[ -n "$UUID_LIVE" ]] || falha "live sem UUID"
grep -q "root=UUID=$UUID_LIVE" "$MNT/live/boot/grub/grub.cfg" \
    || falha "grub.cfg do live não aponta para root=UUID=$UUID_LIVE"

for arquivo in instalar_em_disco.sh ensure_ssh_hostkeys.sh \
               run_instalador.sh assistente-root.squashfs LEIA-ME.txt; do
    [[ -s "$MNT/live/opt/instalador/$arquivo" ]] \
        || falha "arquivo ausente no live: /opt/instalador/$arquivo"
done
bash -n "$MNT/live/opt/instalador/instalar_em_disco.sh" \
    || falha "instalador com erro de sintaxe"
bash -n "$MNT/live/opt/instalador/run_instalador.sh" \
    || falha "run_instalador.sh com erro de sintaxe"
grep -q 'SSH é obrigatório' "$MNT/live/opt/instalador/instalar_em_disco.sh" \
    || falha "instalador não exige SSH"

if [[ $EXIGIR_CHAVE -eq 1 ]]; then
    [[ -s "$MNT/live/opt/instalador/chave.pub" ]] || falha "chave SSH não embutida"
    grep -Eq '^(ssh-ed25519|ssh-rsa|ecdsa-sha2-[a-z0-9-]+|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com)[[:space:]]+[A-Za-z0-9+/=]+' \
        "$MNT/live/opt/instalador/chave.pub" || falha "chave SSH embutida inválida"
    log "chave SSH embutida: $(ssh-keygen -lf "$MNT/live/opt/instalador/chave.pub" | awk '{print $2}')"
fi

SQ="$MNT/live/opt/instalador/assistente-root.squashfs"
unsquashfs -s "$SQ" >/dev/null || falha "squashfs interno inválido"
LISTA="$(unsquashfs -l "$SQ")"
for arquivo in \
    opt/assistente/orchestrator/assistente/main.py \
    opt/assistente/scripts/swap_gguf.sh \
    opt/assistente/deploy/install/instalar_em_disco.sh \
    etc/fstab \
    etc/machine-id \
    etc/assistente/cpu.env \
    etc/assistente/kernel-cmdline.txt \
    etc/systemd/system/assistente-llama.service.d/20-cpu.conf \
    etc/systemd/system/assistente.service \
    etc/systemd/system/assistente-llama.service \
    etc/systemd/system/assistente-hostkeys.service \
    etc/systemd/system/ssh.service.d/10-assistente.conf \
    etc/ssh/sshd_config.d/10-assistente.conf \
    etc/ssh/sshd_config.d/20-assistente-keys.conf \
    etc/sudoers.d/assistente-gguf; do
    grep -q "squashfs-root/$arquivo$" <<<"$LISTA" \
        || falha "arquivo ausente no squashfs: /$arquivo"
done
log "squashfs contém o sistema, units e SSH"

# Perfil de CPU: garante que o build aplicou hardware.json e que o instalador
# vai encontrar a cmdline do kernel.
grep -q 'ASSISTENTE_LLAMA_CPUS' <<<"$(unsquashfs -cat "$SQ" etc/assistente/cpu.env)" \
    || falha "cpu.env sem ASSISTENTE_LLAMA_CPUS (perfil não aplicado)"
grep -q 'isolcpus=' <<<"$(unsquashfs -cat "$SQ" etc/assistente/kernel-cmdline.txt)" \
    || falha "kernel-cmdline.txt sem isolcpus"
log "perfil de CPU: $(unsquashfs -cat "$SQ" etc/assistente/cpu.env | sed -n 's/^export ASSISTENTE_CPU_PERFIL=//p')"

FSTAB="$(unsquashfs -cat "$SQ" etc/fstab)"
grep -q 'PARTLABEL=boot' <<<"$FSTAB" || falha "fstab sem PARTLABEL=boot"
grep -q 'PARTLABEL=models' <<<"$FSTAB" || falha "fstab sem PARTLABEL=models"
grep -q 'PARTLABEL=memoria' <<<"$FSTAB" || falha "fstab sem PARTLABEL=memoria"
log "fstab PARTLABEL OK"

# O `exit` do awk fecha o pipe e o unsquashfs leva SIGPIPE; com pipefail isso
# derrubava a validação com 141. O listing vai para uma variável primeiro.
LISTA_LONGA="$(unsquashfs -ll "$SQ")"
PERM_SUDO="$(awk '
    $NF ~ /\/etc\/sudoers.d\/assistente-gguf$/ {print $1; exit}
' <<<"$LISTA_LONGA")"
[[ "$PERM_SUDO" == "-r--r-----" ]] || falha "modo do sudoers inválido: $PERM_SUDO"
log "sudoers 0440 OK"

TAM_MACHINE="$(unsquashfs -cat "$SQ" etc/machine-id | wc -c | tr -d ' \n')"
[[ "$TAM_MACHINE" -eq 0 ]] || falha "machine-id deveria estar vazio (root imutável)"
log "machine-id vazio OK"

# Dados persistentes nunca podem entrar na imagem.
if grep -Eq '^squashfs-root/(memoria|models)/.' <<<"$LISTA"; then
    falha "a imagem contém dados em /memoria ou /models"
fi
log "/memoria e /models vazios OK"

if [[ $EXIGIR_EFI -eq 1 && $EXIGIR_BIOS -eq 1 ]]; then
    log "boot UEFI + BIOS OK"
fi
log "VALIDAÇÃO CONCLUÍDA COM SUCESSO"
