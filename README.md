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

Há dois caminhos, detalhados em [docs/INSTALACAO.md](./docs/INSTALACAO.md):

**A. Debian 12 já instalado** (mais rápido, root ext4):

```bash
sudo ./deploy/install/instalar_no_debian.sh \
  --memoria-dev /dev/nvme0n1 \
  --ssh-key-arquivo /root/id_ed25519.pub
sudo reboot
```

**B. Sistema imutável em pendrive** (root SquashFS, como no AGENTS.md):

A forma recomendada é deixar o GitHub Actions construir a imagem:

1. cadastre a variável `SSH_PUBLIC_KEY` (sua chave **pública** Ed25519);
2. Actions → **Instalador USB** → `Run workflow` (opcional: `perfil_cpu` para
   outra CPU, `tamanho` para mudar a imagem);
3. baixe o artifact `assistente-instalador` e grave:

```bash
unzip assistente-instalador.zip
chmod +x juntar_imagem.sh && ./juntar_imagem.sh   # valida hashes, junta partes
sudo dd if=assistente-instalador.img of=/dev/sdX bs=8M status=progress conv=fsync
```

O GitHub Releases limita cada arquivo a 2 GiB; acima de 1,5 GiB a imagem vem
fatiada (`.parte-00`, `.parte-01`...) e o `juntar_imagem.sh` remonta. Detalhes
em [docs/INSTALACAO.md](./docs/INSTALACAO.md) §3.0, "Limites do GitHub".

O build local continua disponível:

```bash
sudo ./deploy/install/preparar_rootfs.sh
sudo ./build/build_squashfs.sh --fstab=partlabel
sudo ./deploy/install/criar_usb_instalador.sh --tamanho 6G \
     --ssh-key-arquivo ~/.ssh/id_ed25519.pub
sudo dd if=build/out/assistente-instalador.img of=/dev/sdX \
     bs=8M status=progress conv=fsync
```

O pendrive abre o instalador no `tty1`, particiona o SATA (bios_grub, ESP,
/boot, raiz SquashFS, /models) e o NVMe (/memoria), instala GRUB UEFI+BIOS e
grava sua chave SSH. **Sem chave SSH o build/instalação aborta** — não existe
acesso por senha nem root direto.

O LLM não cabe na imagem: depois do primeiro boot, entre por SSH e rode
`sudo /opt/assistente/scripts/swap_gguf.sh /tmp/modelo.gguf`. Depois:

```bash
curl -s http://127.0.0.1:8787/v1/health
systemctl status assistente-llama assistente --no-pager
```

O root SquashFS é montado somente leitura; configuração e dados ficam em
`/memoria`. O serviço roda como usuário `assistente`, no grupo `audio`, sem
root interativo. O SSH aceita apenas chave Ed25519 (ver
[deploy/etc/ssh/sshd_config.d/10-assistente.conf](./deploy/etc/ssh/sshd_config.d/10-assistente.conf)).

## Troca do modelo (manutenção rotineira)

```bash
scp novo-modelo.gguf assistente@casa.local:/tmp/
ssh assistente@casa.local
sudo /opt/assistente/scripts/swap_gguf.sh /tmp/novo-modelo.gguf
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
