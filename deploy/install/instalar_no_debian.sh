#!/usr/bin/env bash
# =============================================================================
# instalar_no_debian.sh - instala o Assistente de Casa em um Debian 12 já
# instalado (root ext4 normal). É o caminho mais rápido para pôr o sistema em
# uma máquina real sem trocar o particionamento.
#
# O que ele faz:
#   - instala pacotes mínimos (python3, ALSA, SSH, rsync)
#   - cria o usuário de serviço `assistente` (sem shell, no grupo audio)
#   - copia o repositório para /opt/assistente
#   - instala units systemd, sshd, asound e sysctl
#   - configura /models e /memoria (opcionalmente formatando discos dedicados)
#   - inicializa o SQLite e as chaves SSH persistentes
#   - adiciona os parâmetros de kernel ao GRUB (isolamento de CPU)
#
# Uso (como root):
#   sudo ./instalar_no_debian.sh
#   sudo ./instalar_no_debian.sh --memoria-dev /dev/nvme0n1p1 \
#        --modelos-dev /dev/sda4 --ssh-key-arquivo /root/id_ed25519.pub
#   sudo ./instalar_no_debian.sh --perfil-cpu desktop-8c   # outra CPU
#   ./instalar_no_debian.sh --dry-run
#
# Sem --memoria-dev/--modelos-dev, ele usa /memoria e /models já montados ou
# simplesmente cria os diretórios (modo de teste). NUNCA formata um disco sem
# que você passe o dispositivo explicitamente.
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DESTINO="/opt/assistente"
USUARIO="assistente"
MEMORIA="/memoria"
MODELOS="/models"

MEMORIA_DEV=""
MODELOS_DEV=""
CHAVE_ARQ=""
CHAVE_TEXTO="${ASSISTENTE_SSH_KEY:-}"
CHAVE_PADRAO="${ASSISTENTE_SSH_KEY_FILE:-$REPO/deploy/install/chave.pub}"
DRY=0
SEM_APT=0
FAZER_GRUB=1
ISOLAR=1
PERFIL_CPU="${ASSISTENTE_CPU_PERFIL:-}"

log(){ printf '[instalar %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
aviso(){ printf '[instalar %s] AVISO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; }
morrer(){ printf '[instalar %s] ERRO: %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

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
        --memoria-dev) MEMORIA_DEV="$2"; shift 2 ;;
        --modelos-dev) MODELOS_DEV="$2"; shift 2 ;;
        --ssh-key-arquivo) CHAVE_ARQ="$2"; shift 2 ;;
        --ssh-key) CHAVE_TEXTO="$2"; shift 2 ;;
        --sem-apt) SEM_APT=1; shift ;;
        --sem-grub) FAZER_GRUB=0; shift ;;
        --sem-isolamento) ISOLAR=0; shift ;;
        --perfil-cpu) PERFIL_CPU="$2"; shift 2 ;;
        --dry-run) DRY=1; shift ;;
        -h|--help) uso; exit 0 ;;
        *) morrer "argumento desconhecido: $1 (use --help)" ;;
    esac
done

rodar() {
    if [[ $DRY -eq 1 ]]; then
        printf '  +'; printf ' %q' "$@"; echo
    else
        "$@"
    fi
}

[[ $DRY -eq 1 || $EUID -eq 0 ]] || morrer "rode como root (ou use --dry-run)"
[[ -f /etc/debian_version ]] || morrer "isto espera Debian/Ubuntu (/etc/debian_version ausente)"
[[ -d "$REPO/orchestrator" ]] || morrer "repositório inválido: $REPO"

if [[ -n "$PERFIL_CPU" ]]; then
    python3 "$REPO/scripts/perfil_cpu.py" mostrar --perfil "$PERFIL_CPU" \
        --config "$REPO/config/hardware.json" >/dev/null \
        || morrer "perfil de CPU inválido: $PERFIL_CPU (veja: scripts/perfil_cpu.py listar)"
    export ASSISTENTE_CPU_PERFIL="$PERFIL_CPU"
fi

