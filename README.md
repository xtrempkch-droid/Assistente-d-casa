# Assistente de Casa

Assistente pessoal de voz **100% local**, sem GPU, rodando em CPU x86_64
(JGINYUE X99M-PLUS D3 + Xeon E5-2673 v3, 16 GB DDR3). O sistema é imutável
(SquashFS somente leitura), o estado vive em `/memoria` (NVMe) e os modelos em
`/models` (SATA). O orquestrador é Python puro — **somente biblioteca padrão,
sem pip, sem venv** — e integra llama.cpp, Kokoro-82M/Piper, ALSA e terminais
remotos pela rede local.

> A especificação oficial do projeto é o [AGENTS.md](./AGENTS.md). Em caso de
> divergência, ele prevalece; as decisões e observações estão em
> [docs/ARQUITETURA.md](./docs/ARQUITETURA.md).

## Topologia

| Recurso | Uso (perfil padrão `xeon-e5-2673v3`) |
|---|---|
| CPUs físicas 0–7 | `llama-server` com `taskset -c 0-7`, `--mlock --cache-prompt` (8 threads) |
| CPUs físicas 8–10 | Kokoro-82M (serviço ONNX local, `taskset -c 8-10`) e fallback Piper |
| CPU física 11 | SO, rede, SSH, ALSA, SQLite, busca web e orquestrador (`taskset -c 11`) |
| Hyper-threads 12–23 | Fora da carga de tempo real |
| `/` (SATA) | SquashFS somente leitura; `/opt/assistente` é o código |
| `/models` (SATA) | `.gguf`, symlink `ativo.gguf`, `llama-server`, modelos Piper |
| `/memoria` (NVMe) | SQLite WAL+FTS5, áudios, cache, logs, JSON e chaves SSH |

Kernel: `isolcpus=0-10 nohz_full=0-10 rcu_nocbs=0-10` (ver a observação sobre
o núcleo 11 em [boot/cmdline.txt](./boot/cmdline.txt)). O núcleo 11 fica como
*houskeeping* para rede/IRQ/ALSA, como exige a descrição funcional do
AGENTS.md.

**Trocando de hardware:** a topologia é um dado, não código. `config/hardware.json`
traz perfis prontos (`xeon-e5-2673v3`, `xeon-e5-2680v4`, `epyc-16c`,
`desktop-8c`, `desktop-6c`, `desktop-4c`) e o modo `auto`; o build resolve as
CPUs físicas reais (ignorando hyper-threads) e grava `isolcpus`, `taskset`,
`CPUAffinity` e `--threads`. O padrão reproduz o AGENTS.md ao bit. Ver
[docs/HARDWARE.md](./docs/HARDWARE.md).

## Árvore do repositório

```
.
├── .github/workflows/
│   └── instalador.yml         # build da imagem do pendrive no GitHub Actions
├── AGENTS.md                  # especificação oficial
├── README.md
├── boot/
│   ├── cmdline.txt            # parâmetros de kernel e checklist pós-boot
│   ├── fstab.example          # /models e /memoria com noatime
│   └── grub.cfg.example       # entrada de boot do SquashFS
├── build/
│   ├── build_squashfs.sh      # compõe rootfs+overlay+código e gera a imagem
│   └── README.md              # debootstrap/initramfs
├── config/
│   ├── config.json            # configuração padrão (copiada p/ /memoria)
│   ├── hardware.json          # perfis de CPU (12c, 14c, 16c, 8c... + auto)
│   ├── frases.json            # gatilhos de espera/clima/hora/datas
│   └── datas.json             # datas comemorativas
├── db/
│   ├── schema.sql             # SQLite WAL + FTS5 (idempotente)
│   └── seed.sql               # fatos de exemplo (opcional)
├── deploy/
│   ├── systemd/               # init, llama, orquestrador, hostkeys, TTS (exemplo)
│   ├── etc/                   # asound.conf, sshd, sysctl, journald
│   ├── install/               # rootfs, instalador Debian, .img, validar, juntar
│   ├── models/README.md       # layout da partição /models
│   └── memoria/README.md      # layout/permissões/backup de /memoria
├── docs/
│   ├── ARQUITETURA.md         # decisões e fluxo completo
│   ├── HARDWARE.md            # trocar CPU: perfis, modo auto, limites
│   ├── INSTALACAO.md          # máquina real: Debian ou pendrive imutável
│   ├── BANCADA.md             # teste de bancada passo a passo
│   ├── TROCA_GGUF.md          # a única manutenção rotineira
│   └── AUDIO_REDE.md          # protocolo NDJSON e áudio remoto
├── orchestrator/
│   ├── run.py                 # launcher de bancada
│   ├── assistente/            # pacote Python (stdlib)
│   └── tests/                 # unittest (stdlib)
├── scripts/
│   ├── init_cpu_and_mounts.sh # governador, mounts, configs, SQLite
│   ├── perfil_cpu.py          # resolve hardware.json -> CPUs/kernel cmdline
│   ├── aplicar_perfil_cpu.sh  # grava cpu.env e drop-ins no build
│   ├── start_llama_server.sh  # llama.cpp nos núcleos 0-7
│   ├── start_assistant.sh     # orquestrador no núcleo 11
│   ├── swap_gguf.sh           # troca atômica do modelo + rollback
│   ├── bench.sh               # latência ponta a ponta
│   ├── healthcheck.sh         # /v1/health para cron/monitoração
│   ├── ensure_ssh_hostkeys.sh # host keys persistentes em /memoria
│   ├── backup_memoria.sh      # snapshot SQLite + JSONs
│   ├── check_audio.sh         # teste ALSA (tom 440 Hz)
│   └── fake_llama.py          # llama.cpp falso para bancada
└── terminals/
    ├── cliente_terminal.py    # cliente remoto (texto + WAV via HTTP)
    └── README.md
```

