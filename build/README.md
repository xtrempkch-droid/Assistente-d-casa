# build/ - imagem imutável (SquashFS)

Este diretório contém apenas insumos de **build**; nada aqui é necessário em
runtime além do que é copiado para dentro de `/opt/assistente`.

```
build/
├── build_squashfs.sh     # compõe rootfs + overlay + código e gera o squashfs
├── overlay/              # arquivos que sobrescrevem o rootfs base
│   └── etc/
│       ├── systemd/system/...   (units instaladas em produção)
│       ├── ssh/sshd_config.d/
│       └── sysctl.d/
└── rootfs/               # rootfs Debian mínimo (NÃO versionado; gerado)
```

## 1. Gerar o rootfs base (Debian 12, x86_64)

```bash
sudo apt install debootstrap squashfs-tools
sudo debootstrap --variant=minbase bookworm build/rootfs \
     http://deb.debian.org/debian
```

Instale no rootfs (via `chroot`) apenas o necessário:

```bash
sudo chroot build/rootfs apt update
sudo chroot build/rootfs apt install -y --no-install-recommends \
     linux-image-amd64 initramfs-tools systemd systemd-sysv \
     python3 alsa-utils curl ca-certificates openssh-server \
     util-linux procps iproute2
```

> `llama-server` e os binários de TTS **não** ficam no rootfs: são atualizáveis
> em `/models` e `/opt` conforme a política de manutenção. Copie o binário
> `llama-server` para `/models/llama-server` (mesma partição dos .gguf).

Configure no chroot:

```bash
echo assistente > build/rootfs/etc/hostname
printf 'root:!\n' | chpasswd -R build/rootfs   # sem login root direto
```

Crie o usuário do serviço:

```bash
sudo chroot build/rootfs useradd -r -m -d /var/lib/assistente -s /usr/sbin/nologin assistente
sudo chroot build/rootfs adduser assistente audio
```

## 2. Gerar a imagem

```bash
sudo ./build/build_squashfs.sh build/out/assistente-root.squashfs --fstab
```

O script copia `orchestrator/`, `db/`, `scripts/`, `config/`, `README.md`,
`AGENTS.md`, units e `/etc` do overlay. Dados (`/memoria`, `/models`) nunca
entram na imagem: o script aborta se encontrar esses diretórios no staging.

## 3. Initramfs com suporte a SquashFS

Se o root for SquashFS, o initramfs precisa dos módulos:

```bash
echo 'MODULES="squashfs overlay"' >> build/rootfs/etc/initramfs-tools/conf.d/squashfs
sudo chroot build/rootfs update-initramfs -u -k all
```

## 4. Observações

- A imagem é **somente leitura**; qualquer escrita em `/` falha por design.
  Use `/memoria` (RW) para estado e `/var/tmp` (tmpfs) para temporários.
- Não habilite swap no NVMe: 16 GB DDR3 são suficientes para o modelo 3B Q4
  com `--mlock`; swap só introduziria latência imprevisível.
- Para testar a imagem em VM, adicione `console=ttyS0` e remova os parâmetros
  de isolamento (a VM de bancada pode ter menos núcleos).