if [[ -z "$CHAVE_ARQ" && -z "$CHAVE_TEXTO" && -r "$CHAVE_PADRAO" ]]; then
    CHAVE_ARQ="$CHAVE_PADRAO"
fi
if [[ -n "$CHAVE_ARQ" ]]; then
    [[ -r "$CHAVE_ARQ" ]] || morrer "chave pública ilegível: $CHAVE_ARQ"
    validar_chave "$CHAVE_ARQ" || morrer "chave SSH inválida em $CHAVE_ARQ"
fi
if [[ -z "$CHAVE_ARQ" && -z "$CHAVE_TEXTO" && $DRY -eq 0 && -t 0 ]]; then
    read -r -p "Cole a chave pública SSH (obrigatória): " CHAVE_TEXTO
fi
if [[ -z "$CHAVE_ARQ" && -z "$CHAVE_TEXTO" && $DRY -eq 0 ]]; then
    morrer "SSH é obrigatório: use --ssh-key-arquivo, --ssh-key ou ASSISTENTE_SSH_KEY"
fi

PACOTES=(python3 alsa-utils curl ca-certificates openssh-server util-linux rsync squashfs-tools)
faltantes=()
for pacote in "${PACOTES[@]}"; do
    if ! dpkg -s "$pacote" >/dev/null 2>&1; then
        faltantes+=("$pacote")
    fi
