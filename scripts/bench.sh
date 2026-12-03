#!/usr/bin/env bash
# =============================================================================
# bench.sh - mede latência fim-a-fim do orquestrador via /v1/ask.
#
# Mede (por requisição): meta, primeiro token SSE (se habilitado), primeira
# frase, primeiro áudio e fim. Usa apenas stdlib Python.
#
# Uso:
#   ./bench.sh "Qual é a capital da França?"
#   ./bench.sh --url http://casa.local:8787 --token SEU_TOKEN \
#              --audio local --repeat 3 "Oi"
# =============================================================================
set -euo pipefail
IFS=$'\n\t'

URL="${ASSISTENTE_URL:-http://127.0.0.1:8787}"
TOKEN="${ASSISTENTE_TOKEN:-}"
AUDIO="${ASSISTENTE_AUDIO:-none}"
REPEAT=1
JSON=0
PERGUNTA=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --url)    URL="$2"; shift 2 ;;
        --token)  TOKEN="$2"; shift 2 ;;
        --audio)  AUDIO="$2"; shift 2 ;;
        --repeat) REPEAT="$2"; shift 2 ;;
        --json)   JSON=1; shift ;;
        -h|--help)
            sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'
            exit 0 ;;
        --) shift; PERGUNTA="$*"; break ;;
        -*) echo "argumento desconhecido: $1" >&2; exit 2 ;;
        *)  PERGUNTA="$1"; shift ;;
    esac
done
PERGUNTA="${PERGUNTA:-Qual é a capital do Brasil?}"

[[ "$REPEAT" =~ ^[0-9]+$ ]] || { echo "--repeat deve ser inteiro" >&2; exit 2; }

exec python3 - "$URL" "$TOKEN" "$AUDIO" "$REPEAT" "$JSON" "$PERGUNTA" <<'PY'
import json
import statistics
import sys
import time
import urllib.error
import urllib.request

url, token, audio, repeticoes, como_json, pergunta = sys.argv[1:7]
repeticoes = int(repeticoes)
como_json = bool(int(como_json))
url = url.rstrip("/")

def requisicao():
    corpo = json.dumps({
        "text": pergunta,
        "audio": audio,
        "terminal": "bench",
        "stream_tokens": False,
    }).encode("utf-8")
    cabecalhos = {"Content-Type": "application/json", "Accept": "application/x-ndjson"}
    if token:
        cabecalhos["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url + "/v1/ask", data=corpo, headers=cabecalhos, method="POST")
    marcas = {}
    eventos = 0
    erros = []
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            for linha in resp:
                linha = linha.strip()
                if not linha:
                    continue
                try:
                    ev = json.loads(linha)
                except json.JSONDecodeError:
                    erros.append("linha NDJSON inválida: %r" % linha[:120])
                    continue
                eventos += 1
                agora = round((time.monotonic() - t0) * 1000, 1)
                tipo = ev.get("event", "?")
                marcas.setdefault(tipo, agora)
                if not como_json:
                    extra = ""
                    if tipo == "sentence":
                        extra = " #%s %s" % (ev.get("index"), (ev.get("text") or "")[:70])
                    elif tipo == "audio":
                        extra = " seq=%s" % ev.get("seq")
                    elif tipo == "error":
                        extra = " " + str(ev.get("message"))[:120]
                    print("  %8.1fms  %-9s%s" % (agora, tipo, extra))
    except urllib.error.HTTPError as exc:
        corpo_erro = exc.read().decode("utf-8", "replace")[:300]
        return {"erro": "HTTP %s: %s" % (exc.code, corpo_erro), "marcas": marcas}
    except Exception as exc:  # noqa: BLE001 - bench precisa reportar qualquer falha
        return {"erro": "%s: %s" % (type(exc).__name__, exc), "marcas": marcas}
    total = round((time.monotonic() - t0) * 1000, 1)
    if "done" not in marcas:
        erros.append("stream terminou sem evento done")
    return {"marcas": marcas, "total": total, "eventos": eventos, "erros": erros}

resultados = []
if not como_json:
    print("Pergunta: %r | url=%s | audio=%s | repetições=%d" % (pergunta, url, audio, repeticoes))
for i in range(repeticoes):
    if not como_json:
        print("\n--- execução %d/%d ---" % (i + 1, repeticoes))
    r = requisicao()
    resultados.append(r)
    if r.get("erro") and not como_json:
        print("  FALHA: %s" % r["erro"])

def valor(r, chave):
    return r.get("marcas", {}).get(chave)

def resumo(campo):
    vals = [valor(r, campo) for r in resultados if valor(r, campo) is not None]
    if not vals:
        return None
    return {
        "n": len(vals),
        "min": min(vals),
        "mediana": statistics.median(vals),
        "max": max(vals),
    }

campos = ["meta", "primeiro_token", "sentence", "audio", "done"]
resumos = {c: resumo(c) for c in campos}
totais = [r["total"] for r in resultados if "total" in r and not r.get("erro")]

if como_json:
    print(json.dumps({
        "pergunta": pergunta,
        "url": url,
        "audio": audio,
        "execucoes": resultados,
        "resumo_ms": resumos,
        "total_ms": totais,
    }, ensure_ascii=False, indent=2))
else:
    print("\n=== resumo (ms) ===")
    rotulos = [
        ("meta", "ack/meta"),
        ("primeiro_token", "1º token"),
        ("sentence", "1ª frase"),
        ("audio", "1º áudio"),
        ("done", "fim"),
    ]
    print("%-12s %6s %10s %10s %10s" % ("etapa", "n", "min", "mediana", "max"))
    for chave, rotulo in rotulos:
        s = resumos[chave]
        if s:
            print("%-12s %6d %10.1f %10.1f %10.1f" % (rotulo, s["n"], s["min"], s["mediana"], s["max"]))
    if totais:
        print("\ntotal: n=%d min=%.1f mediana=%.1f max=%.1f" % (
            len(totais), min(totais), statistics.median(totais), max(totais)))

falhas = [r for r in resultados if r.get("erro") or r.get("erros")]
if falhas:
    sys.exit(1)
PY
