# Trocar o hardware (perfis de CPU)

**Resposta curta:** sim. A topologia de núcleos é um *dado de configuração*
(`config/hardware.json`), não código. Você escolhe o perfil — por exemplo
`xeon-e5-2673v3`, `epyc-16c`, `desktop-8c` ou `auto` — e o build grava
`isolcpus`, `taskset`, `CPUAffinity` e o número de threads do llama.cpp de
acordo. O que **não** muda é a arquitetura: a imagem é **x86_64 com AVX2**.

## 1. O que é fixo e o que é configurável

| Item | Flexível? | Observação |
|---|---|---|
| Número de núcleos físicos | **Sim** | qualquer valor ≥ 3 pelo modo `auto`; ≥ 4 pelos perfis prontos |
| Quais CPUs para llama.cpp / TTS / orquestrador | **Sim** | definido por perfil |
| Hyper-threads | **Automático** | o resolvedor sempre usa 1 thread por núcleo físico |
| Modelo de CPU (Intel/AMD) | **Sim**, se for x86_64 | Haswell+, Zen+, qualquer coisa com AVX2 |
| RAM | **Sim** | 16 GB é o alvo do AGENTS.md; 8 GB funciona com modelo 1B/3B Q4 |
| Placa-mãe, chipset, disco | **Sim** | o `fstab` usa `PARTLABEL`, não UUID de hardware |
| Arquitetura | **Não** | ARM/ARM64 exigiria rootfs e binários próprios (llama.cpp, Kokoro) |
| GPU | **Não** | o projeto é 100% CPU por decisão de arquitetura |

O `fstab` do sistema imutável usa `PARTLABEL=boot/models/memoria` e o GRUB usa
`root=PARTUUID=...` — os dois são gravados pelo instalador na máquina de
destino. Por isso o mesmo SquashFS serve para placas diferentes.

## 2. Perfis disponíveis

```bash
./scripts/perfil_cpu.py listar
```

```
  desktop-4c        4 núcleos  Desktop 4 núcleos fisicos (minimo)
  desktop-6c        6 núcleos  Desktop 6 nucleos fisicos
  desktop-8c        8 núcleos  Desktop 8 nucleos fisicos (ex.: Ryzen 7 / i7 8c)
  epyc-16c         16 núcleos  AMD EPYC/Ryzen 16 nucleos fisicos
* xeon-e5-2673v3   12 núcleos  Intel Xeon E5-2673 v3 (Haswell-EP, 12c/24t)
  xeon-e5-2680v4   14 núcleos  Intel Xeon E5-2680 v4 (Broadwell-EP, 14c/28t)
```

Divisão de cada perfil:

| Perfil | llama.cpp | TTS | Orquestrador/SO | Threads llama |
|---|---|---|---|---|
| `desktop-4c` | 0-1 | 2 | 3 | 2 |
| `desktop-6c` | 0-3 | 4 | 5 | 4 |
| `desktop-8c` | 0-4 | 5-6 | 7 | 5 |
| `xeon-e5-2673v3` | 0-7 | 8-10 | 11 | 8 |
| `xeon-e5-2680v4` | 0-9 | 10-12 | 13 | 10 |
| `epyc-16c` | 0-11 | 12-14 | 15 | 12 |

`xeon-e5-2673v3` é o padrão e reproduz exatamente o AGENTS.md.

### Modo `auto` e `auto:N`

O layout automático usa a mesma proporção dos perfis prontos:

```
TTS         = min(3, max(1, núcleos // 4))
llama.cpp   = núcleos - TTS - 1
orquestador = último núcleo
```

Com 12 núcleos isso dá 8/3/1, igual ao AGENTS.md.

Há duas formas de informar o tamanho — e a diferença importa:

| Valor | De onde vêm os núcleos | Quando usar |
|---|---|---|
| `auto` | da **máquina que está construindo** (sysfs) | build rodando na própria máquina de destino |
| `auto:N` | de `N`, declarado por você | build em outra máquina: **CI, notebook, VM** |

