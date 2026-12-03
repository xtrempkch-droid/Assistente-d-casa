# Instalação em máquina real

Este guia cobre as duas formas de colocar o Assistente de Casa em um servidor
real (JGINYUE X99M-PLUS D3 + Xeon E5-2673 v3 + 16 GB DDR3):

| Rota | Resultado | Tempo | Quando usar |
|---|---|---|---|
| **A. Debian existente** | root ext4 comum, `/models` e `/memoria` separados (ou diretórios) | ~30 min | primeiro contato, bancada, validação de hardware |
| **B. Pendrive instalador** | root **SquashFS imutável**, `/boot`, `/models`, `/memoria` | ~1–2 h de build + 20 min | produção, sistema imutável como no AGENTS.md |

> Os scripts foram validados com `shellcheck`, `--dry-run` e testes unitários.
> A gravação real em disco **não** foi executada no ambiente de
> desenvolvimento (sem root/debootstrap). Teste primeiro em uma VM e só depois
> no hardware.

---

## 1. Preparação do hardware

### 1.1 Vídeo

A maioria das placas X99 não tem vídeo integrado (o Xeon E5 não tem iGPU).
Você precisa de uma **GPU simples** (ou uma placa com BMC/VGA, se houver) para:

- entrar no BIOS;
- instalar o sistema;
- ver o menu do GRUB.

Depois da instalação o sistema roda **headless** por SSH. Para diagnóstico sem
vídeo, o menu do instalador já inclui `console=ttyS0,115200n8`; se a placa
tiver porta serial, um cabo null-modem + `screen /dev/ttyUSB0 115200` resolve.

### 1.2 BIOS/UEFI

Configurações recomendadas:

| Opção | Valor | Motivo |
|---|---|---|
| Boot mode | UEFI (CSM desligado) | GRUB UEFI; o pendrive também tem BIOS como fallback |
| Secure Boot | **Desligado** | GRUB do projeto não é assinado |
| SATA mode | AHCI | NVMe/SATA sem RAID proprietário |
| Above 4G Decoding | Enabled | GPUs e BARs grandes |
| VT-d / IOMMU | Pode ficar ligado | não usamos passthrough; não atrapalha |
| C-states | Auto (ou C1/C1E) | `processor.max_cstate=1` é opcional para latência |
| XMP/DDR3 | 1866 MHz se os pentes suportarem | largura de banda do modelo em CPU |
| Ventoinhas | perfil silencioso/equilibrado | 8 threads contínuas no llama.cpp |

Memória: preencha os **4 slots** (quad-channel). Rode `memtest86+` por algumas
horas antes de confiar no servidor; DDR3 usada é a causa mais comum de
travamentos silenciosos.

### 1.3 Discos

- **SATA 250 GB**: sistema, `/boot`, `/models`.
- **NVMe**: `/memoria` (SQLite, áudios, logs, JSON).
- Se o NVMe não aparecer, confira o slot M.2 (alguns X99 compartilham lanes
  com PCIe) e o modo AHCI.

---

## 2. Rota A — instalar sobre um Debian 12 existente

### 2.1 Instalar o Debian

Baixe o **Debian 12 (bookworm) netinst** e instale:

- idioma/localidade: pt-BR (ou C.UTF-8);
- hostname: `assistente`;
- usuário comum: `charles` (ou o seu);
- **sem desktop**, com `SSH server` e `standard system utilities`;
- root em ext4 no SSD SATA (o instalador padrão já faz isso).

Depois do primeiro boot:

```bash
sudo apt update
sudo apt install -y git rsync
```

### 2.1.1 Firmware e microcódigo (opcional, recomendado)

Se a NIC for Realtek (comum nas X99), instale o firmware e o microcódigo Intel
(habilite `non-free-firmware` no apt):

```bash
sudo apt install firmware-realtek intel-microcode
```

Sem isso a rede pode não subir (NIC sem firmware) ou o CPU fica sem as
mitigações mais recentes.

### 2.2 Obter o repositório

```bash
git clone https://github.com/xtrempkch-droid/Assistente-d-casa.git
cd Assistente-d-casa
```

