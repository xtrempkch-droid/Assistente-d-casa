# Arquitetura e decisões

Este documento explica o **porquê** de cada módulo e como o sistema cumpre o
AGENTS.md. Ele é a referência para evolução; o README é o guia rápido.

## 1. Restrições que guiam o desenho

1. **100% CPU, sem GPU.** O orçamento é de 8 núcleos físicos para um modelo 3B
   Q4 e 3 núcleos para TTS; o núcleo 11 é o único que pode atender rede,
   ALSA, SQLite e o processo Python.
2. **Python puro (stdlib), sem pip/venv.** Nenhuma inferência de ONNX ou
   llama.cpp pode viver dentro do processo Python. A integração é sempre por
   HTTP local (llama.cpp, Kokoro) ou subprocesso nativo (Piper, aplay).
3. **Root imutável.** Escrita só em `/memoria` (NVMe) e, durante manutenção,
   em `/models` (SATA). Nada de estado em `/tmp` ou `/var` persistente.
4. **Latência de voz.** O usuário precisa ouvir algo em ~0,6–1,5 s em
   perguntas simples; respostas longas podem usar gatilhos para mascarar a
   espera real, mas nunca inventar espera.

## 2. Topologia de CPU e processos

A tabela mostra o **perfil padrão** (`xeon-e5-2673v3`). Os números vêm de
`config/hardware.json`, resolvidos no build por `scripts/perfil_cpu.py` e
gravados em `/etc/assistente/cpu.env` + drop-ins de `CPUAffinity`. Trocar de
CPU é trocar o perfil, não o código (ver [HARDWARE.md](./HARDWARE.md)).

| Processo | Afinidade | Prioridade | Observações |
|---|---|---|---|
| `llama-server` | `0-7` | nice −5, `LimitMEMLOCK=infinity` | `-t 8`, `--mlock`, `--cache-prompt`, `--parallel 1` |
| Serviço Kokoro (ONNX) | `8-10` | definida no serviço | modelo quente; endpoint `/v1/audio/speech` |
| Piper (fallback) | `8-10` via `taskset` no `tts.py` | — | um processo por frase |
| Orquestrador Python | `11` | nice −2 | rede, SQLite, busca, fila, gatilhos |
| `aplay` | herda `11` | — | saída ALSA local |

O kernel usa `isolcpus=0-10 nohz_full=0-10 rcu_nocbs=0-10`. O núcleo 11 fica
fora do isolamento para receber IRQs, SSH e I/O. O AGENTS.md menciona
`isolcpus=0-11`, mas também exige o 11 como CPU de serviço; as duas coisas são
incompatíveis. A escolha está documentada em `boot/cmdline.txt`, com a
variante literal comentada para quem quiser reproduzi-la.

**Hyper-threads 12–23** não são usadas para trabalho de tempo real. O
governador é `performance` em todos os CPUs online, inclusive nos irmãos, para
evitar domínios de frequência assimétricos; o script `init_cpu_and_mounts.sh`
aplica isso no boot e também ajusta THP para `madvise`.

## 3. Discos e imutabilidade

```
SATA 250 GB (GPT)
├── p1  bios_grub   1 MiB      (GRUB BIOS)
├── p2  ESP         512 MiB    (FAT32, GRUB UEFI removível)
├── p3  /boot       1 GiB      ext4 ro
├── p4  /           SquashFS   ro (initramfs monta via root=PARTUUID)
└── p5  /models     resto      ext4 rw, noatime, nosuid, nodev
NVMe
└── p1  /memoria    disco      ext4 rw, noatime, nodiratime, nosuid, nodev, noexec
```

O `fstab` da imagem usa `PARTLABEL=boot/models/memoria`, não UUID: o mesmo
SquashFS serve para qualquer máquina, e o instalador grava os nomes das
partições. O `grub.cfg` gerado no disco usa o **PARTUUID** da partição raiz:
SquashFS não tem UUID de filesystem, e o PARTUUID não muda ao regravar a
imagem.

Como `/etc` é somente leitura:

- `/var` é tmpfs e o journald é `Storage=volatile` (`journalctl -b`);
- logs da aplicação vão para `/memoria/log`;
- chaves de host SSH e `authorized_keys` ficam em `/memoria/etc/ssh`
  (`assistente-hostkeys.service` roda antes de `ssh.service`);
- `/etc/machine-id` é gravado vazio; o systemd usa id transitório.

O passo a passo de instalação (Debian existente e pendrive imutável) está em
[INSTALACAO.md](./INSTALACAO.md).

