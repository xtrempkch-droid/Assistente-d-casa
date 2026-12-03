# deploy/install - instalação em máquina real

Cinco scripts, em ordem de uso:

| Script | Onde roda | Para que serve |
|---|---|---|
| `preparar_rootfs.sh` | build (root) | debootstrap do Debian mínimo em `build/rootfs` |
| `criar_usb_instalador.sh` | build (root) | gera `build/out/assistente-instalador.img` |
| `instalar_no_debian.sh` | alvo (root) | instala sobre um Debian 12 já existente |
| `instalar_em_disco.sh` | pendrive live (root) | grava o sistema no disco interno |
| `validar_imagem.sh` | build/CI (root) | valida GPT, GRUB, SSH e SquashFS |
| `juntar_imagem.sh` | máquina do usuário | junta as partes do Release e valida os hashes |

O guia completo, com BIOS, particionamento, validação e troubleshooting, está
em [../../docs/INSTALACAO.md](../../docs/INSTALACAO.md).

## Caminho rápido (Debian existente)

```bash
sudo ./instalar_no_debian.sh \
  --memoria-dev /dev/nvme0n1 \
  --ssh-key-arquivo /root/id_ed25519.pub
sudo reboot
```

Sem `--memoria-dev`, `/memoria` vira um diretório no root (modo de teste).
O script nunca formata um disco que você não passou explicitamente.

## Caminho imutável (pendrive)

**No GitHub Actions (recomendado):** cadastre a variável `SSH_PUBLIC_KEY`
(chave pública), rode o workflow **Instalador USB** e baixe o artifact
`assistente-instalador` (`.img.zst` ou partes + `juntar_imagem.sh` +
`SHA256SUMS` + `METADADOS.txt`). Acima de 1,5 GiB a imagem é fatiada por causa
do limite de 2 GiB por asset do GitHub Releases.
O workflow valida GPT/GRUB/SSH/SquashFS antes de publicar e falha se não
houver chave SSH.

**Local:**

```bash
sudo ./preparar_rootfs.sh
sudo ../../build/build_squashfs.sh --fstab=partlabel
sudo ./criar_usb_instalador.sh --tamanho 6G --perfil-cpu xeon-e5-2673v3 \
     --ssh-key-arquivo ~/.ssh/id_ed25519.pub
sudo dd if=../../build/out/assistente-instalador.img of=/dev/sdX \
     bs=8M status=progress conv=fsync
```

**Outra CPU:** `--perfil-cpu` escolhe a topologia de `config/hardware.json`
(`xeon-e5-2673v3` é o padrão). O perfil vira `isolcpus`, `CPUAffinity`,
`taskset` e `--threads` dentro do SquashFS. Ver
[../../docs/HARDWARE.md](../../docs/HARDWARE.md).

Validação local da imagem (root, usa loop/mount):

```bash
sudo ./validar_imagem.sh --imagem ../../build/out/assistente-instalador.img
```

A saída é uma imagem **raw** (`.img`), não ISO: grave com `dd` (Rufus em modo
DD). No servidor, o pendrive abre o instalador no `tty1`. Ele pede o disco SATA
e o disco de `/memoria`, confirma a destruição e grava:

```
p1 bios_grub | p2 ESP | p3 /boot | p4 / (SquashFS) | p5 /models
NVMe p1 /memoria
```

## Segurança

- `instalar_em_disco.sh` recusa o disco do próprio pendrive e discos com
  partições montadas.
- `instalar_no_debian.sh` só formata dispositivos passados em
  `--memoria-dev`/`--modelos-dev`; caso contrário, usa diretórios.
- Ambos têm `--dry-run` para inspecionar o plano sem alterar nada.
- O pendrive dá root por autologin a quem tem acesso físico; trate-o como
  ferramenta de manutenção.

## O que não é automatizado

- Download do `.gguf`, binário `llama-server`, Piper e serviço Kokoro: são
  grandes/específicos e ficam em `/models`/`/opt` (ver docs/INSTALACAO.md §4).
- Configuração de rede/SSH do alvo: o SSH usa a chave informada no instalador
  e as políticas de `deploy/etc/ssh/sshd_config.d`.