> **No GitHub Actions use `auto:12`, nunca `auto`.**
> O runner `ubuntu-24.04` tem 4 vCPU = **2 núcleos físicos**. `auto` leria esse
> número e falharia com `layout automatico precisa de >= 3 nucleos fisicos`
> — ou, num runner maior, geraria uma imagem com a topologia errada.
> O workflow rejeita `auto` puro antes de começar o build.

```bash
./scripts/perfil_cpu.py mostrar --perfil auto:12
./scripts/perfil_cpu.py mostrar --perfil auto:8
```

Com `auto:N`, se a máquina de build **não** tiver exatamente `N` núcleos
físicos, o layout é canônico (núcleo físico *i* → CPU lógica *i*), o que
independe da topologia de quem construiu. Se tiver exatamente `N`, o
mapeamento real de sysfs é usado.

## 3. Como trocar o perfil

### 3.1 Pelo GitHub Actions (recomendado)

1. **Actions** → **Instalador USB** → **Run workflow**;
2. preencha `perfil_cpu` com o nome do perfil (ex.: `epyc-16c`) ou deixe vazio
   para usar o `perfil_ativo` do `hardware.json`;
3. a imagem sai com o GRUB, as units e os scripts já ajustados.

### 3.2 Build local

```bash
# 1. escolha no arquivo (vale para todos os builds)
$EDITOR config/hardware.json     # "perfil_ativo": "epyc-16c"

# 2. confira o que vai ser gravado
./scripts/perfil_cpu.py listar
./scripts/perfil_cpu.py mostrar --perfil epyc-16c
./scripts/perfil_cpu.py cmdline --perfil epyc-16c

# 3. gere a imagem (squashfs + pendrive)
sudo ./deploy/install/criar_usb_instalador.sh \
  --perfil-cpu epyc-16c \
  --ssh-key-arquivo ~/.ssh/id_ed25519.pub
```

Sem gerar o pendrive, só o SquashFS:

```bash
sudo ./build/build_squashfs.sh --perfil=epyc-16c
```

O `--perfil-cpu` tem precedência sobre o `perfil_ativo` e é validado **antes**
do debootstrap — perfil inválido falha em segundos.

### 3.3 Instalação sobre um Debian existente

```bash
sudo ./deploy/install/instalar_no_debian.sh \
  --perfil-cpu desktop-8c \
  --ssh-key-arquivo ~/.ssh/id_ed25519.pub
```

Esse instalador grava `/etc/assistente/cpu.env`, os drop-ins de `CPUAffinity`,
e emenda a `GRUB_CMDLINE_LINUX_DEFAULT` com a linha de kernel do perfil.

## 4. O que o perfil grava

Durante `build/build_squashfs.sh`, `scripts/aplicar_perfil_cpu.sh` escreve no
SquashFS:

| Arquivo | Conteúdo |
|---|---|
| `/etc/assistente/cpu.env` | `ASSISTENTE_LLAMA_CPUS`, `ASSISTENTE_TTS_CPUS`, `ASSISTENTE_ORQUESTRADOR_CPU`, `ASSISTENTE_LLAMA_THREADS`, `ASSISTENTE_CMDLINE_KERNEL` |
| `/etc/assistente/kernel-cmdline.txt` | `isolcpus=`, `nohz_full=`, `rcu_nocbs=` do perfil |
| `/etc/assistente/perfil.txt` | resumo legível (auditoria) |
| `/etc/systemd/system/assistente-llama.service.d/20-cpu.conf` | `CPUAffinity=` |
| `/etc/systemd/system/assistente.service.d/20-cpu.conf` | `CPUAffinity=` |

`start_llama_server.sh`, `start_assistant.sh`, `init_cpu_and_mounts.sh` e o TTS
fazem `source` de `cpu.env`. Sem esse arquivo (bancada), valem os defaults do
AGENTS.md. Como `/` é SquashFS somente leitura, **tudo isso é decidido no
build**: não existe “editar a topologia” no sistema já instalado.