- O SquashFS é gerado por `build/build_squashfs.sh`; o overlay contém units
  systemd e `/etc` (ALSA/SSH/sysctl). Nenhum dado de runtime entra na imagem.
- `/models` é rw apenas para a troca atômica do `.gguf` e atualização do
  `llama-server`; os modelos são `root:root 0644`, o binário `0755`.
- `/memoria` é `noexec`: só dados. O SQLite usa WAL; `noatime` evita escrita de
  inode a cada leitura de áudio.
- Swap é desabilitado: 16 GB DDR3 para um 3B Q4 com `--mlock` são suficientes;
  swap no NVMe introduziria latência imprevisível.

## 4. Fila de requisições

`queueing.FilaRequisicoes` tem **um worker** e uma fila limitada
(`servidor.max_fila`, 8 por padrão). Isso:

- impede que dois terminais disputem os núcleos 8–10 e a janela do llama.cpp;
- transforma concorrência em espera FIFO previsível;
- devolve HTTP 503 imediato quando a fila está cheia, em vez de acumular
  latência invisível.

O worker nunca morre: exceções viram evento `error` e o próximo trabalho
continua.

## 5. Pipeline de um turno

`pipeline.PipelineAssistente.processar`:

1. **Regras instantâneas** (`_resposta_instantanea`): saudação, “que horas”,
   “que dia é hoje”, agradecimento. Custo ~0 ms, sem LLM. É o caminho do “Oi”.
2. **Comandos de memória** (`memory.detectar_comando`): guardar, lembrar,
   esquecer. Confirmação falada curta, sem LLM.
3. **Cache de respostas** (`cache.ResponseCache`): chave = pergunta
   normalizada + assinatura do modelo/prompt. TTL longo para conhecimento
   estável, curto para dados temporais.
4. **Decisão de espera**: busca web (`websearch.precisa_busca`), modo
   reasoning (`reasoning.modo`), pergunta longa. Só então a thread de gatilhos
   é iniciada.
5. **Contexto**: fatos relevantes (FTS5), clima (se a pergunta for sobre
   clima), trechos de busca (no máximo 3 e ~1200 caracteres).
6. **Streaming**: `llm_client.ClienteLlama` entrega deltas SSE;
   `text_utils.FiltroThink` remove `<think>…</think>` (inclusive partido entre
   chunks); `SegmentadorFrases` emite frases; cada frase vai para a fila do
   TTS.
7. **TTS/áudio**: `CanalDeVoz` sintetiza em uma thread própria e entrega ao
   `DespachanteAudio` (ALSA local e/ou URL de rede).
8. **Persistência**: conversa, cache, métricas; evento `done` com latências.

### Concorrência por turno

```
HTTP thread ──> FilaRequisicoes (1 worker) ──> pipeline
                                                ├── thread gatilhos (curta)
                                                ├── thread TTS (fila 4)
                                                └── fila ALSA (fila 8)
```

As filas são *bounded*: se o cliente for lento ou o TTS travar, o pipeline
sofre backpressure em vez de crescer memória sem limite. O `done` só é emitido
depois que a thread de TTS terminou de publicar todos os áudios.

## 6. Gatilhos contextuais

`triggers.MotorGatilhos` só é consultado quando há espera real:

- `busca_web` verdadeira, `reasoning` ligado ou pergunta longa;
- `espera_min_s` (0,35 s) já passou;
- cooldown global e cooldown por categoria respeitados;
- máximo de `gatilhos.max_por_resposta` frases.

Prioridade: data comemorativa → clima (cache-only) → hora do dia → espera
genérica. O rodízio grava cada frase usada em `gatilhos_uso` e evita repetir as
últimas N (`sem_repeticao`).

Consequências de projeto:

- A thread de gatilhos **nunca faz HTTP**: clima só é usado se já houver cache
  válido; senão a categoria é pulada. Isso evita um gatilho que chega depois
  da resposta.
- A primeira frase real do LLM acorda `primeira_frase` e interrompe a thread.
- Se o cliente pediu `audio: none`, não há gatilhos (não faria sentido falar).

## 7. Memória

`db.py` + `memory.py` + `cache.py`:

- uma conexão SQLite por thread, `WAL`, `busy_timeout=5000`,
  `foreign_keys=ON`;
- FTS5 com `unicode61 remove_diacritics 2`; a busca tokeniza a pergunta,
  remove stopwords e usa prefixos (`senha* OR wifi*`), ordenando por `bm25`;
- fatos são injetados no prompt apenas quando a busca retorna algo;
- `gatilhos_uso`, `conversas`, `mensagens`, `metricas` e `audios` completam o
  estado;