## Como funciona

1. O terminal envia `POST /v1/ask` com `{"text": "...", "audio": "network"}`.
2. A `FilaRequisicoes` (um único worker) garante FIFO entre os terminais.
3. O pipeline tenta **regra instantânea** (saudação/horas/data), **comando de
   memória**, depois **cache de resposta** com TTL.
4. Se a pergunta exigir dados atuais, a busca web roda sob demanda; fatos e
   clima entram no prompt apenas quando relevantes.
5. O SSE do llama.cpp é consumido em streaming; `FiltroThink` descarta
   `<think>...</think>` e `SegmentadorFrases` corta frases para o TTS começar
   antes do LLM terminar.
6. O Kokoro (serviço HTTP local, núcleos 8–10) sintetiza; se o RTF passar de
   1,0 ou o serviço falhar, o Piper assume. O áudio é cacheado por hash.
7. O áudio vai para a placa ALSA local (`aplay`) e/ou para o terminal que fez
   a pergunta (`/v1/audio/<turno>/<seq>.wav`).
8. Conversa, cache e métricas são gravados no SQLite em `/memoria`.

### Por que Kokoro via HTTP?

O orquestrador não pode instalar `onnxruntime` (regra sem pip). A solução é
um serviço local persistente com os pesos ONNX, compatível com
`POST /v1/audio/speech` (formato OpenAI), preso aos núcleos 8–10. O modelo
fica quente; o Python só envia texto e recebe WAV. O Piper é um binário nativo
chamado por frase, usado como fallback. O contrato completo está em
[docs/ARQUITETURA.md](./docs/ARQUITETURA.md#9-tts).

## Bancada rápida (sem modelo, sem placa de som)

```bash
# 1. banco isolado em /tmp (não toca em /memoria)
export ASSISTENTE_MEMORIA=/tmp/assistente-bench
mkdir -p /tmp/assistente-bench/config
cp config/*.json /tmp/assistente-bench/config/
python3 orchestrator/run.py initdb --config config/config.json --seed

# 2. diagnóstico (vai avisar que não há modelo/TTS de produção)
python3 orchestrator/run.py doctor --config config/config.json

# 3. llama.cpp falso + config de bancada
python3 scripts/fake_llama.py --port 18080 &
python3 - <<'PY'
import json
c = json.load(open('config/config.json'))
c['llama']['base_url'] = 'http://127.0.0.1:18080'
c['busca_web']['habilitada'] = False
c['gatilhos']['habilitado'] = False
c['tts']['motor_primario'] = 'silencio'
c['tts']['fallback'] = 'silencio'
c['tts']['engines']['silencio']['enabled'] = True
c['tts']['engines']['kokoro']['enabled'] = False
c['tts']['engines']['piper']['enabled'] = False
c['tts']['engines']['silencio']['command'][1] = '/caminho/do/repo/scripts/tts_silencio.py'
json.dump(c, open('/tmp/assistente-bench/bench.json','w'), ensure_ascii=False, indent=2)
PY

# 4. pergunta local (texto; use --audio local para tocar no ALSA)
python3 orchestrator/run.py ask \
  --config /tmp/assistente-bench/bench.json --audio none \
  "Qual é a capital da França?"
```

O passo a passo completo (servidor HTTP, áudio de rede, `bench.sh`, testes)
está em [docs/BANCADA.md](./docs/BANCADA.md).

## Produção

Há dois caminhos. O **B** é o recomendado se você quer o sistema imutável
descrito no AGENTS.md e nunca montou um Linux do zero — o build inteiro
acontece na nuvem, você só grava o pendrive.

### A. Debian 12 já instalado (root ext4, mutável)

Mais rápido, porque aproveita um Debian que já está rodando. Não gera imagem
e não precisa de pendrive:

```bash
sudo ./deploy/install/instalar_no_debian.sh \
  --memoria-dev /dev/nvme0n1 \
  --ssh-key-arquivo ~/.ssh/id_ed25519.pub
sudo reboot
```

O script instala os pacotes, copia o código para `/opt/assistente`, configura
o SSH por chave, ajusta o GRUB e aplica o perfil de CPU. Continua sendo
Linux normal: dá para editar arquivos e instalar pacotes com `apt`.

### B. Sistema imutável em pendrive (recomendado)

Root em SquashFS somente leitura, exatamente como o AGENTS.md pede. Quem
monta a imagem é o **GitHub Actions**, não você.

#### Antes de começar: os três conceitos que confundem

| Conceito | O que é, em uma frase |
|---|---|
| **GitHub Actions** | um computador do GitHub que roda o build para você. Não instala nada na sua máquina. |
| **Chave SSH** | dois arquivos que substituem senha. Um fica com você, o outro vai para o servidor. |
| **Imagem `.img`** | um "disco inteiro" em um único arquivo. Gravar no pendrive é copiar bit a bit, não é "copiar arquivo". |

Você precisa ter:

- uma conta no GitHub com acesso a este repositório;
- um **pendrive de 8 GB ou mais** — ele será **apagado por completo**;
- a máquina do assistente com **teclado e monitor** ligados (a instalação é
  feita no console, não pelo SSH);
- rede com **cabo** (Wi-Fi não é configurado pelo instalador).

O caminho todo leva ~40 min de trabalho seu, mais 15–25 min esperando o build.

#### Etapa 1 — criar seu par de chaves SSH (5 min)

Uma chave SSH são **dois arquivos gerados juntos**:

| Arquivo | Nome | O que fazer com ele |
|---|---|---|
| privada | `id_ed25519` | **fica só na sua máquina.** Nunca copie, cole ou envie para lugar nenhum. É a sua senha. |
| pública | `id_ed25519.pub` | é esta que vai para o GitHub. Pode ser vista por qualquer pessoa sem risco. |

Se você já usa SSH (GitHub, servidores), provavelmente já tem uma. Teste:

```bash
ls ~/.ssh/id_ed25519.pub
```

**Se o arquivo existir, pule para a Etapa 2 — não gere outra.** Se não
existir, gere:

**Linux ou macOS** (terminal):

```bash
ssh-keygen -t ed25519 -C "assistente de casa"
# Enter para aceitar o caminho padrão
# Enter duas vezes para não usar passphrase (mais simples; troque depois se quiser)
```

> ⚠️ **Se aparecer `Overwrite (y/n)?`, responda `n`.**
> Esse prompt significa que já existe uma chave em `~/.ssh/id_ed25519`.
> Responder `y` **substitui a chave antiga**: todo servidor e conta que
> confiavam nela passam a recusar você — inclusive o `git push` do GitHub se
> você usa SSH. A chave antiga não é recuperada pelo `ssh-keygen`.
>
> Se você já respondeu `y` por engano, o conserto é registrar a chave nova
> onde a antiga estava:
>
> - **GitHub:** Settings (da sua conta, não do repositório) → *SSH and GPG
>   keys* → **New SSH key** → cole o conteúdo do `.pub` → depois teste com
>   `ssh -T git@github.com`;
> - **outros servidores:** `ssh-copy-id -i ~/.ssh/id_ed25519.pub usuario@host`
>   de cada máquina, ou restaure o `authorized_keys` pelo console.
>
> Se a chave antiga não estava registrada em lugar nenhum, não houve perda:
> siga normalmente com a nova.

**Windows 10/11** (PowerShell — o `ssh-keygen` já vem no sistema):

```powershell
ssh-keygen -t ed25519 -C "assistente de casa"
```

O arquivo fica em `C:\Users\SEU_USUARIO\.ssh\id_ed25519.pub`.

Agora **mostre a chave pública** e copie o conteúdo inteiro:

```bash
cat ~/.ssh/id_ed25519.pub
```

```powershell
type $env:USERPROFILE\.ssh\id_ed25519.pub
```

Deve sair **uma linha só**, assim:

```
ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI...resto... assistente de casa
```

`ssh-ed25519` é exatamente o tipo que o projeto pede — o instalador aceita
somente `ssh-ed25519`, `ssh-rsa` e `ecdsa-sha2-*`, e o servidor usa host key
Ed25519 com `AuthenticationMethods publickey`. **Não** use `-t rsa` nem
`-t dsa`.

Copie tudo, do `ssh-ed25519` até o final. É essa linha inteira que vai para o
GitHub — sem ela o build **falha de propósito**, porque não existe acesso por
senha no sistema instalado.

#### Etapa 2 — cadastrar a chave pública no GitHub (2 min)

> A chave vai em **Variables**, não em **Secrets**. Isso confunde quase todo
> mundo: `Secrets` esconde o valor, e o workflow mostra a chave nos metadados
> do build (`METADADOS.txt`) justamente para você conferir qual chave foi
> embutida. Chave pública não é segredo.

1. abra o repositório no navegador;
2. clique em **Settings** (engrenagem, no topo da página do repositório);
3. no menu lateral esquerdo: **Secrets and variables** → **Actions**;
4. clique na aba **Variables** (ao lado de "Secrets");
5. botão verde **New repository variable**;
6. preencha:
   - **Name**: `SSH_PUBLIC_KEY` (exatamente assim, maiúsculas e sublinhado);
   - **Value**: cole a linha que você copiou;
7. **Add variable**.

Você deve ver a variável `SSH_PUBLIC_KEY` listada. Se estiver na aba
*Secrets*, o workflow não a encontra e vai falhar com "SSH é obrigatório".

#### Etapa 3 — rodar o build no GitHub (15–25 min)

1. no repositório, aba **Actions**;
2. na lista da esquerda, clique em **Instalador USB**;
3. botão **Run workflow** (direita) → escolha a branch `main` → preencha:

| Campo | O que colocar | Quando mexer |
|---|---|---|
| `tamanho` | `6G` (padrão) | só se quiser mais espaço em `/models` na imagem; **não é o tamanho do download** |
| `suite` | `bookworm` | deixe como está |
| `perfil_cpu` | vazio | preencha se a CPU não for o Xeon E5-2673 v3: use `auto:12` para 12 núcleos físicos, `auto:8` para 8, ou um perfil nomeado (ver [HARDWARE.md](./docs/HARDWARE.md)) |
| `ssh_public_key` | vazio | só se quiser usar uma chave diferente da variável |
| `publicar_release` | desmarcado | marque para publicar numa Release permanente |
| `tag` | vazio | obrigatório se marcar o item acima |

4. **Run workflow**.

A execução aparece na lista com bolinha **amarela** (rodando). O que ela faz,
em ordem:

1. baixa um Debian mínimo (`debootstrap`) para dentro da imagem;
2. compõe o SquashFS com o código deste repositório;
3. cria a imagem GPT com BIOS + UEFI, instala o GRUB;
4. embute o instalador e a **sua chave pública**;
5. valida a imagem inteira (partições, GRUB, SquashFS, permissões);
6. testa o particionamento num disco falso;
7. comprime com zstd e calcula os SHA256.

Se a bolinha ficar **vermelha**: clique na execução, clique no job
"Construir e validar imagem", abra o passo vermelho e leia as últimas linhas.
Quase sempre é a chave ausente/inválida (etapa 2).

#### Etapa 4 — baixar o resultado (5 min)

1. na página da execução, role até o fim: seção **Artifacts**;
2. baixe **assistente-instalador** (um `.zip`);
3. o artifact fica disponível por **14 dias**. Depois disso precisa rodar de
   novo. Para guardar de vez, use `publicar_release` + `tag` na etapa 3.

Descompacte em uma pasta e coloque o terminal **nela**:

```
assistente-instalador/
├── juntar_imagem.sh                  # junta partes e confere os hashes
├── assistente-instalador.img.zst     # a imagem (se coube em um arquivo)
│   ou  .img.zst.parte-00, -01, ...   # a imagem fatiada (se passou de 1,5 GiB)
├── SHA256SUMS                        # checksums do .zst e do .img
├── SHA256SUMS.partes                 # checksums de cada parte (quando fatiada)
├── METADADOS.txt                     # commit, perfil de CPU, chave embutida
└── validacao.log                     # o que a validação automática conferiu
```

Rode o script para reconstruir e conferir o `.img`:

```bash
chmod +x juntar_imagem.sh
./juntar_imagem.sh
```

No **Windows**, use Git Bash (ou WSL) para esse passo — ele é um script bash.

O script valida cada parte, junta, confere o SHA256 do `.zst` e do `.img` e
avisa se algo estiver corrompido. Se ele terminar com "pronto", a imagem está
íntegra. Repare que ele **descomprime** para o tamanho real (pode ser 5–6 GB
de disco livre, mesmo que o download tenha sido bem menor — a imagem é
esparsa e comprime muito).

#### Etapa 5 — descobrir qual é o seu pendrive

Esta é a etapa mais perigosa: escolher o dispositivo errado apaga o disco do
seu computador. **Confira pelo tamanho, nunca pelo nome.**

**Linux:**

```bash
lsblk -o NAME,SIZE,MODEL,TRAN
```

```
NAME   SIZE MODEL            TRAN
sda  238,5G Samsung SSD 870 sata
sdb   14,9G SanDisk Cruzer  usb     ← este é o pendrive
```

**Windows:** use o Etcher (etapa 6) e escolha o disco na lista dele. Se for usar
`dd`, faça pelo WSL e confira com `lsblk` como acima.

**macOS:**

```bash
diskutil list
```

**Truque infalível:** rode o comando sem o pendrive, anote o resultado, espete
o pendrive e rode de novo. O que apareceu de novo é ele.

#### Etapa 6 — gravar o pendrive (10 min)

**Opção 1 — balenaEtcher (gráfico, Windows/Linux/macOS, mais fácil):**

1. instale o Etcher em <https://etcher.balena.io>;
2. **Flash from file** → escolha `assistente-instalador.img`;
3. **Select target** → o pendrive (confira o tamanho!);
4. **Flash**.

**Opção 2 — linha de comando (Linux/macOS):**

```bash
# APAGA TODO o /dev/sdX. Substitua pelo SEU pendrive, sem número no final.
sudo dd if=assistente-instalador.img of=/dev/sdX bs=8M status=progress conv=fsync
sync
```

Três erros clássicos aqui:

- usar `/dev/sdX1` (partição) em vez de `/dev/sdX` (disco inteiro) — não
  funciona;
- usar o disco do sistema em vez do pendrive — o sistema morre;
- não rodar `sync` — o pendrive sai incompleto e não boota.

O pendrive é uma **imagem crua**, não uma ISO. Rufus funciona, mas escolha
explicitamente o modo **DD Image** quando ele perguntar.

#### Etapa 7 — instalar na máquina (10 min)

1. espete o pendrive na máquina do assistente e ligue;
2. entre no menu de boot (geralmente `F8`, `F11`, `F12` ou `Del`) e escolha o
   pendrive. Se não aparecer, desligue o **Secure Boot** na BIOS/UEFI: a
   imagem não tem assinatura digital da Microsoft e o firmware recusa bootar;
3. o instalador abre sozinho no console (`tty1`), pedindo:

```
Disco de instalação (ex.: /dev/sda):            ← o SSD SATA de 250 GB
Disco de /memoria (ex.: /dev/nvme0n1) ou 0:     ← o NVMe (ou 0 para usar o SATA)
Digite o caminho do disco para confirmar a destruição dos dados (/dev/sda):
```

Na última pergunta, digite o caminho **completo** (`/dev/sda`). É uma trava
proposital: nada é apagado antes disso.

4. ele particiona, grava o SquashFS, instala o GRUB e grava sua chave SSH;
5. quando terminar, **remova o pendrive** e reinicie.

O que fica no disco:

```
SATA:  p1 bios_grub | p2 ESP (UEFI) | p3 /boot | p4 / (SquashFS, read-only) | p5 /models
NVMe:  p1 /memoria  (SQLite, cache, áudios, JSONs, chaves SSH)
```

O root é **somente leitura**. Configuração e dados vivem em `/memoria`, e os
modelos em `/models`. Não existe `apt install` no sistema rodando — é por
isso que a imagem é gerada na nuvem.

#### Etapa 8 — primeiro acesso por SSH (5 min)

Descubra o IP da máquina de um destes jeitos:

- no roteador, na lista de dispositivos DHCP (o nome costuma ser `assistente`);
- no monitor da máquina, antes de tirar o teclado: `ip -4 addr show`.

Depois, do seu computador:

```bash
ssh -i ~/.ssh/id_ed25519 assistente@192.168.0.50
```

- no Windows, o comando é o mesmo, no PowerShell;
- na primeira conexão ele pergunta se confia na fingerprint: digite `yes`;
- **não existe senha.** Se pedir senha, a chave pública não foi gravada — veja
  "Se algo der errado" abaixo.

O usuário é `assistente`. `root` é bloqueado e o `sudo` só libera
`swap_gguf.sh`.

> `assistente@casa.local` só funciona se a sua rede tiver mDNS. O sistema
> **não** traz avahi instalado. Se quiser um nome em vez de IP, adicione uma
> linha no `/etc/hosts` do seu computador:
> `192.168.0.50  casa`.

Confira que subiu:

```bash
systemctl status assistente-llama assistente --no-pager
curl -s http://127.0.0.1:8787/v1/health
cat /etc/assistente/perfil.txt      # topologia de CPU que foi gravada
```

#### Etapa 9 — instalar o modelo (5 min + download)

O `.gguf` **não cabe** na imagem de instalação (são 2–3 GB). Ele é o único
arquivo grande que você coloca depois:

```bash
# do seu computador — envie para /memoria/tmp, NUNCA para /tmp
scp -i ~/.ssh/id_ed25519 Llama-3.2-3B-Instruct-Q4_K_M.gguf \
    assistente@192.168.0.50:/memoria/tmp/

# entre na máquina
ssh -i ~/.ssh/id_ed25519 assistente@192.168.0.50
sudo /opt/assistente/scripts/swap_gguf.sh /memoria/tmp/Llama-3.2-3B-Instruct-Q4_K_M.gguf
```

> Use `/memoria/tmp`, **não** `/tmp`. Em sistema imutável o `/tmp` é memória
> RAM (tmpfs) de apenas 256 MB — o `scp` de um modelo de 3 GB falharia com
> "No space left on device". O `/memoria` é o NVMe, com espaço de sobra.

O script valida o arquivo, troca o symlink `/models/ativo.gguf` de forma
atômica e testa; se falhar, volta ao modelo anterior. Depois disso o serviço
já responde. É a **única manutenção rotineira** do sistema — ver
[TROCA_GGUF.md](./docs/TROCA_GGUF.md).

#### Se algo der errado

| Sintoma | Causa provável | O que fazer |
|---|---|---|
| Build falha: "SSH é obrigatório" | variável não cadastrada ou na aba *Secrets* | refaça a Etapa 2 |
| Build falha: "Chave SSH inválida" | colou a chave **privada**, faltou o prefixo `ssh-ed25519`, ou é outro tipo (`-t rsa`) | copie de novo o `.pub` inteiro, começando em `ssh-ed25519` |
| `git push` no GitHub parou de funcionar | a chave foi sobrescrita na Etapa 1 | registre o novo `.pub` em *Settings → SSH and GPG keys* |
| Build falha: "espaço insuficiente" | `tamanho` grande demais para o disco do runner | use `6G` |
| Build falha: "perfil_cpu=auto usaria os núcleos DESTE runner" | `auto` lê a CPU do runner (2 núcleos), não a do destino | use `auto:12` (núcleos físicos do seu Xeon) |
| `scp` do modelo: "No space left on device" | enviou para `/tmp` (256 MB em RAM) | envie para `/memoria/tmp/` |
| Pendrive não aparece no boot | Secure Boot ligado, ou ordem de boot | desligue Secure Boot; use o menu de boot (`F12`) |
| Instalador não abre | pendrive mal gravado | regrave, rode `sync`, troque de pendrive |
| GRUB aparece, mas o sistema não sobe | kernel travou no isolamento de CPU | escolha a entrada "sem isolamento de CPU" no menu do GRUB |
| GRUB nem aparece | instalação foi para o disco errado | reinstale escolhendo o disco SATA correto |
| SSH pede senha | chave não gravada | reinstale, ou entre pelo console e confira `/memoria/etc/ssh/authorized_keys/assistente` |
| SSH: "Permission denied (publickey)" | conectou com outro usuário | o usuário é `assistente`, não `root` |
| Não consigo resolver `casa.local` | sem mDNS | use o IP ou adicione ao `/etc/hosts` |
| Serviços não sobem | modelo ausente | faça a Etapa 9 |

Mais detalhes, incluindo log serial e recuperação, em
[docs/INSTALACAO.md](./docs/INSTALACAO.md).

#### Build local da imagem (alternativa, sem GitHub)

Se preferir construir na sua própria máquina Debian/Ubuntu (precisa de root,
~10 GB livres e internet):

```bash
sudo ./deploy/install/preparar_rootfs.sh
sudo ./build/build_squashfs.sh --fstab=partlabel
sudo ./deploy/install/criar_usb_instalador.sh --tamanho 6G \
     --ssh-key-arquivo ~/.ssh/id_ed25519.pub
sudo dd if=build/out/assistente-instalador.img of=/dev/sdX \
     bs=8M status=progress conv=fsync
```

O resultado é o mesmo `.img` que o GitHub gera. O workflow
[`.github/workflows/instalador.yml`](./.github/workflows/instalador.yml) roda
exatamente esses passos, mais a validação.

O root SquashFS é montado somente leitura; configuração e dados ficam em
`/memoria`. O serviço roda como usuário `assistente`, no grupo `audio`, sem
root interativo. O SSH aceita apenas chave (ver
[deploy/etc/ssh/sshd_config.d/10-assistente.conf](./deploy/etc/ssh/sshd_config.d/10-assistente.conf)).

## Troca do modelo (manutenção rotineira)

```bash
scp novo-modelo.gguf assistente@192.168.0.50:/memoria/tmp/
ssh assistente@192.168.0.50
sudo /opt/assistente/scripts/swap_gguf.sh /memoria/tmp/novo-modelo.gguf
sudo /opt/assistente/scripts/swap_gguf.sh --status
sudo /opt/assistente/scripts/swap_gguf.sh --rollback   # se precisar
```

O script valida o magic `GGUF`, espaço/RAM, copia de forma atômica, troca o
symlink `ativo.gguf` e faz health check; se falhar, volta ao modelo anterior.
Detalhes em [docs/TROCA_GGUF.md](./docs/TROCA_GGUF.md).

## Testes

```bash
cd orchestrator
python3 -m unittest discover -s tests -t . -v
```

59 testes cobrem texto PT-BR, `<think>`, SQLite/FTS5/WAL, cache TTL, memória,
gatilhos, SSE do llama.cpp, RTF/cache de TTS, fila ALSA, validação de turnos e
o resolvedor de perfil de CPU (topologia, SMT, modo `auto`).

Os scripts de build/instalação têm `--dry-run`; `shellcheck -x` cobre todos os
`.sh` e `python3 -m py_compile` cobre o Python.

## Observações de projeto

- **Núcleo 11:** o AGENTS.md cita `isolcpus=0-11` e também exige o 11 fora do
  isolamento. Prevaleceram as funções do 11 (SO/rede/ALSA/SQLite); o cmdline
  usa 0–10 e fixa o orquestrador no 11 via `taskset`/systemd.
- **RTF:** o AGENTS.md diz “fallback se RTF < 1,0”. RTF aqui é
  `tempo_de_síntese ÷ duração_do_áudio`; fallback quando `RTF >= 1,0`
  (`tts.rtf_max`), que é a leitura que significa “não acompanha o tempo real”.
- **Sem pip/venv:** nenhum import de terceiros. Kokoro é um serviço externo;
  Piper/llama.cpp são binários nativos. Testes e ferramentas usam `unittest`.
- **Sem servidor de som:** ALSA direto via `aplay`; `dmix` opcional em
  `deploy/etc/asound.conf` para misturar com outros sons.

## Documentação

- [Arquitetura e decisões](./docs/ARQUITETURA.md)
- [Trocar o hardware (perfis de CPU)](./docs/HARDWARE.md)
- [Instalação em máquina real](./docs/INSTALACAO.md)
- [Teste de bancada](./docs/BANCADA.md)
- [Troca de .gguf via SSH](./docs/TROCA_GGUF.md)
- [Áudio local e rede](./docs/AUDIO_REDE.md)
- [Layout de /models](./deploy/models/README.md)
- [Layout de /memoria](./deploy/memoria/README.md)