O instalador de destino (`instalar_em_disco.sh`) lê
`/etc/assistente/kernel-cmdline.txt` de dentro do SquashFS ao gerar o
`grub.cfg`, então a mídia instala exatamente o perfil que foi construído.

## 5. Criar um perfil novo

Adicione um bloco em `config/hardware.json`:

```json
"meu-servidor": {
  "nome_amigavel": "Meu servidor 10 núcleos",
  "descricao": "10 núcleos físicos: 7 llama.cpp, 2 TTS, 1 orquestrador.",
  "nucleos_fisicos": 10,
  "llama": { "cpus": "0-6", "threads": 7 },
  "tts": { "cpus": "7-8" },
  "orquestrador": { "cpus": "9" },
  "governador": "performance",
  "modelo_recomendado": "Llama-3.2-3B-Instruct Q4_K_M"
}
```

Depois valide:

```bash
./scripts/perfil_cpu.py validar     # confere TODOS os perfis
```

Regras verificadas pelo resolvedor:

- `cpus` são **índices de núcleos físicos**, não IDs lógicos;
- ninguém pode estar em dois grupos ao mesmo tempo;
- nenhum índice pode ser ≥ `nucleos_fisicos`;
- `threads` deve bater com o tamanho de `llama.cpus` (ou ser omitido);
- o núcleo do orquestrador nunca entra em `isolcpus`.

## 6. Verificar depois do boot

```bash
# 1. o kernel recebeu o isolamento do perfil
cat /proc/cmdline | tr ' ' '\n' | grep -E 'isolcpus|nohz_full|rcu_nocbs'
cat /sys/devices/system/cpu/isolated
cat /sys/devices/system/cpu/nohz_full

# 2. o perfil que foi gravado
cat /etc/assistente/perfil.txt
cat /etc/assistente/cpu.env

# 3. cada processo no seu lugar
taskset -pc "$(pgrep -f llama-server)"
taskset -pc "$(pgrep -f 'assistente.main')"
systemctl show assistente.service -p CPUAffinity

# 4. diagnóstico do orquestrador (compara afinidade real x perfil)
python3 -m assistente.main doctor
```

Saída esperada no Xeon com o perfil padrão: `isolated = 0-10`,
`llama-server` em `0-7`, orquestrador em `11`.

## 7. Limites práticos

- **Núcleos × modelo:** 8 threads sustentam um 3B Q4 com ~10–20 tokens/s;
  com 4 núcleos use um modelo 1B, senão a latência mata a conversa.
- **RAM × modelo:** 3B Q4_K_M ≈ 2 GB + 4k de contexto ≈ 1 GB. Com 8 GB de RAM
  não rode contexto gigante nem dois modelos.
- **`--mlock`:** o llama.cpp trava o modelo na RAM. Em máquina com pouca
  memória, reduza `llama.ctx` em vez de desligar o `mlock` (evita swap no NVMe).
- **AVX2:** sem AVX2 o llama.cpp cai para kernels genéricos e o RTF passa de
  1,0. Não é suportado como alvo.
- **SMT:** hyper-threads nunca recebem carga de tempo real. Ganho de usar SMT
  aqui é negativo (contenção de cache), por isso o mapa usa 1 thread por núcleo.
- **Trocar de máquina sem reinstalar:** não é suportado — o perfil está no
  SquashFS. Regenere a imagem (ou rode `instalar_no_debian.sh`) na máquina nova.

## 8. Mudanças que continuam sendo só `.gguf` via SSH

O perfil é hardware; o modelo é dado. Depois de instalado, a única manutenção
rotineira continua sendo trocar o `.gguf`:

```bash
scp modelo-novo.gguf assistente@192.168.0.50:/memoria/tmp/
ssh assistente@192.168.0.50 \
  sudo /opt/assistente/scripts/swap_gguf.sh /memoria/tmp/modelo-novo.gguf
```

Ver [TROCA_GGUF.md](./TROCA_GGUF.md).