Se a máquina não tiver rede, copie a pasta por `scp`/pendrive.

### 2.3 Preparar o NVMe para `/memoria`

> **Isto apaga o disco.** Confira com `lsblk` que é o NVMe certo.

**Opção 1 (recomendada):** deixe o script formatar, montar e adicionar ao
`fstab`:

```bash
sudo ./deploy/install/instalar_no_debian.sh \
  --memoria-dev /dev/nvme0n1 \
  --ssh-key-arquivo /root/id_ed25519.pub
```

**Opção 2:** você mesmo prepara e o script só usa o que já está montado:

```bash
sudo mkfs.ext4 -L memoria /dev/nvme0n1
sudo mkdir -p /memoria
sudo mount /dev/nvme0n1 /memoria
UUID=$(sudo blkid -s UUID -o value /dev/nvme0n1)
echo "UUID=$UUID /memoria ext4 rw,noatime,nodiratime,nosuid,nodev,noexec 0 2" \
  | sudo tee -a /etc/fstab
sudo ./deploy/install/instalar_no_debian.sh
```

Em ambos os casos, **não** rode `mkfs` duas vezes.

### 2.4 `/models` no SATA

Na Rota A o Debian ocupa o disco inteiro. Duas saídas:

1. **Teste rápido:** deixe `/models` como diretório no root (o script avisa).
   Funciona, mas o modelo não fica em partição separada.
2. **Layout definitivo:** reduza o root e crie uma partição `models` no espaço
   livre. Use `gparted` (mais seguro) ou:

```bash
sudo parted /dev/sda print free      # veja o espaço livre
sudo parted /dev/sda mkpart models ext4 <inicio> 100%
sudo mkfs.ext4 -L models /dev/sda4
sudo ./deploy/install/instalar_no_debian.sh --modelos-dev /dev/sda4 \
  --memoria-dev /dev/nvme0n1 --ssh-key-arquivo /root/id_ed25519.pub
```

Substitua `<inicio>` pelo valor mostrado (ex.: `120GB`). **Nunca** altere a
partição raiz em uso.

### 2.5 O que o script faz

- instala `python3`, `alsa-utils`, `curl`, `openssh-server`, `rsync`;
- cria o usuário `assistente` (sem shell, no grupo `audio`);
- copia o código para `/opt/assistente`;
- instala units systemd, `asound.conf`, drop-ins do sshd e sysctl;
- formata/monta `/memoria` e `/models` se você passar os dispositivos;
- roda `init_cpu_and_mounts.sh` (configs + SQLite WAL/FTS5);
- gera chaves SSH em `/memoria/etc/ssh` e instala sua chave pública;
- adiciona `isolcpus=0-10 nohz_full=0-10 rcu_nocbs=0-10` ao GRUB;
- habilita `assistente-init`, `assistente-hostkeys`, `assistente-llama` e
  `assistente`.

### 2.6 SSH: teste antes de reiniciar

O drop-in `10-assistente.conf` permite **somente** o usuário `assistente`, e o
script **não** recarrega o ssh (para não derrubar sua sessão atual). O script
**aborta** se nenhuma chave pública for informada: não existe instalação sem
SSH. Antes de reiniciar, abra outro terminal e teste:

```bash
ssh -i ~/.ssh/id_ed25519 assistente@<ip-da-maquina>
```

O usuário `assistente` tem shell (`/bin/bash`) justamente para manutenção, mas
não tem sudo amplo: apenas `swap_gguf.sh` (ver `deploy/etc/ssh/...`).
Se você não instalou uma chave, o SSH ficará inacessível após o boot; mantenha
o console físico.

### 2.7 Reiniciar e validar

```bash
sudo reboot
```

Depois:

```bash
cat /proc/cmdline | tr ' ' '\n' | grep -E 'isolcpus|nohz_full|rcu_nocbs'
cat /sys/devices/system/cpu/isolated          # 0-10
findmnt /memoria /models
systemctl status assistente-init assistente-hostkeys assistente --no-pager
ss -lntp | grep 8787
```

---

## 3. Rota B — pendrive instalador (sistema imutável)

### 3.0 Imagem pronta pelo GitHub Actions (recomendado)

