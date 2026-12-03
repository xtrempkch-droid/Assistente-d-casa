# Bancada: do zero ao áudio em 15 minutos

Objetivo: validar todo o pipeline **sem modelo real, sem Kokoro e sem placa de
som**. Depois, trocar peças uma a uma até o ambiente de produção.

## 0. Pré-requisitos

```bash
python3 -V                  # >= 3.9
python3 - <<'PY'
import sqlite3
c = sqlite3.connect(":memory:")
c.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
print("sqlite", sqlite3.sqlite_version, "FTS5 OK")
PY
which aplay taskset curl
```

Em Debian/Ubuntu: `sudo apt install python3 alsa-utils util-linux curl`.

## 1. Diretório de bancada isolado

Nunca aponte a bancada para `/memoria` de produção. `ASSISTENTE_MEMORIA`
rebaseia **todos** os caminhos (db, áudio, cache, logs, config).

```bash
cd /caminho/do/Assistente-d-casa
export ASSISTENTE_MEMORIA=/tmp/assistente-bench
mkdir -p "$ASSISTENTE_MEMORIA/config"
cp config/*.json "$ASSISTENTE_MEMORIA/config/"

python3 orchestrator/run.py initdb --config config/config.json --seed
```

Saída esperada: `fts5=true`, `integrity=ok`, `fatos=4`. O schema fica em
`/tmp/assistente-bench/db/memoria.db`.

## 2. Diagnóstico

```bash
python3 orchestrator/run.py doctor --config config/config.json
```

Em bancada sem Piper/modelo, os avisos são esperados:

- `modelo ausente` — ainda não baixamos `.gguf`;
- `TTS kokoro inacessível` — serviço ONNX não está rodando;
- `TTS piper: executável não encontrado` — fallback nativo ausente;
- `esperado CPU 11` / `nenhum CPU isolado` — a máquina de teste não é o Xeon.

Use `--strict` se quiser transformar falhas em código de saída 1.

## 3. llama.cpp falso (SSE com `<think>`)

O script `scripts/fake_llama.py` simula `/health` e
`/v1/chat/completions`, incluindo Markdown, `<think>` e valores monetários.

```bash
python3 scripts/fake_llama.py --port 18080 --delay 0
# em outro terminal:
curl -s http://127.0.0.1:18080/health
```

Crie uma config de bancada apontando para ele e para o TTS de silêncio:

```bash
python3 - <<'PY'
import json, os
c = json.load(open('config/config.json'))
c['llama']['base_url'] = 'http://127.0.0.1:18080'
c['busca_web']['habilitada'] = False
c['gatilhos']['habilitado'] = False
c['tts']['motor_primario'] = 'silencio'
c['tts']['fallback'] = 'silencio'
c['tts']['engines']['kokoro']['enabled'] = False
c['tts']['engines']['piper']['enabled'] = False
c['tts']['engines']['silencio']['enabled'] = True
c['tts']['engines']['silencio']['command'][1] = os.path.abspath('scripts/tts_silencio.py')
json.dump(c, open(os.environ['ASSISTENTE_MEMORIA'] + '/bench.json', 'w'),
          ensure_ascii=False, indent=2)
PY
```

## 4. Pergunta local (texto)

```bash
python3 orchestrator/run.py ask \
  --config /tmp/assistente-bench/bench.json --audio none \
  "Qual é a capital da França?"
```

Esperado: as frases aparecem no stdout, o `<think>` **não** aparece e o
`[turno]` mostra `frases=...`. O texto do fake inclui `**Markdown**` e
`R$ 10,00`; a limpeza PT-BR deve transformar em fala (veja os `sentence` com
`--json`).

## 5. Áudio local de teste

O motor `silencio` gera WAV de silêncio com duração proporcional ao texto; o
`aplay` toca de verdade no dispositivo `default`.

```bash
python3 orchestrator/run.py ask \
  --config /tmp/assistente-bench/bench.json --audio local \
  "Conte uma curiosidade sobre o espaço."
```

Se não houver placa de som:

```bash
./scripts/check_audio.sh --list
./scripts/check_audio.sh --device default
```

## 6. Servidor HTTP e áudio de rede

```bash
python3 orchestrator/run.py serve \
  --config /tmp/assistente-bench/bench.json \
  --host 127.0.0.1 --port 18787
```

Em outro terminal:

```bash
curl -s http://127.0.0.1:18787/v1/health | python3 -m json.tool

curl -sN -X POST http://127.0.0.1:18787/v1/ask \
  -H 'Content-Type: application/json' \
  -d '{"text":"Qual é a capital da França?","audio":"network","terminal":"bancada"}'
```

Copie o `url` do evento `audio` e baixe:

```bash
curl -s -o /tmp/turno.wav \
  http://127.0.0.1:18787/v1/audio/<id-do-turno>/0000.wav
file /tmp/turno.wav     # RIFF ... 24000 Hz
```

Cliente remoto completo:

```bash
python3 terminals/cliente_terminal.py \
  --server http://127.0.0.1:18787 --audio network --once "oi"
```

## 7. Latência ponta a ponta

```bash
./scripts/bench.sh --url http://127.0.0.1:18787 --audio none \
  --repeat 3 "Qual é a capital da França?"
```

O resumo mostra `meta`, `1º token`, `1ª frase`, `1º áudio` e `fim`. Com o fake,
tudo fica abaixo de ~50 ms; o valor real depende do `.gguf`.

## 8. Gatilhos (espera real)

Com `--delay 0.6` no fake, uma pergunta de reasoning passa de
`gatilhos.espera_min_s` (0,35 s). Ative os gatilhos na config de bancada e use
uma pergunta longa:

```bash
# edite /tmp/assistente-bench/bench.json: "gatilhos": {"habilitado": true, ...}
python3 scripts/fake_llama.py --port 18080 --delay 0.6
python3 orchestrator/run.py ask \
  --config /tmp/assistente-bench/bench.json --audio none \
  "Explique passo a passo por que o céu é azul."
```

Procure por `{"event":"sentence","trigger":true}`. O texto de gatilho é
seguido da resposta real; a primeira frase real interrompe a thread.

Para clima/data como gatilho, é preciso cache válido de clima (`clima.json`) e
uma data em `datas.json`; sem rede, o gatilho de clima é pulado por design.

## 9. Cache e memória

```bash
# mesma pergunta duas vezes: a segunda deve trazer "cached": true
python3 orchestrator/run.py ask --config /tmp/assistente-bench/bench.json --audio none "Oi, tudo bem?"
python3 orchestrator/run.py ask --config /tmp/assistente-bench/bench.json --audio none "Guarda isso: o disjuntor fica atrás da porta"
python3 orchestrator/run.py facts --config /tmp/assistente-bench/bench.json list
```

## 10. Modelo real

Baixe um GGUF 3B Q4_K_M (Llama-3.2-3B-Instruct ou Qwen 2.5/3 3B) e rode:

```bash
./scripts/start_llama_server.sh   # usa /models/ativo.gguf
# ou, em bancada:
taskset -c 0-7 /models/llama-server --model /caminho/modelo.gguf \
  --host 127.0.0.1 --port 8080 -t 8 -c 4096 --mlock --cache-prompt
```

Ajuste `llama.base_url` se a porta mudar. Meça com `bench.sh`; espere
~0,6–1,5 s para “Oi” (regra instantânea não usa LLM) e 1,5–4 s para respostas
curtas.

## 11. Testes automatizados

```bash
cd orchestrator
python3 -m unittest discover -s tests -t . -v
```

48 testes, sem rede e sem hardware. Eles cobrem o que mais quebra: filtro
`<think>` partido, números PT-BR, FTS5/WAL, TTL, gatilhos, SSE, TTS e fila
ALSA.

## 12. Problemas comuns

| Sintoma | Causa provável | Ação |
|---|---|---|
| `config.json não encontrado` | caminho errado | `--config` ou `ASSISTENTE_CONFIG` |
| `no such table: fatos_fts` | schema não aplicado | `initdb --config ...` |
| `AES`/`database is locked` | outro processo escrevendo | `fuser /memoria/db/memoria.db`; WAL já mitiga leitores |
| `aplay: main:831: audio open error` | dispositivo errado/ocupado | `check_audio.sh --list`; ajuste `audio.alsa_device` |
| `llama.cpp HTTP 500` | modelo não carregado | `journalctl -u assistente-llama -n 100` |
| `TTS timeout` | Kokoro frio/travado | teste com Piper ou `silencio`; veja RTF |
| `fila cheia` | muitos terminais | aumente `servidor.max_fila` com cautela (RAM/CPU) |
| áudio de rede 404 | turno expirou (1 h) | aumente `retencao_turnos_s` ou baixe na hora |