- `db/schema.sql` é idempotente; a flag `schema_meta.fts_rebuild` evita
  reconstruir o índice a cada boot.

O cache de TTS fica em `/memoria/audio/<2 primeiros>/<hash>.wav`, com linha em
`audios` (engine, voz, duração, RTF, bytes). A poda remove por idade e por
tamanho total.

## 8. Busca web

`websearch.WebSearch`:

- provedor preferido: **SearXNG** local (`format=json`), estável e sem
  scraping;
- fallback: **DuckDuckGo HTML**, com parser `html.parser` tolerante;
- timeout curto, no máximo 5 resultados, deduplicação por URL;
- formatação para o prompt com título, domínio e trecho, respeitando o
  orçamento de caracteres;
- qualquer falha retorna lista vazia: a resposta continua, com aviso.

A busca roda na thread do worker (núcleo 11) e é a principal fonte de espera
real; é por isso que os gatilhos existem. O clima tem caminho próprio: cache
local do Open-Meteo, sem busca.

## 9. TTS

Contrato de motor (`tts.engines.<nome>`):

```json
{
  "enabled": true,
  "modo": "http",              // ou "command"
  "url": "http://127.0.0.1:8010/v1/audio/speech",
  "model": "kokoro",
  "voice": "pf_dora",
  "timeout_s": 30,
  "payload_extra": {"lang_code": "p", "speed": 1.0}
}
```

- **http**: `POST` JSON `{"model","input","voice","response_format":"wav"}`;
  resposta WAV. É o modo do Kokoro, que precisa de um serviço ONNX persistente
  (ONNX Runtime não é instalável via stdlib). O serviço deve rodar preso aos
  núcleos 8–10 por systemd; há um modelo de unit em
  [`deploy/systemd/assistente-tts.service.example`](../deploy/systemd/assistente-tts.service.example).
- **command**: executa um binário com placeholders `{text_file}`, `{out_wav}`,
  `{voice}`, `{lang}`, `{sample_rate}`, `{model}`; `input` pode ser `file` ou
  `stdin`. É o modo do Piper.
- `rtf_max`: RTF = tempo de síntese / duração do áudio. Se o primário passar
  do limite, o fallback é tentado; se nenhum atender, usa o de menor RTF.
- Cache por hash de texto + motor + voz + assinatura da configuração. Trocar
  `--model` do Piper ou a URL do Kokoro invalida naturalmente.

O motor `silencio` (`scripts/tts_silencio.py`) gera WAV de silêncio e existe
somente para bancada: exercita fila, cache, rede e latência sem Kokoro/Piper.

## 10. Áudio local e rede

`audio.py`:

- `FilaAudioLocal`: uma thread, fila limitada, `aplay -q -D <device>`, geração
  monotônica para *barge-in* (interrompe a fala anterior ao começar um turno).
- `DespachanteAudio`: escolhe `local`, `network`, `both` ou `none` por
  requisição. No modo rede, publica o WAV em `/memoria/audio/turnos/<turno>/`
  via hardlink (ou cópia) e devolve `/v1/audio/<turno>/<seq>.wav`.
- O servidor mantém os turnos por `servidor.retencao_turnos_s` (1 h) e valida
  ids/nomes com regex para impedir path traversal.

Não há PulseAudio/PipeWire. `deploy/etc/asound.conf` define um `dmix` leve
para misturar o assistente com outros sons da placa.

## 11. Protocolo HTTP

`server.py` usa `ThreadingHTTPServer` e NDJSON:

```
POST /v1/ask
{"text":"...", "audio":"network", "terminal":"sala", "conversation_id":""}

{"event":"start","id":"...","conversation_id":"...","audio":"network"}
{"event":"meta","cached":false,"search":true,...}
{"event":"search","results":3,"ms":812}
{"event":"sentence","index":0,"text":"...","trigger":false}
{"event":"audio","seq":0,"index":0,"url":"/v1/audio/.../0000.wav","duration_ms":1485}
{"event":"done","total_ms":2400,...}
```

- `ping` a cada 5 s mantém conexões vivas durante buscas longas.
- O cliente pode cancelar fechando a conexão; o pipeline vê
  `trabalho.cancelado` e para entre tokens.
- Token bearer opcional (`servidor.token`); `/v1/health` fica aberto para
  monitoração local.
- `/v1/say` sintetiza texto direto (sem LLM/cache de resposta), útil para
  campainhas e avisos.
- `/v1/facts` permite inspecionar/adicionar/remover memória por HTTP.

