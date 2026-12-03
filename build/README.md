# build/ - imagem imutável (SquashFS)

Este diretório contém insumos de **build**; nada aqui é necessário em runtime
além do que é copiado para dentro de `/opt/assistente`.

```
build/
├── build_squashfs.sh     # compõe rootfs + overlay + código e gera o squashfs
├── overlay/              # arquivos que sobrescrevem o rootfs base
│   └── etc/
│       ├── systemd/system/...   (units instaladas em produção)
│       ├── ssh/sshd_config.d/
│       └── sysctl.d/
├── out/                  # imagens geradas (não versionado)
└── rootfs/               # rootfs Debian mínimo (não versionado; gerado)
```

O caminho automatizado completo está em
[../docs/INSTALACAO.md](../docs/INSTALACAO.md). Resumo:

```bash
sudo ./deploy/install/preparar_rootfs.sh          # cria build/rootfs
sudo ./build/build_squashfs.sh --fstab=partlabel  # gera build/out/*.squashfs
sudo ./deploy/install/criar_usb_instalador.sh \
     --ssh-key-arquivo ~/.ssh/id_ed25519.pub     # gera o .img do pendrive
```

Ou deixe o GitHub Actions fazer tudo: workflow **Instalador USB**
(`.github/workflows/instalador.yml`), com a variável `SSH_PUBLIC_KEY`.
O build gera `build/rootfs`, o SquashFS, o live e valida a imagem antes de
publicar o artifact `.img.zst`.

## Perfil de CPU no build

`build_squashfs.sh` resolve `config/hardware.json` (via
`scripts/aplicar_perfil_cpu.sh`) e grava dentro da imagem:

```
/etc/assistente/cpu.env             ASSISTENTE_LLAMA_CPUS, _TTS_CPUS, _LLAMA_THREADS...
/etc/assistente/kernel-cmdline.txt  isolcpus=..., nohz_full=..., rcu_nocbs=...
/etc/systemd/system/*.service.d/20-cpu.conf   CPUAffinity
```

Para gerar a imagem de outra CPU:

```bash
sudo ./build/build_squashfs.sh --fstab=partlabel      # perfil_ativo do JSON
sudo ./build/build_squashfs.sh --perfil=epyc-16c      # perfil avulso
```

O perfil padrão reproduz exatamente o AGENTS.md. Detalhes em
[../docs/HARDWARE.md](../docs/HARDWARE.md).

## 1. Rootfs base (Debian 12, x86_64)

O script `deploy/install/preparar_rootfs.sh` faz o debootstrap com os pacotes
mínimos (kernel, systemd, python3, ALSA, SSH, firmware), cria o usuário
`assistente`, configura timezone e gera o initramfs com **squashfs**.
Manualmente, o equivalente seria:

```bash
sudo apt install debootstrap squashfs-tools
sudo debootstrap --variant=minbase \
  --components=main,contrib,non-free-firmware --include=\
systemd,systemd-sysv,initramfs-tools,linux-image-amd64,python3,\
alsa-utils,curl,ca-certificates,openssh-server,util-linux,procps,\
iproute2,kmod,firmware-linux-free,firmware-realtek,intel-microcode \
  bookworm build/rootfs http://deb.debian.org/debian
sudo chroot build/rootfs useradd -m -d /home/assistente \
  -s /usr/sbin/nologin -G audio assistente
echo squashfs | sudo tee -a build/rootfs/etc/initramfs-tools/modules
sudo chroot build/rootfs update-initramfs -u -k all
```

> `llama-server` e os binários de TTS **não** ficam no rootfs: são atualizáveis
> em `/models` e `/opt`. Copie `llama-server` para `/models/llama-server`.

## 2. Gerar a imagem

```bash
sudo ./build/build_squashfs.sh --fstab=partlabel build/out/assistente-root.squashfs
```

Opções de `--fstab`:

| Modo | Uso |
|---|---|
| `partlabel` (padrão) | sistema instalado em disco: `/boot`, `/models`, `/memoria` por `PARTLABEL` |
| `uuid` | cópia de `boot/fstab.example` com placeholders (inspeção manual) |
| `nenhum` | boot de bancada, sem `/etc/fstab` |

O script copia `orchestrator/`, `db/`, `scripts/`, `config/`, `docs/`,
`terminals/`, `AGENTS.md`, `README.md`, units systemd (exceto `.example`) e
`/etc` de `deploy/etc`. Ele cria apenas os **pontos de montagem vazios**
`/memoria` e `/models`; aborta se encontrar dados neles. Também grava
`/etc/machine-id` vazio, porque `/etc` será somente leitura.

## 3. Initramfs com SquashFS

O kernel precisa montar a partição SquashFS como root. O `preparar_rootfs.sh`
adiciona `squashfs` a `/etc/initramfs-tools/modules` e roda
`update-initramfs -u -k all`. **Não** use `MODULES="squashfs"` em
`conf.d/`: isso substitui o `most` e pode deixar de fora `ahci`/`nvme`, fazendo
o disco desaparecer no boot. Se editar o rootfs manualmente, repita esse passo
antes de gerar a imagem.

## 4. Instalador em pendrive

`deploy/install/criar_usb_instalador.sh` monta um Debian live mínimo em uma
imagem GPT (ESP + bios_grub + ext4), copia o SquashFS e o instalador, instala
GRUB UEFI (removível) e BIOS, e configura autologin root no `tty1` para rodar
`instalar_em_disco.sh`. O `.img` resultante é gravado com `dd` no pendrive.

## 5. Observações

- A imagem é **somente leitura**; qualquer escrita em `/` falha por design.
  Use `/memoria` (rw) para estado; `/var` é tmpfs e o journald é volátil.
- `/memoria/etc/ssh` guarda host keys e `authorized_keys`; sobrevive a uma
  reinstalação da raiz se o NVMe for preservado.
- Não habilite swap no NVMe: 16 GB DDR3 são suficientes para o modelo 3B Q4
  com `--mlock`; swap só introduziria latência imprevisível.
- Para testar em VM, use o menu “sem isolamento” (a VM pode ter menos núcleos)
  e `console=ttyS0` para ver o boot sem GPU.