O repositório traz o workflow [`.github/workflows/instalador.yml`](../.github/workflows/instalador.yml),
que constrói, valida e publica a imagem do pendrive. Não é preciso debootstrap
nem root na sua máquina; tudo roda no runner do GitHub.

**Pré-requisito obrigatório (SSH):** cadastre sua chave **pública** como
variável do repositório:

1. GitHub → `Settings` → `Secrets and variables` → `Actions` → aba
   **Variables** → `New repository variable`;
2. nome `SSH_PUBLIC_KEY`, valor com o conteúdo de `~/.ssh/id_ed25519.pub`
   (uma chave por linha; **nunca** cole a chave privada).

Sem essa variável (ou sem o input `ssh_public_key`), o workflow **falha de
propósito**. O SSH é obrigatório e a chave é embutida no instalador.

**Rodar o build:**

1. GitHub → aba **Actions** → workflow **Instalador USB** → `Run workflow`;
2. opções:
   - `tamanho`: `6G` (padrão) ou maior se quiser margem em `/models`;
   - `suite`: `bookworm`;
   - `perfil_cpu`: opcional (`xeon-e5-2673v3`, `epyc-16c`, `desktop-8c`,
     `auto:N`...). Vazio usa o `perfil_ativo` de `config/hardware.json`.
     **Não use `auto` no CI:** ele leria os núcleos do runner (2 físicos).
     Use `auto:12` para o Xeon E5-2673 v3;
   - `ssh_public_key`: opcional, sobrescreve a variável;
   - `publicar_release` + `tag`: opcional, publica na Release.
3. Aguarde ~15–25 min. O workflow:
   - gera `build/rootfs` + `assistente-root.squashfs`;
   - monta o Debian live, embute o instalador e a chave;
   - instala GRUB UEFI (removível) + BIOS;
   - valida GPT, FAT32, ext4, GRUB, chave, SquashFS, units, fstab e sudoers;
   - testa o cálculo de particionamento em um disco em branco (dry-run);
   - comprime com zstd, fatia acima de 1,5 GiB e gera
     `SHA256SUMS`/`METADADOS.txt`.

**Baixar e gravar:**

O artifact/release traz `juntar_imagem.sh`, `SHA256SUMS` e `METADADOS.txt`.
O script junta as partes (quando existirem), confere os hashes e descomprime:

```bash
# artifact "assistente-instalador" (retenção de 14 dias)
unzip assistente-instalador.zip
chmod +x juntar_imagem.sh
./juntar_imagem.sh                 # valida e gera assistente-instalador.img

lsblk -o NAME,SIZE,MODEL,TRAN
sudo dd if=assistente-instalador.img of=/dev/sdX bs=8M status=progress conv=fsync
sync
```

Equivalente manual (sem o script):

```bash
cat assistente-instalador.img.zst.parte-* > assistente-instalador.img.zst   # se houver partes
sha256sum -c SHA256SUMS
zstd -d assistente-instalador.img.zst -o assistente-instalador.img
```

Em tags `v*` (ex.: `git tag v1.0.0 && git push origin v1.0.0`) a imagem também
vai para a Release, com checksums e metadados.

### Limites do GitHub

| Limite | Valor | Como o projeto lida |
|---|---|---|
| **Asset de Release** | **2 GiB por arquivo** | acima de 1,5 GiB a imagem é fatiada em `.parte-00`, `.parte-01`...; `juntar_imagem.sh` remonta |
| Assets por Release | 1000 | 6 GiB fatiados = ~5 partes |
| Arquivo no Git | aviso > 50 MiB, **bloqueio > 100 MiB** | a imagem nunca é commitada (`build/out/` e `/.ci/` no `.gitignore`) |
| Artifact do Actions | retenção 14 dias | conta no armazenamento do plano em repo **privado**; repo público é grátis |
| Disco do runner | ~14 GB livres após limpeza | `--tamanho` acima de `10G` pode falhar; o script aborta se faltar espaço |
| Tempo de job | `timeout-minutes: 90` | build típico: 15–25 min |

Três pontos que costumam confundir:

1. **`--tamanho` não é o tamanho do download.** A imagem é *esparsa*: 6 GiB com
   ~1 GB de conteúdo real comprime para poucas centenas de MB, porque os zeros
   viram nada no zstd. Medido aqui: 6 GiB com 40 MB de dados → **42 MB** de
   `.img.zst`. O que pesa é o conteúdo do live + SquashFS, não o tamanho
   declarado.
2. **Artifact não tem o limite de 2 GiB do Release**, mas baixar 6 GiB pelo
   navegador é sofrível. Por isso o artifact usa o mesmo pacote do Release.
3. **Repo privado consome cota.** O plano Free dá 500 MB de armazenamento de
   Actions; um artifact de 600 MB estoura. Se o repositório for privado e você
   não precisa reter a imagem, baixe e apague o artifact (ou reduza a
   `retention-days`). Em repositório público, Actions e artifacts são grátis.

> A imagem **não** contém o LLM. Depois de instalar, entre por SSH e rode
> `sudo /opt/assistente/scripts/swap_gguf.sh /memoria/tmp/modelo.gguf`
> (ver §4.1 e [TROCA_GGUF.md](./TROCA_GGUF.md)).

> **Hardware diferente?** Preencha `perfil_cpu` (ou edite
> `config/hardware.json`): o workflow grava `isolcpus`, `taskset`,
> `CPUAffinity` e `--threads` para a CPU escolhida. Ver
> [HARDWARE.md](./HARDWARE.md).

**O que o workflow garante sobre o SSH:**

- a chave pública vai para `/opt/instalador/chave.pub` na mídia;
- o instalador aborta se não houver chave (não existe instalação sem SSH);
- a chave é gravada em `/memoria/etc/ssh/authorized_keys/assistente`;
- host keys são geradas em `/memoria/etc/ssh` (root imutável);
- `ssh.service` tem drop-in `Requires=assistente-hostkeys.service`;
- `PasswordAuthentication no`, `PermitRootLogin no`, `AllowUsers assistente`;
- sudo libera **somente** `swap_gguf.sh`.

Se você precisa de mais de uma chave, separe por linha; o instalador remove
duplicatas e valida o formato.

### 3.1 Máquina de build (alternativa local)

Use um Debian/Ubuntu (pode ser uma VM) com espaço em disco e rede:

```bash
sudo apt update
sudo apt install -y debootstrap squashfs-tools gdisk parted dosfstools \
  e2fsprogs grub-pc-bin grub-efi-amd64-bin rsync util-linux

git clone https://github.com/xtrempkch-droid/Assistente-d-casa.git
cd Assistente-d-casa
```

> O `preparar_rootfs.sh` usa `main,contrib,non-free-firmware` para incluir
> `firmware-realtek` e `intel-microcode`. Se o seu espelho não tiver
> `non-free-firmware`, rode
> `ASSISTENTE_COMPONENTES=main sudo -E ./deploy/install/preparar_rootfs.sh` e
> remova esses pacotes da lista `PACOTES` do script (a NIC pode não subir).

### 3.2 Gerar o rootfs e o SquashFS

```bash
# 1) baixa e monta um Debian mínimo em build/rootfs (~150 MB de download)
sudo ./deploy/install/preparar_rootfs.sh

# 2) compõe overlay + código e gera o SquashFS com fstab PARTLABEL
sudo ./build/build_squashfs.sh --fstab=partlabel
```

Saída: `build/out/assistente-root.squashfs`.

### 3.3 Gerar a imagem do pendrive

```bash
sudo ./deploy/install/criar_usb_instalador.sh --tamanho 6G
```

Saída: `build/out/assistente-instalador.img` (esparsa; o `dd` grava só o
necessário) e o SHA-256 impresso no final.

> É uma imagem **raw** (`.img`), não uma ISO. É o formato correto para `dd` em
> pendrive e para anexar como disco em uma VM. Ventoy e ferramentas que
> esperam ISO podem não bootar este layout; use `dd` (ou Rufus em modo DD).

A imagem contém:

```
p1  bios_grub   1 MiB
p2  ESP       512 MiB  (FAT32, GRUB UEFI removível)
p3  live      resto    (ext4, Debian mínimo + instalador + squashfs)
```