done
if (( ${#faltantes[@]} > 0 )); then
    if [[ $SEM_APT -eq 1 ]]; then
        morrer "pacotes ausentes (${faltantes[*]}); remova --sem-apt"
    fi
    printf '[instalar] instalando:'
    printf ' %s' "${faltantes[@]}"
    printf '\n'
    rodar apt-get update
    rodar env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${faltantes[@]}"
fi

# -- usuário ------------------------------------------------------------------
if ! id "$USUARIO" >/dev/null 2>&1; then
    log "criando usuário $USUARIO"
    rodar useradd -r -m -d "/home/$USUARIO" -s /bin/bash -G audio "$USUARIO"
elif ! id -nG "$USUARIO" | tr ' ' '\n' | grep -qx audio; then
    log "adicionando $USUARIO ao grupo audio"
    rodar usermod -aG audio "$USUARIO"
fi
# Garante shell para manutenção via SSH (somente chave) mesmo se o usuário já
# existia com nologin de uma instalação anterior.
rodar usermod -s /bin/bash "$USUARIO"

# -- código -------------------------------------------------------------------
log "copiando código para $DESTINO"
rodar install -d -m 0755 "$DESTINO"
for item in orchestrator scripts db config docs terminals deploy; do
    [[ -d "$REPO/$item" ]] || continue
    rodar rsync -a --delete \
        --exclude '__pycache__' --exclude '*.pyc' \
        "$REPO/$item" "$DESTINO/"
done
for item in AGENTS.md README.md; do
    if [[ -f "$REPO/$item" ]]; then
        rodar install -m 0644 "$REPO/$item" "$DESTINO/"
    fi
done
rodar chmod 0755 "$DESTINO/scripts/"*.sh "$DESTINO/scripts/"*.py
rodar chmod -R a+rX "$DESTINO"

# -- units e /etc -------------------------------------------------------------
log "instalando units systemd e arquivos de /etc"
for unit in "$REPO"/deploy/systemd/*.service; do
    [[ -e "$unit" ]] || continue
    rodar install -m 0644 "$unit" /etc/systemd/system/
done

if [[ ! -e /etc/asound.conf ]]; then
    rodar install -m 0644 "$REPO/deploy/etc/asound.conf" /etc/asound.conf
else
    aviso "/etc/asound.conf já existe; preservado (ajuste o card manualmente)"
fi
if [[ $DRY -eq 0 && -z "$CHAVE_ARQ" && -z "$CHAVE_TEXTO" && -t 0 ]]; then
    read -r -p "Nenhuma chave SSH informada: o acesso SSH ficará BLOQUEADO após o boot. Continuar? [s/N] " resposta
    [[ "$resposta" =~ ^[sS]$ ]] || morrer "abortado; rode com --ssh-key-arquivo e tente de novo"
fi
if [[ -r /etc/ssh/sshd_config ]] && ! grep -q 'sshd_config.d' /etc/ssh/sshd_config; then
    aviso "/etc/ssh/sshd_config não inclui sshd_config.d; os drop-ins serão ignorados"
fi
rodar install -d -m 0755 /etc/ssh/sshd_config.d
rodar install -m 0644 "$REPO/deploy/etc/ssh/sshd_config.d/10-assistente.conf" /etc/ssh/sshd_config.d/
rodar install -m 0644 "$REPO/deploy/etc/ssh/sshd_config.d/20-assistente-keys.conf" /etc/ssh/sshd_config.d/
rodar install -d -m 0755 /etc/sysctl.d
rodar install -m 0644 "$REPO/deploy/etc/sysctl.d/99-assistente.conf" /etc/sysctl.d/
rodar install -d -m 0750 /etc/sudoers.d
rodar install -m 0440 "$REPO/deploy/etc/sudoers.d/assistente-gguf" /etc/sudoers.d/assistente-gguf
if [[ $DRY -eq 0 ]] && command -v visudo >/dev/null 2>&1; then
    visudo -cf /etc/sudoers.d/assistente-gguf >/dev/null || aviso "regra sudoers inválida"
fi

if [[ $DRY -eq 0 ]]; then
    # NÃO recarrega o ssh: o drop-in 10-assistente.conf limita o acesso a
    # `assistente` e derrubaria a sessão atual. A validação real é feita
    # depois que a chave de host existe (mais abaixo).
    aviso "política SSH será aplicada no próximo restart do ssh; teste 'ssh assistente@...' antes de reiniciar"
    sysctl -q -p /etc/sysctl.d/99-assistente.conf || aviso "falha ao aplicar sysctl"
fi

# -- /memoria e /models -------------------------------------------------------
BLOCO_FSTAB=""
preparar_ponto() {
    local dev="$1" mnt="$2" rotulo="$3" opcoes="$4"
    local tipo_fs
    if [[ -n "$dev" ]]; then
        [[ -b "$dev" ]] || morrer "$dev não é dispositivo de bloco"
        tipo_fs="$(blkid -p -s TYPE -o value "$dev" 2>/dev/null || true)"
        if [[ -n "$tipo_fs" ]]; then
            aviso "$dev já tem $tipo_fs; NÃO será formatado"
        else
            log "formatando $dev como ext4 ($rotulo)"
            rodar mkfs.ext4 -q -F -L "$rotulo" "$dev"
        fi
        rodar install -d -m 0755 "$mnt"
        if ! mountpoint -q "$mnt"; then
            rodar mount "$dev" "$mnt"
        fi
        if [[ $DRY -eq 1 ]]; then
            BLOCO_FSTAB+="UUID=<novo> $mnt ext4 $opcoes 0 2"$'\n'
            return 0
        fi
        local uuid
        uuid="$(blkid -s UUID -o value "$dev" 2>/dev/null || true)"
        [[ -n "$uuid" ]] || morrer "sem UUID para $dev"
        BLOCO_FSTAB+="UUID=$uuid $mnt ext4 $opcoes 0 2"$'\n'
    elif mountpoint -q "$mnt"; then
        log "$mnt já é ponto de montagem"
    else
        aviso "$mnt não é ponto de montagem; os dados ficarão no root (não sobrevivem a reinstalação)"
        rodar install -d -m 0755 "$mnt"
    fi
}

log "preparando armazenamento"
preparar_ponto "$MEMORIA_DEV" "$MEMORIA" memoria "rw,noatime,nodiratime,nosuid,nodev,noexec"
preparar_ponto "$MODELOS_DEV" "$MODELOS" models "rw,noatime,nosuid,nodev"

if [[ -n "$BLOCO_FSTAB" ]]; then
    if [[ $DRY -eq 1 ]]; then
        printf '  + bloco em /etc/fstab:\n%s\n' "$BLOCO_FSTAB"
    else
        cp -a /etc/fstab "/etc/fstab.bak.$(date +%Y%m%d-%H%M%S)"
        python3 - "$BLOCO_FSTAB" <<'PY'
import re
import sys
from pathlib import Path

bloco = sys.argv[1].strip()
caminho = Path("/etc/fstab")
texto = caminho.read_text(encoding="utf-8")
texto = re.sub(
    r"\n?# >>> assistente\n.*?# <<< assistente\n?",
    "\n",
    texto,
    flags=re.S,
)
texto = texto.rstrip() + "\n\n# >>> assistente\n" + bloco + "\n# <<< assistente\n"
caminho.write_text(texto, encoding="utf-8")
print("fstab atualizado")
PY
    fi
fi

# -- inicialização ------------------------------------------------------------
log "inicializando configuração e SQLite"
rodar install -d -m 0755 "$MEMORIA" "$MODELOS"
rodar "$DESTINO/scripts/init_cpu_and_mounts.sh"

if [[ $DRY -eq 0 ]]; then
    "$DESTINO/scripts/ensure_ssh_hostkeys.sh" || aviso "chaves SSH: falha (veja /memoria/etc/ssh)"
fi

CHAVES="$MEMORIA/etc/ssh/authorized_keys/$USUARIO"
if [[ -n "$CHAVE_ARQ" ]]; then
    [[ -r "$CHAVE_ARQ" ]] || morrer "chave ilegível: $CHAVE_ARQ"
    rodar install -d -m 0755 "$(dirname "$CHAVES")"
    if [[ $DRY -eq 1 ]]; then
        echo "  + cat $CHAVE_ARQ >> $CHAVES"
    else
        cat "$CHAVE_ARQ" >> "$CHAVES"
    fi
elif [[ -n "$CHAVE_TEXTO" ]]; then
    rodar install -d -m 0755 "$(dirname "$CHAVES")"
    if [[ $DRY -eq 1 ]]; then
        echo "  + echo '<chave>' >> $CHAVES"
    else
        printf '%s\n' "$CHAVE_TEXTO" >> "$CHAVES"
    fi
fi
if [[ $DRY -eq 0 ]]; then
    if [[ ! -s "$CHAVES" ]]; then
        morrer "SSH é obrigatório, mas nenhuma chave ficou instalada em $CHAVES"
    fi
    sort -u -o "$CHAVES" "$CHAVES"
    validar_chave "$CHAVES" || morrer "a chave instalada não é uma chave pública válida"
    chmod 0644 "$CHAVES"
    chown root:root "$CHAVES" 2>/dev/null || true
    log "chave SSH instalada em $CHAVES"
fi

# Validação do sshd só depois que a host key existe em /memoria.
if [[ $DRY -eq 0 ]] && command -v sshd >/dev/null 2>&1; then
    if sshd -t 2>/tmp/sshd-t.err; then
        log "sshd -t OK; reinicie e teste ssh assistente@..."
    else
        aviso "sshd -t falhou: $(tr '\n' ' ' </tmp/sshd-t.err | cut -c1-200)"
    fi
fi

# -- GRUB ---------------------------------------------------------------------
PARAMS=""
if [[ $ISOLAR -eq 1 ]]; then
    # Perfil de config/hardware.json (mesmo resolvedor usado no build imutável).
    if [[ -r "$REPO/scripts/perfil_cpu.py" ]]; then
        args_perfil=()
        [[ -n "$PERFIL_CPU" ]] && args_perfil+=(--perfil "$PERFIL_CPU")
        PARAMS="$(python3 "$REPO/scripts/perfil_cpu.py" cmdline \
            --config "$REPO/config/hardware.json" "${args_perfil[@]}" \
            2>/dev/null || true)"
    fi
    [[ -n "$PARAMS" ]] || \
        PARAMS="isolcpus=0-10 nohz_full=0-10 rcu_nocbs=0-10 transparent_hugepage=madvise nowatchdog"
else
    PARAMS="transparent_hugepage=madvise nowatchdog"
fi
log "perfil de CPU: $PARAMS"

if [[ $FAZER_GRUB -eq 1 ]]; then
    if [[ -f /etc/default/grub ]]; then
        log "ajustando parâmetros de kernel em /etc/default/grub"
        if [[ $DRY -eq 1 ]]; then
            echo "  + adicionar a GRUB_CMDLINE_LINUX_DEFAULT: $PARAMS"
        else
            cp -a /etc/default/grub "/etc/default/grub.bak.$(date +%Y%m%d-%H%M%S)"
            python3 - "$PARAMS" <<'PY'
import re
import sys
from pathlib import Path

adicionar = sys.argv[1].split()
caminho = Path("/etc/default/grub")
texto = caminho.read_text(encoding="utf-8")
padrao = re.compile(r'^(GRUB_CMDLINE_LINUX_DEFAULT|GRUB_CMDLINE_LINUX)="([^"]*)"', re.M)


def completar(match):
    chave, valor = match.group(1), match.group(2)
    atuais = valor.split()
    novos = [p for p in adicionar if p not in atuais]
    if not novos:
        return match.group(0)
    return '%s="%s"' % (chave, " ".join(atuais + novos))


if "GRUB_CMDLINE_LINUX_DEFAULT" not in texto:
    texto += '\nGRUB_CMDLINE_LINUX_DEFAULT="%s"\n' % " ".join(adicionar)
else:
    texto = padrao.sub(completar, texto, count=1)
caminho.write_text(texto, encoding="utf-8")
print("grub atualizado")
PY
            if command -v update-grub >/dev/null 2>&1; then
                update-grub
            else
                aviso "update-grub ausente; regenere o grub manualmente"
            fi
        fi
    else
        aviso "/etc/default/grub ausente; ajuste o cmdline do boot manualmente"
    fi
fi

# -- serviços -----------------------------------------------------------------
log "habilitando serviços"
# cpu.env + CPUAffinity em /etc (root mutável: dá para aplicar direto).
if [[ -x "$REPO/scripts/aplicar_perfil_cpu.sh" ]]; then
    log "aplicando perfil de CPU em /etc/assistente"
    rodar "$REPO/scripts/aplicar_perfil_cpu.sh" --root / \
        --config "$REPO/config/hardware.json"
fi
rodar systemctl daemon-reload
for unit in assistente-init.service assistente-hostkeys.service \
            assistente-llama.service assistente.service; do
    rodar systemctl enable "$unit"
done
if systemctl list-unit-files ssh.service >/dev/null 2>&1; then
    rodar systemctl enable ssh.service
fi
rodar systemctl daemon-reload

cat <<EOF

=== Instalação concluída ===
Código:      $DESTINO
Memória:     $MEMORIA ($(findmnt -n -o SOURCE "$MEMORIA" 2>/dev/null || echo 'diretório local'))
Modelos:     $MODELOS
SSH:         chave em $CHAVES (usuário $USUARIO, somente chave, sem root)
Kernel:      parâmetros adicionados ao GRUB; REINICIE para isolar as CPUs

ATENÇÃO SSH: o drop-in 10-assistente.conf só permite o usuário assistente.
  Antes de reiniciar, teste em OUTRO terminal:
      ssh -i <sua-chave> assistente@<ip-da-maquina>
  Se não houver chave em $CHAVES, o SSH ficará inacessível após o boot;
  mantenha acesso pelo console físico.

Próximos passos:
  1. baixe um .gguf Q4_K_M 3B e rode:
       sudo $DESTINO/scripts/swap_gguf.sh /caminho/modelo.gguf
  2. instale Piper (fallback) em /opt/piper + /models/piper/*.onnx
  3. serviço Kokoro: veja deploy/systemd/assistente-tts.service.example
  4. teste:
       $DESTINO/scripts/check_audio.sh
       $DESTINO/scripts/healthcheck.sh
  5. reinicie e valide:
       systemctl status assistente-llama assistente
       journalctl -u assistente -n 100

Observação: sem --memoria-dev, /memoria é um diretório no root. Para o
sistema imutável com NVMe dedicado, use o instalador em pendrive
(deploy/install/criar_usb_instalador.sh).
EOF
