#!/usr/bin/env bash
# =============================================================================
# healthcheck.sh - verifica o assistente para monitoração/cron/systemd timer.
#
# Uso:
#   ./healthcheck.sh
#   ./healthcheck.sh --token SEU_TOKEN --url http://127.0.0.1:8787
#
# Saída: JSON do /v1/health e um resumo de /v1/stats (se houver token).
# Códigos: 0 saudável; 1 inacessível; 2 degradado (llama.cpp fora).
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

URL="${ASSISTENTE_URL:-http://127.0.0.1:8787}"
TOKEN="${ASSISTENTE_TOKEN:-}"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --url) URL="$2"; shift 2 ;;
        --token) TOKEN="$2"; shift 2 ;;
        -h|--help) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "argumento desconhecido: $1" >&2; exit 2 ;;
    esac
done

TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT

if ! curl -fsS --max-time 5 "$URL/v1/health" -o "$TMP"; then
    echo "FALHA: $URL/v1/health inacessível" >&2
    exit 1
fi

status=0
python3 - "$TMP" <<'PY' || status=$?
import json
import sys

dados = json.load(open(sys.argv[1], encoding="utf-8"))
print(json.dumps(dados, ensure_ascii=False, indent=2))
status = dados.get("status")
if status == "ok":
    print("OK: assistente saudável", file=sys.stderr)
    raise SystemExit(0)
print("DEGRADADO: status=%s" % status, file=sys.stderr)
raise SystemExit(2)
PY

if [[ -n "$TOKEN" && $status -eq 0 ]]; then
    echo "--- estatísticas ---" >&2
    curl -fsS --max-time 5 -H "Authorization: Bearer $TOKEN" "$URL/v1/stats" \
        | python3 -m json.tool | head -80
fi
exit "$status"
