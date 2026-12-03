# terminals/ - clientes da casa

O servidor roda na máquina do assistente; os terminais só precisam de Python
3.9+ e `alsa-utils` (para `aplay`). Não há pip/venv.

## Uso

```bash
# uma pergunta, áudio tocado neste terminal
python3 terminals/cliente_terminal.py \
  --server http://casa.local:8787 \
  --once "qual é a previsão do tempo?"

# modo interativo (mantém conversa)
python3 terminals/cliente_terminal.py --server http://casa.local:8787

# áudio na placa da casa (servidor), terminal só texto
python3 terminals/cliente_terminal.py --audio local --once "oi"

# salvar os WAVs para depurar
python3 terminals/cliente_terminal.py --audio network --save-dir /tmp/audios --once "leia um poema"
```

Variáveis de ambiente equivalentes: `ASSISTENTE_URL` e `ASSISTENTE_TOKEN`.

## Como funciona

- `POST /v1/ask` devolve NDJSON (um JSON por linha): `start`, `meta`,
  `sentence`, `audio`, `warning`, `ping`, `done`.
- No modo `network`, o cliente baixa cada URL `/v1/audio/<turno>/<seq>.wav` e
  toca em ordem com `aplay`. No modo `local`, quem toca é a placa do servidor.
- `--conversation` permite continuar uma conversa; sem ele, cada execução
  começa uma nova. O id aparece no evento `start` e é reutilizado no modo
  interativo.
- O cliente não faz STT: a captura de voz/wake word fica no hardware do
  terminal e pode ser adicionada depois enviando o texto reconhecido.

## Requisitos

```bash
sudo apt install python3 alsa-utils
aplay -l
```

Se o terminal for um Raspberry Pi com saída HDMI, ajuste o dispositivo ALSA
(`~/.asoundrc` ou `defaults.pcm.card`) e teste com
`speaker-test -t sine -l 1`.
