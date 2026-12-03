# Áudio local (ALSA) e rede (terminais)

O assistente suporta quatro modos por requisição:

| Modo | Onde toca | Uso |
|---|---|---|
| `local` | placa ALSA da máquina do assistente | sala/casa, terminal sem alto-falante |
| `network` | terminal que fez a pergunta | celular/notebook/Raspberry Pi na rede |
| `both` | os dois | depuração/eventos |
| `none` | não sintetiza | bancada, testes de texto |

O modo padrão vem de `audio.modo_padrao`; o cliente pode sobrescrever no
`POST /v1/ask` com `"audio": "network"`.

## ALSA local

- Sem PulseAudio/PipeWire: `aplay -q -D <audio.alsa_device> <arquivo.wav>`.
- `FilaAudioLocal` mantém uma fila ordenada e uma thread; frases nunca se
  encavalam.
- `audio.barge_in=true`: ao começar um novo turno, a fala anterior é
  interrompida e a fila drenada (geração monotônica).
- `deploy/etc/asound.conf` define `dmix` para misturar com outros sons.
- Teste: `./scripts/check_audio.sh` (tom 440 Hz) ou
  `speaker-test -D default -t sine -l 1`.

Se a placa não for `card 0`, ajuste `deploy/etc/asound.conf` e/ou
`audio.alsa_device` (`plughw:1,0`, `default`, etc.).

## Rede

O servidor publica cada frase como WAV em
`/memoria/audio/turnos/<turno>/<seq>.wav` e devolve uma URL relativa. O cliente
baixa com o mesmo token e toca localmente.

### Endpoints

```
POST /v1/ask      -> application/x-ndjson
POST /v1/say      -> JSON (síntese direta)
GET  /v1/audio/<turno>/<seq>.wav
GET  /v1/health
GET  /v1/stats
GET/POST/DELETE /v1/facts[/<id>]
```

### Exemplo com curl

```bash
curl -sN -X POST http://casa.local:8787/v1/ask \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer SEU_TOKEN' \
  -d '{"text":"qual a previsão do tempo?","audio":"network","terminal":"sala"}'
```

Eventos (uma linha JSON cada):

```json
{"event":"start","id":"c990...","conversation_id":"c990...","audio":"network"}
{"event":"meta","cached":false,"search":true,"reasoning":false}
{"event":"search","results":3,"ms":812}
{"event":"sentence","index":0,"text":"Vai chover à tarde.","trigger":false}
{"event":"audio","seq":0,"index":0,"engine":"kokoro","duration_ms":1485,"cached":false,"rtf":0.31,"url":"/v1/audio/c990.../0000.wav","local":false}
{"event":"done","total_ms":2400,"sentences":2,"audios":2,"cached":false}
```

Baixe e toque:

```bash
curl -s -H 'Authorization: Bearer SEU_TOKEN' \
  -o /tmp/fala.wav \
  http://casa.local:8787/v1/audio/c990.../0000.wav
aplay -q /tmp/fala.wav
```

### Token

Defina `servidor.token` em `/memoria/config/config.json` e reinicie
`assistente.service`. O cliente usa `Authorization: Bearer ...` ou
`X-Auth-Token`. `/v1/health` fica aberto para monitoração local; os demais
endpoints exigem token quando ele está definido. Em rede doméstica confiável,
token vazio é aceitável; fora dela, não.

### Retenção

- `servidor.retencao_turnos_s` (padrão 3600): após isso, o diretório do turno
  é apagado; URLs antigas retornam 404.
- `servidor.max_audio_mb_por_turno` (64): evita que uma resposta enorme encha
  o NVMe.
- O cache global de TTS (`/memoria/audio/<hash>.wav`) é separado e sobrevive
  ao turno; a poda é por idade/tamanho (`cache.ttl_audios_dias`,
  `cache.audios_max_mb`).

### Cliente pronto

`terminals/cliente_terminal.py` implementa o protocolo com stdlib e `aplay`:

```bash
python3 terminals/cliente_terminal.py --server http://casa.local:8787 \
  --audio network
```

Ele imprime as frases, baixa os WAVs em ordem e toca. `--save-dir` mantém os
arquivos; `--no-play` só baixa; `--audio local` deixa o servidor tocar.

## Por que NDJSON e não WebSocket?

- Um `curl`/`nc` consegue depurar sem handshake;
- o streaming de texto e a lista de áudios são sequenciais e simples;
- o servidor pode emitir `ping` a cada 5 s para manter conexões vivas;
- o cliente cancela fechando a conexão (o pipeline vê `cancelado` e para).

## Firewall

Exponha apenas a porta do orquestrador (8787) na LAN; llama.cpp (8080),
SearXNG (8888) e Kokoro (8010) devem escutar em `127.0.0.1`. Exemplo
`nftables`/`ufw`:

```bash
sudo ufw allow from 192.168.0.0/24 to any port 8787 proto tcp
sudo ufw deny 8080/tcp
sudo ufw deny 8010/tcp
sudo ufw deny 8888/tcp
```
