# /memoria - partição NVMe (ext4, rw, noatime, nosuid, nodev, noexec)

Estado persistente do assistente. O root do sistema é SquashFS somente
leitura; **tudo** que muda entre boots vive aqui. Esta pasta do repositório é
documentação/placeholder; o conteúdo real não entra no Git.

## Layout

```
/memoria/
├── db/
│   ├── memoria.db          # SQLite WAL + FTS5
│   ├── memoria.db-wal
│   └── memoria.db-shm
├── config/
│   ├── config.json         # cópia editável de config/config.json
│   ├── frases.json         # gatilhos (editável a quente)
│   └── datas.json          # datas comemorativas (editável a quente)
├── etc/
│   └── ssh/
│       ├── ssh_host_ed25519_key       # host key (root 0600)
│       └── authorized_keys/assistente # chaves públicas (root 0644)
├── audio/
│   ├── ab/abcdef....wav    # cache de TTS por hash
│   └── turnos/<id>/0000.wav # áudios servidos por HTTP (retenção curta)
├── cache/
│   └── clima.json          # Open-Meteo com TTL
├── log/
│   ├── assistente.log
│   └── llama.ultimo.err
└── tmp/                    # arquivos temporários de TTS/síntese
```

## Permissões

```
/memoria                  root:root       0755
/memoria/{db,audio,cache,log,tmp,config}  assistente:assistente 0750
config/*.json             assistente:assistente 0640
/memoria/etc/ssh          root:root       0755 (chaves 0600; authorized_keys 0644)
```

O script `scripts/init_cpu_and_mounts.sh` cria a árvore e copia os JSON
padrão **apenas se não existirem**; ele nunca sobrescreve uma edição sua.

## Banco

- `PRAGMA journal_mode=WAL`, `synchronous=NORMAL`; leitores (HTTP/status) não
  bloqueiam o escritor.
- FTS5 com `unicode61 remove_diacritics 2` para buscar fatos sem acento.
- O schema é idempotente e aplicado no boot por `assistente.main initdb`.
- Cache de respostas tem TTL (`estavel` 7 dias, `temporal` 30 min por padrão).
- Áudios de TTS são cacheados por hash de texto+motor+voz e podados por
  idade/tamanho.

## Backup (uma linha, sem pip)

```bash
python3 - <<'PY'
import datetime, pathlib, sqlite3
destino_dir = pathlib.Path('/memoria/backup')
destino_dir.mkdir(parents=True, exist_ok=True)
alvo = destino_dir / ('memoria-%s.db' % datetime.date.today().isoformat())
origem = sqlite3.connect('/memoria/db/memoria.db')
destino = sqlite3.connect(str(alvo))
origem.backup(destino)
print(alvo)
PY
```

Depois copie `/memoria/config/*.json` junto. O backup pode ser feito a quente
com o WAL ativo; o método `backup()` do sqlite3 produz um snapshot coerente.

## Por que `noatime`?

`relatime` ainda grava inode ao ler. Com áudios e banco sendo lidos o tempo
todo, `noatime` reduz escrita e desgaste do NVMe. O mount também usa
`noexec,nosuid,nodev`: é dado, não código.