## 12. Módulos e por que existem

| Módulo | Responsabilidade | Decisão |
|---|---|---|
| `config.py` | carregar config e JSONs | rebase por `ASSISTENTE_MEMORIA` para bancada; recarga por mtime |
| `logging_setup.py` | stderr + arquivo rotativo | journald + NVMe; degrada se não gravável |
| `db.py` | conexão WAL/FTS5 por thread | SQLite não é thread-safe; uma conexão/thread evita locks |
| `cache.py` | respostas com TTL | chave inclui modelo/prompt; dados temporais curtos |
| `memory.py` | fatos e comandos | FTS5 sem acento; injeção pontual no prompt |
| `weather.py` | Open-Meteo | cache em arquivo + fallback stale; sem rede em gatilhos |
| `triggers.py` | frases de espera | cooldown/rodízio em SQLite; data > clima > hora > genérico |
| `text_utils.py` | limpeza PT-BR, `<think>`, frases | funções puras, testáveis; sem dependências |
| `llm_client.py` | SSE do llama.cpp | `http.client` para timeout de leitura real |
| `tts.py` | Kokoro/Piper, cache, RTF | HTTP para modelo quente; comando para binário nativo |
| `audio.py` | ALSA/rede | fila ordenada; barge-in por geração |
| `queueing.py` | FIFO de turnos | um worker; 503 quando cheio |
| `pipeline.py` | orquestração | regras → cache → busca → LLM → TTS |
| `server.py` | HTTP NDJSON | simples de testar com curl; áudio por URL |
| `app.py` | composição | um lugar para montar dependências |
| `main.py` | CLI | serve/ask/initdb/doctor/facts/cache |

## 13. Falhas e degradação

| Falha | Comportamento |
|---|---|
| llama.cpp fora | erro falado/texto “não consegui concluir”; health `degraded` |
| Busca web lenta/fora | segue sem trechos; gatilho cobre a espera |
| Open-Meteo fora | usa cache stale; se não houver, pergunta segue sem clima |
| Kokoro fora/lento | Piper assume; se ambos falharem, resposta só texto + warning |
| ALSA indisponível | áudio local desabilitado; modo rede continua |
| SQLite corrompido | `doctor` mostra `quick_check`; `initdb` reaplica schema |
| Fila cheia | HTTP 503 imediato com `retry_after_s` |
| Cliente desconecta | `cancelado` interrompe o stream e o TTS |

## 14. Segurança

- SSH: **obrigatório e somente chave** (`PasswordAuthentication no`,
  `PermitRootLogin no`, `AllowUsers assistente`). Sudo é restrito a
  `swap_gguf.sh`. Host keys e `authorized_keys` ficam em `/memoria/etc/ssh`,
  fora da raiz imutável; `assistente-hostkeys.service` roda antes do
  `ssh.service` (drop-in `ssh.service.d/10-assistente.conf`).
- Build da mídia: o workflow `.github/workflows/instalador.yml` constrói,
  valida e publica a imagem `.img` no GitHub Actions. A chave pública vem da
  variável `SSH_PUBLIC_KEY` (ou do input do workflow) e é embutida no
  instalador; sem ela o build falha.
- Serviço systemd: usuário sem privilégios, `ProtectSystem=strict`,
  `NoNewPrivileges`, escrita apenas em `/memoria`, acesso a `/dev/snd`.
- `/models` e `/memoria`: `nosuid,nodev`; `/memoria` também `noexec`.
- Servidor HTTP: token opcional, limite de corpo, validação de caminho de
  áudio, fila limitada. Em rede doméstica confiável, token vazio é aceitável;
  fora dela, defina `servidor.token`.
- Prompt: o sistema instrui o modelo a não revelar instruções; a memória é
  local e nunca sai da máquina, exceto pelos termos enviados à busca web sob
  demanda.

## 15. Limites conhecidos / evolução

- Não há STT/wake word neste repositório: o terminal envia texto; a captura de
  voz pode ser adicionada no cliente (Vosk/Whisper.cpp) mantendo o protocolo.
- O serviço Kokoro não é implementado aqui (é ONNX nativo); o contrato HTTP
  está definido. Use um servidor compatível ou adapte `tts.py`.
- A busca DDG depende do HTML público; SearXNG local é o caminho recomendado.
- Métricas atuais cobrem fila/total e latências de primeiro token/frase/áudio;
  dashboards podem ler `metricas` ou `/v1/stats`.
- Migrações de schema devem atualizar `schema_meta.versao` e ser aplicadas em
  `db.py`; nunca edite o banco de produção à mão.
