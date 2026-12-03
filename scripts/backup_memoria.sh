#!/usr/bin/env bash
# =============================================================================
# backup_memoria.sh - snapshot consistente do SQLite + JSONs editáveis.
#
# Roda a quente, com WAL ativo, usando sqlite3.Connection.backup (stdlib).
# Uso:
#   ./backup_memoria.sh [destino]
#   sudo ./backup_memoria.sh /memoria/backup
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

MEMORIA="${ASSISTENTE_MEMORIA:-/memoria}"
DESTINO="${1:-$MEMORIA/backup}"
STAMP="$(date +%Y%m%d-%H%M%S)"

mkdir -p "$DESTINO"

python3 - "$MEMORIA" "$DESTINO" "$STAMP" <<'PY'
import json
import shutil
import sqlite3
import sys
from pathlib import Path

memoria, destino, stamp = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
origem = memoria / "db" / "memoria.db"
if not origem.is_file():
    print("ERRO: banco não existe em %s" % origem, file=sys.stderr)
    raise SystemExit(1)

alvo = destino / ("memoria-%s.db" % stamp)
with sqlite3.connect(str(origem)) as con:
    with sqlite3.connect(str(alvo)) as saida:
        con.backup(saida)
print("banco: %s" % alvo)

cfg_destino = destino / ("config-%s" % stamp)
cfg_destino.mkdir(parents=True, exist_ok=True)
copiados = 0
for arquivo in sorted((memoria / "config").glob("*.json")):
    shutil.copy2(str(arquivo), str(cfg_destino / arquivo.name))
    copiados += 1
print("configs: %s (%d arquivo(s))" % (cfg_destino, copiados))
print(json.dumps({"db": str(alvo), "config": str(cfg_destino), "stamp": stamp}, ensure_ascii=False))
PY

echo "backup concluído em $DESTINO"