### 3.4 Gravar no pendrive

> **Isto apaga o pendrive inteiro.** Identifique-o com `lsblk`; um HD/SSD
> externo conectado também aparece.

```bash
lsblk -o NAME,SIZE,MODEL,TRAN
sudo dd if=build/out/assistente-instalador.img of=/dev/sdX \
     bs=8M status=progress conv=fsync
sync
```

`/dev/sdX` é o **pendrive**, não uma partição (`/dev/sdX1`).

### 3.5 Instalar no servidor

1. Conecte o pendrive e dê boot por ele (F12/F11/F8 no POST).
2. O instalador abre automaticamente no `tty1` (root autologin).
3. Confira os discos com `lsblk` e informe:
   - disco SATA interno (ex.: `/dev/sda`);
   - disco NVMe para `/memoria` (ex.: `/dev/nvme0n1`) ou `0` para criar
     `/memoria` no próprio SATA (32 GiB; menos ideal).
4. Digite o caminho do disco para confirmar a destruição.
5. Cole a chave pública SSH (ou deixe vazio e instale depois).
   **Sem chave, o SSH não terá acesso**; o instalador avisa.
6. Aguarde: partições, `dd` do squashfs, GRUB, chaves.

O instalador cria:

| Partição | Tamanho | Conteúdo |
|---|---|---|
| p1 | 1 MiB | bios_grub (GRUB BIOS) |
| p2 | 512 MiB | ESP FAT32 (`/EFI/BOOT/BOOTX64.EFI`) |
| p3 | 1 GiB | `/boot` ext4 (kernel + initramfs copiados do squashfs) |
| p4 | squashfs + 20% | raiz **SquashFS** somente leitura |
| p5 | resto | `/models` ext4 |
| NVMe p1 | disco inteiro | `/memoria` ext4 |

O `fstab` embutido usa `PARTLABEL=boot/models/memoria`; o `grub.cfg` usa o
**PARTUUID** da partição raiz (SquashFS não tem UUID de filesystem). Isso
permite regravar a raiz sem perder `/memoria` e sem alterar o `grub.cfg`.

### 3.6 Primeiro boot

1. Remova o pendrive e ajuste a ordem de boot.
2. No GRUB, escolha **“Assistente de Casa (imutável)”**.
3. Se a tela ficar preta (GPU/console), escolha o entry de diagnóstico ou use
   SSH/serial.
4. Entre por SSH (somente chave; o usuário `assistente` tem shell e sudo
   restrito ao `swap_gguf.sh`):

```bash
ssh -i ~/.ssh/id_ed25519 assistente@casa.local
```

5. Valide:

```bash
cat /proc/cmdline | tr ' ' '\n' | grep isolcpus
findmnt / /boot /models /memoria
curl -s http://127.0.0.1:8787/v1/health
```

### 3.7 O que é imutável (e o que não é)

- `/` é SquashFS: **não dá para `apt install`** no sistema instalado. Atualize
  o código gerando uma nova imagem e regravando a partição p4 (ver §6).
- `/var` é tmpfs; o journald é volátil (`journalctl -b`). Os logs da aplicação
  ficam em `/memoria/log/assistente.log`.
- Chaves SSH e `authorized_keys` ficam em `/memoria/etc/ssh`; sobrevivem a uma
  reinstalação da raiz se o NVMe for preservado.
- `/models` e `/memoria` são rw e persistem.
- O hostname é fixo na imagem (`assistente`). Para mudar, edite
  `preparar_rootfs.sh` e reconstrua.
- A rede usa `systemd-networkd` com DHCP em `en*`/`eth*`; o DNS é estático em
  `/etc/resolv.conf` (`1.1.1.1`, `8.8.8.8`). Para DNS interno, edite
  `preparar_rootfs.sh` e reconstrua a imagem.

---

## 4. Pós-instalação (as duas rotas)

### 4.1 Modelo `.gguf`

Baixe um 3B Q4_K_M (Llama-3.2-3B-Instruct ou Qwen2.5-3B-Instruct) na sua
estação e copie:

```bash
scp modelo-q4_k_m.gguf assistente@192.168.0.50:/memoria/tmp/
ssh assistente@casa.local
sudo /opt/assistente/scripts/swap_gguf.sh /memoria/tmp/modelo-q4_k_m.gguf
sudo /opt/assistente/scripts/swap_gguf.sh --status
```

O `llama-server` precisa estar em `/models/llama-server` (`chmod 0755`). Use
um release oficial do llama.cpp compilado para x86_64 (AVX2) ou compile na
própria máquina.

> Trocar o `.gguf` é a única manutenção rotineira; veja
> [TROCA_GGUF.md](./TROCA_GGUF.md).

### 4.2 Piper (fallback de voz)

```bash
sudo mkdir -p /opt/piper /models/piper
# copie o binário piper para /opt/piper/piper (chmod 0755)
# copie pt_BR-faber-medium.onnx e .onnx.json para /models/piper/
```

O `config.json` já aponta para esses caminhos. Teste:

```bash
python3 /opt/assistente/orchestrator/run.py say --config /memoria/config/config.json \
  "Teste de voz com Piper."
```

### 4.3 Kokoro-82M

O Kokoro precisa de um serviço HTTP ONNX persistente (o orquestrador é
stdlib e não carrega ONNX). Use o modelo de unit:

```bash
sudo cp /opt/assistente/deploy/systemd/assistente-tts.service.example \
        /etc/systemd/system/assistente-tts.service
sudo systemctl daemon-reload
sudo systemctl enable --now assistente-tts.service
```

Ajuste `ExecStart` para o servidor que você instalou em `/opt/kokoro`. Se não
usar Kokoro, mude em `/memoria/config/config.json`:

```json
"tts": { "motor_primario": "piper", "fallback": "piper" }
```

### 4.4 Busca web

O padrão usa SearXNG em `http://127.0.0.1:8888`. Se não tiver, troque para
DuckDuckGo HTML:

```json
"busca_web": { "provedor": "duckduckgo", "searxng_url": "" }
```

### 4.5 Testes finais

```bash
sudo /opt/assistente/scripts/check_audio.sh
/opt/assistente/scripts/healthcheck.sh
/opt/assistente/scripts/bench.sh --audio none "Oi"
/opt/assistente/scripts/bench.sh --audio network "Qual é a capital da França?"
```

Metas de bancada: “Oi” sem LLM < 50 ms; primeira frase do LLM 0,6–1,5 s para
perguntas curtas; áudio de rede com URL válida.

---

## 5. Checklist de aceitação

```bash
# CPU
cat /sys/devices/system/cpu/isolated            # 0-10
pgrep -af llama-server                          # taskset 0-7
pgrep -af 'assistente.main serve'               # taskset 11
taskset -pc "$(pgrep -f llama-server | head -1)"
taskset -pc "$(pgrep -f 'assistente.main serve' | head -1)"

# Discos
findmnt -no SOURCE,FSTYPE,OPTIONS / /boot /models /memoria
readlink -f /models/ativo.gguf

# Banco
sqlite3 /memoria/db/memoria.db 'PRAGMA journal_mode; SELECT count(*) FROM fatos;' 2>/dev/null || \
python3 - <<'PY'
import sqlite3
c = sqlite3.connect('/memoria/db/memoria.db')
print(c.execute('PRAGMA journal_mode').fetchone())
print(c.execute('SELECT count(*) FROM fatos').fetchone())
PY

# Rede
ss -lntp | grep -E '8080|8787|8010|8888'
# 8080/8010/8888 devem escutar em 127.0.0.1; 8787 pode ser 0.0.0.0 na LAN.

# Serviço
curl -s http://127.0.0.1:8787/v1/health
systemctl --no-pager status assistente-llama assistente
```

---

## 6. Manutenção

### 6.1 Trocar o `.gguf`

Ver [TROCA_GGUF.md](./TROCA_GGUF.md). Não exige reinstalação.

### 6.2 Atualizar o código no sistema imutável

Não há `apt upgrade` na raiz SquashFS. O ciclo é:

```bash
# na máquina de build
git pull
sudo ./deploy/install/preparar_rootfs.sh --forcar   # se o rootfs base mudou
sudo ./build/build_squashfs.sh --fstab=partlabel

# no servidor, com o pendrive de manutenção ou outro Linux:
sudo systemctl stop assistente assistente-llama
sudo dd if=assistente-root.squashfs of=/dev/sda4 bs=4M status=progress conv=fsync
sync
sudo reboot
```

O `PARTUUID` da partição p4 **não muda** ao regravar; o `grub.cfg` continua
válido. Preserve `/memoria` e `/models`. Se a mudança de esquema do banco for
incompatível, faça backup antes (`scripts/backup_memoria.sh`).

### 6.3 Backup

```bash
/opt/assistente/scripts/backup_memoria.sh /memoria/backup
```

Copia o SQLite com `Connection.backup` (consistente com WAL) e os JSONs.

---

## 7. Testar em VM antes do hardware

O instalador aceita qualquer disco de bloco; em VM os discos aparecem como
`/dev/vda`/`/dev/vdb`. Use 4 vCPUs e escolha o entry **“sem isolamento”** no
GRUB (o cmdline `isolcpus=0-10` não faz sentido em 4 CPUs).

```bash
qemu-img create -f qcow2 disco.qcow2 20G
qemu-img create -f qcow2 memoria.qcow2 8G

qemu-system-x86_64 -enable-kvm -m 8G -smp 4 \
  -drive file=disco.qcow2,if=virtio \
  -drive file=memoria.qcow2,if=virtio \
  -drive file=build/out/assistente-instalador.img,format=raw,if=virtio \
  -boot d
```

No instalador, escolha `/dev/vda` e `/dev/vdb`. Isso valida partições, GRUB,
squashfs, fstab PARTLABEL e o primeiro boot sem arriscar o servidor.

---

## 8. Problemas comuns

| Sintoma | Causa provável | Ação |
|---|---|---|
| Pendrive não boota | imagem gravada na partição, não no disco | `dd of=/dev/sdX`, não `sdX1` |
| GRUB “unknown filesystem” | kernel/initrd não copiados | boot pelo instalador e refaça; confira `/boot` |
| `unable to mount root fs` | initramfs sem módulo squashfs ou PARTUUID errado | refaça `preparar_rootfs.sh` (`squashfs` em `/etc/initramfs-tools/modules`); confira `root=PARTUUID=` |
| Tela preta após GRUB | GPU/KMS | use `nomodeset` (entry de diagnóstico) ou serial |
| `/memoria` não monta | PARTLABEL ausente/errado | `blkid`, `sgdisk -c 1:memoria`; veja `journalctl -b` |
| NIC não aparece | falta firmware (Realtek) | `ip link`; reconstrua com `firmware-realtek` (non-free-firmware) |
| SSH não sobe | host keys/authorized_keys ausentes | `journalctl -u assistente-hostkeys -u ssh`; veja `/memoria/etc/ssh` |
| `Read-only file system` | tentativa de escrever na raiz | use `/memoria`; para update, regrave a p4 |
| Kokoro inacessível | serviço ONNX não instalado | use Piper (`motor_primario=piper`) |
| Sem áudio local | placa/ALSA/usuário | `check_audio.sh`, `aplay -l`, grupo `audio` |
| Modelo OOM | contexto/modelo grande | reduza `llama.ctx`, use Q4_0, revise `--mlock` |
| `fila cheia` | muitos terminais | aumente `servidor.max_fila` com cautela |

Para qualquer falha de boot, o menu de diagnóstico com `loglevel=7` e o
`journalctl -b` (volátil) são o primeiro passo. O menu **“Recuperação (shell
root no console)”** abre um shell root via `init=/bin/bash` sem senha (acesso
físico já equivale a root). Se o SSH falhar, você também pode:

1. dar boot pelo pendrive instalador;
2. montar o NVMe: `mount /dev/nvme0n1p1 /mnt`;
3. adicionar sua chave em `/mnt/etc/ssh/authorized_keys/assistente`;
4. `umount /mnt` e reiniciar.

Para inspecionar a imagem sem bootar: `unsquashfs -l /caminho/assistente-root.squashfs`.
