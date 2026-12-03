#!/usr/bin/env python3
"""Resolve o perfil de CPU do assistente (Python puro, stdlib apenas).

O arquivo config/hardware.json descreve uma ou mais topologias. Este script
transforma o perfil escolhido em valores prontos para uso:

  * IDs logicos reais de CPU (taskset, CPUAffinity, isolcpus);
  * numero de threads do llama.cpp;
  * a linha de comando do kernel (isolcpus/nohz_full/rcu_nocbs).

Por que um resolvedor e nao valores fixos nos scripts: em CPUs com SMT os
nucleos fisicos nao sao 0..N-1 (o 2o thread de cada nucleo pode ser 12..23, mas
em outros modelos a numeracao e intercalada). O script le
/sys/devices/system/cpu/cpu*/topology e devolve um ID logico por nucleo fisico,
sempre o menor thread irmao, ordenado por (socket, core).

Quando a maquina de build tem menos nucleos que o perfil (caso do CI, que
gera a imagem para o Xeon de 12 nucleos), a deteccao e ignorada e os IDs sao
os proprios indices fisicos 0..N-1. O perfil descreve a maquina de DESTINO.

Uso:
  ./perfil_cpu.py listar
  ./perfil_cpu.py mostrar  [--perfil NOME]
  ./perfil_cpu.py shell    [--perfil NOME]     # KEY='valor' para source
  ./perfil_cpu.py cmdline  [--perfil NOME]     # parametros de kernel
  ./perfil_cpu.py detectar                     # topologia real da maquina

Sai com 2 em erro de configuracao (perfil invalido, sobreposicao de CPUs...).
"""

import argparse
import json
import os
import shlex
import sys

AQUI = os.path.dirname(os.path.abspath(__file__))
CONFIG_PADRAO = os.path.join(os.path.dirname(AQUI), "config", "hardware.json")
PERFIL_PADRAO = "xeon-e5-2673v3"
CMDLINE_FIXO = ["transparent_hugepage=madvise", "nowatchdog"]


class ErroPerfil(Exception):
    """Configuracao de perfil inconsistente."""


# -- utilidades de conjuntos de CPU ------------------------------------------


def parse_cpus(valor):
    """Converte "0-7,10" (ou int, ou lista) em lista de IDs inteiros."""
    if isinstance(valor, bool):
        raise ErroPerfil("valor de CPU invalido: %r" % (valor,))
    if isinstance(valor, int):
        if valor < 0:
            raise ErroPerfil("CPU negativa: %d" % valor)
        return [valor]
    if isinstance(valor, (list, tuple)):
        saida = []
        for item in valor:
            saida.extend(parse_cpus(item))
        return saida
    texto = str(valor).strip()
    if not texto:
        return []
    ids = []
    for parte in texto.split(","):
        parte = parte.strip()
        if not parte:
            continue
        if "-" in parte:
            inicio, fim = parte.split("-", 1)
            try:
                inicio, fim = int(inicio), int(fim)
            except ValueError:
                raise ErroPerfil("faixa de CPU invalida: %r" % parte)
            if fim < inicio:
                raise ErroPerfil("faixa de CPU invertida: %r" % parte)
            ids.extend(range(inicio, fim + 1))
        else:
            try:
                ids.append(int(parte))
            except ValueError:
                raise ErroPerfil("CPU invalida: %r" % parte)
    return ids


def formatar_cpus(ids):
    """Formata [0,1,2,3,8,9] como "0-3,8-9" (entrada aceita por taskset)."""
    ids = sorted(set(int(i) for i in ids))
    if not ids:
        return ""
    partes = []
    inicio = anterior = ids[0]
    for atual in ids[1:]:
        if atual == anterior + 1:
            anterior = atual
            continue
        partes.append(str(inicio) if inicio == anterior else "%d-%d" % (inicio, anterior))
        inicio = anterior = atual
    partes.append(str(inicio) if inicio == anterior else "%d-%d" % (inicio, anterior))
    return ",".join(partes)


# -- descoberta de topologia --------------------------------------------------


def _ler_texto(caminho, padrao=None):
    try:
        with open(caminho, encoding="utf-8") as fh:
            return fh.read().strip()
    except (OSError, UnicodeDecodeError):
        return padrao


def mapa_nucleos_fisicos(sysfs="/sys"):
    """Devolve um ID logico (menor thread irmao) por nucleo fisico.

    Ordenado por (physical_package_id, core_id) para que o indice 0 seja o
    primeiro nucleo do primeiro socket. Lista vazia quando a topologia nao
    esta disponivel (containers, kernels sem sysfs, testes).
    """
    base = os.path.join(sysfs, "devices", "system", "cpu")
    try:
        entradas = os.listdir(base)
    except OSError:
        return []
    nucleos = {}
    for nome in entradas:
        if not nome.startswith("cpu") or not nome[3:].isdigit():
            continue
        topo = os.path.join(base, nome, "topology")
        irmaos = _ler_texto(os.path.join(topo, "thread_siblings_list"))
        if irmaos is None:
            # Kernels muito antigos: cpu_core_map tem o mesmo formato.
            irmaos = _ler_texto(os.path.join(topo, "core_cpus_list"))
        if irmaos is None:
            continue
        try:
            grupo = frozenset(parse_cpus(irmaos))
        except ErroPerfil:
            continue
        if not grupo:
            continue
        pacote = _ler_texto(os.path.join(topo, "physical_package_id"), "0")
        core = _ler_texto(os.path.join(topo, "core_id"), "0")
        try:
            chave_ordem = (int(pacote), int(core))
        except ValueError:
            chave_ordem = (0, int(nome[3:]))
        nucleos[grupo] = (chave_ordem, min(grupo))
    return [logico for _, logico in sorted(nucleos.values())]


def detectar(sysfs="/sys"):
    mapa = mapa_nucleos_fisicos(sysfs)
    logicos = _ler_texto(os.path.join(sysfs, "devices", "system", "cpu", "present"), "")
    return {
        "nucleos_fisicos": len(mapa),
        "cpus_logicas_por_nucleo": mapa,
        "cpus_isoladas_no_kernel": _ler_texto(
            os.path.join(sysfs, "devices", "system", "cpu", "isolated"), ""
        ),
        "cpus_presentes": logicos,
        "sysfs": sysfs,
    }


# -- perfis -------------------------------------------------------------------


def carregar_config(caminho):
    try:
        with open(caminho, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except OSError as exc:
        raise ErroPerfil("nao foi possivel ler %s: %s" % (caminho, exc))
    except ValueError as exc:
        raise ErroPerfil("%s nao e JSON valido: %s" % (caminho, exc))
    if not isinstance(cfg, dict) or not isinstance(cfg.get("perfis"), dict):
        raise ErroPerfil("%s nao tem a chave 'perfis'" % caminho)
    return cfg


def gerar_perfil_auto(nucleos):
    """Layout proporcional: 1 nucleo para o SO, ate 3 para TTS, resto llama.cpp.

    Com 12 nucleos reproduz o AGENTS.md (8/3/1); com 8 da 5/2/1; com 16, 12/3/1.
    """
    if nucleos < 3:
        raise ErroPerfil(
            "layout automatico precisa de >= 3 nucleos fisicos (recebi %d). "
            "Se esta maquina e apenas a de BUILD (CI, notebook), o alvo tem "
            "outro tamanho: use auto:N com os nucleos fisicos da maquina de "
            "DESTINO (ex.: auto:12 para o Xeon E5-2673 v3), ou escolha um "
            "perfil de config/hardware.json. Veja: perfil_cpu.py listar"
            % nucleos
        )
    tts = min(3, max(1, nucleos // 4))
    llama = nucleos - tts - 1
    return {
        "nome_amigavel": "Auto (%d nucleos fisicos)" % nucleos,
        "descricao": "Gerado por deteccao automatica: %d llama.cpp, %d TTS, 1 SO."
        % (llama, tts),
        "nucleos_fisicos": nucleos,
        "llama": {"cpus": "0-%d" % (llama - 1), "threads": llama},
        "tts": {"cpus": "%d-%d" % (llama, llama + tts - 1)},
        "orquestrador": {"cpus": str(nucleos - 1)},
        "governador": "performance",
        "modelo_recomendado": "ajuste ao numero de nucleos",
        "_auto": True,
    }


def _validar(perfil, nome):
    try:
        n = int(perfil["nucleos_fisicos"])
    except (KeyError, TypeError, ValueError):
        raise ErroPerfil("perfil %r sem 'nucleos_fisicos' inteiro" % nome)
    if n < 1:
        raise ErroPerfil("perfil %r com nucleos_fisicos < 1" % nome)
    for chave in ("llama", "tts", "orquestrador"):
        if not isinstance(perfil.get(chave), dict):
            raise ErroPerfil("perfil %r sem o bloco %r" % (nome, chave))
    grupos = {}
    for chave in ("llama", "tts", "orquestrador"):
        try:
            ids = parse_cpus(perfil[chave].get("cpus", ""))
        except ErroPerfil as exc:
            raise ErroPerfil("perfil %r / %s: %s" % (nome, chave, exc))
        if not ids:
            raise ErroPerfil("perfil %r / %s sem CPUs" % (nome, chave))
        fora = [i for i in ids if i < 0 or i >= n]
        if fora:
            raise ErroPerfil(
                "perfil %r / %s usa nucleo %d, mas o perfil declara %d nucleos"
                % (nome, chave, fora[0], n)
            )
        grupos[chave] = ids
    for a, b in (("llama", "tts"), ("llama", "orquestrador"), ("tts", "orquestrador")):
        repetidos = set(grupos[a]) & set(grupos[b])
        if repetidos:
            raise ErroPerfil(
                "perfil %r: nucleos %s em %s e %s ao mesmo tempo"
                % (nome, formatar_cpus(repetidos), a, b)
            )
    return n, grupos


def resolver(cfg, nome=None, sysfs="/sys"):
    nome = (nome or cfg.get("perfil_ativo") or PERFIL_PADRAO).strip()
    mapa = mapa_nucleos_fisicos(sysfs)
    avisos = []
    # Só é seguro usar os IDs lógicos desta máquina quando ela é a própria
    # máquina de destino. Em build cruzado (CI, notebook) vale o layout
    # canônico: núcleo físico i -> CPU lógica i.
    usar_sysfs = True

    if nome == "auto" or nome.startswith("auto:"):
        # "auto"  -> usa a topologia DESTA maquina (build na propria maquina
        #            de destino, ou bancada).
        # "auto:N" -> declara o numero de nucleos fisicos do DESTINO. E o modo
        #            do CI/notebook, onde a maquina de build e menor que o alvo.
        if ":" in nome:
            _, _, texto = nome.partition(":")
            try:
                nucleos = int(texto.strip())
            except ValueError:
                raise ErroPerfil(
                    "%r invalido: use auto (detecta nesta maquina) ou "
                    "auto:N (N = nucleos fisicos do DESTINO, ex.: auto:12)"
                    % nome
                )
            perfil = gerar_perfil_auto(nucleos)
            nome = "auto-%dc" % nucleos
            if not mapa or len(mapa) != nucleos:
                usar_sysfs = False
                if mapa:
                    avisos.append(
                        "declarado auto:%d, mas esta maquina tem %d nucleos "
                        "fisicos: gerando para o alvo, com IDs canonicos"
                        % (nucleos, len(mapa))
                    )
                else:
                    avisos.append(
                        "auto:%d sem topologia local: usando IDs canonicos"
                        % nucleos
                    )
        else:
            if not mapa:
                raise ErroPerfil(
                    "perfil 'auto' precisa da topologia em %s, que nao foi "
                    "encontrada. Declare o alvo: auto:N (ex.: auto:12)" % sysfs
                )
            perfil = gerar_perfil_auto(len(mapa))
            avisos.append(
                "'auto' usou os %d nucleos fisicos DESTA maquina. Se ela e "
                "apenas a de build, use auto:N com o tamanho do alvo" % len(mapa)
            )
            nome = "auto-%dc" % len(mapa)
    else:
        perfis = cfg["perfis"]
        if nome not in perfis:
            disponiveis = ", ".join(sorted(perfis))
            raise ErroPerfil(
                "perfil %r nao existe em hardware.json (disponiveis: %s, "
                "auto, auto:N)" % (nome, disponiveis)
            )
        perfil = perfis[nome]

    n, grupos = _validar(perfil, nome)

    if usar_sysfs and mapa and len(mapa) >= n:
        origem = "sysfs"
        mapa_uso = mapa[:n]
        ids = {chave: [mapa_uso[i] for i in valores] for chave, valores in grupos.items()}
    else:
        origem = "indices"
        ids = grupos
        if mapa:
            avisos.append(
                "topologia local tem %d nucleos, perfil %r pede %d: usando indices "
                "fisicos como IDs logicos" % (len(mapa), nome, n)
            )
        else:
            avisos.append("topologia nao detectada em %s: usando indices fisicos" % sysfs)

    isolados = sorted(set(ids["llama"]) | set(ids["tts"]))
    threads = int(perfil["llama"].get("threads") or len(ids["llama"]))
    if threads < 1:
        raise ErroPerfil("perfil %r com threads_llama < 1" % nome)

    return {
        "perfil": nome,
        "nome_amigavel": perfil.get("nome_amigavel", nome),
        "descricao": perfil.get("descricao", ""),
        "nucleos_fisicos": n,
        "deteccao": origem,
        "cpus_llama": formatar_cpus(ids["llama"]),
        "cpus_tts": formatar_cpus(ids["tts"]),
        "cpus_orquestrador": formatar_cpus(ids["orquestrador"]),
        "cpus_isolados": formatar_cpus(isolados),
        "threads_llama": threads,
        "governador": perfil.get("governador", "performance"),
        "modelo_recomendado": perfil.get("modelo_recomendado", ""),
        "aviso": "; ".join(avisos),
    }


def montar_cmdline(res, extras=None):
    """Parametros de kernel derivados do perfil (isolcpus/nohz_full/rcu_nocbs)."""
    isolados = res["cpus_isolados"]
    partes = []
    if isolados:
        partes += [
            "isolcpus=%s" % isolados,
            "nohz_full=%s" % isolados,
            "rcu_nocbs=%s" % isolados,
        ]
    partes += list(extras or [])
    for fixo in CMDLINE_FIXO:
        if fixo not in partes:
            partes.append(fixo)
    return " ".join(partes)


# -- CLI ----------------------------------------------------------------------

# Nomes consumidos por scripts/start_llama_server.sh, start_assistant.sh e
# pelos drop-ins do systemd. Manter o prefixo ASSISTENTE_* de propósito.
VARIAVEIS_SHELL = (
    ("ASSISTENTE_CPU_PERFIL", "perfil"),
    ("ASSISTENTE_NUCLEOS_FISICOS", "nucleos_fisicos"),
    ("ASSISTENTE_LLAMA_CPUS", "cpus_llama"),
    ("ASSISTENTE_TTS_CPUS", "cpus_tts"),
    ("ASSISTENTE_ORQUESTRADOR_CPU", "cpus_orquestrador"),
    ("ASSISTENTE_CPU_ISOLADAS", "cpus_isolados"),
    ("ASSISTENTE_LLAMA_THREADS", "threads_llama"),
    ("ASSISTENTE_GOVERNADOR", "governador"),
)


def _imprimir_shell(res, cmdline):
    for nome, chave in VARIAVEIS_SHELL:
        print("export %s=%s" % (nome, shlex.quote(str(res[chave]))))
    print("export ASSISTENTE_CMDLINE_KERNEL=%s" % shlex.quote(cmdline))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Resolve o perfil de CPU descrito em config/hardware.json."
    )
    parser.add_argument(
        "comando",
        choices=("listar", "mostrar", "shell", "cmdline", "detectar", "validar"),
        help="acao a executar",
    )
    parser.add_argument("--perfil", default="", help="nome do perfil (padrao: perfil_ativo)")
    parser.add_argument("--config", default=CONFIG_PADRAO, help="caminho do hardware.json")
    parser.add_argument("--sysfs", default="/sys", help="raiz do sysfs (testes usam uma falsa)")
    args = parser.parse_args(argv)

    try:
        if args.comando == "detectar":
            print(json.dumps(detectar(args.sysfs), indent=2, ensure_ascii=False))
            return 0

        cfg = carregar_config(args.config)
        if args.comando == "listar":
            ativo = cfg.get("perfil_ativo", "")
            for nome in sorted(cfg["perfis"]):
                perfil = cfg["perfis"][nome]
                marca = "*" if nome == ativo else " "
                print(
                    "%s %-16s %2d nucleos  %-42s %s"
                    % (
                        marca,
                        nome,
                        int(perfil.get("nucleos_fisicos", 0)),
                        perfil.get("nome_amigavel", ""),
                        perfil.get("modelo_recomendado", ""),
                    )
                )
            if ativo.startswith("auto"):
                print("* %-15s %s" % (ativo, "detecta/declara os nucleos do alvo"))
            print()
            print("auto        usa os nucleos fisicos DESTA maquina (build no alvo)")
            print("auto:N      N = nucleos fisicos do DESTINO (CI/notebook)")
            return 0

        res = resolver(cfg, args.perfil or None, args.sysfs)
        extras = cfg.get("cmdline_extras") or []
        cmdline = montar_cmdline(res, extras)

        if args.comando == "validar":
            # Valida TODOS os perfis, nao so o ativo: erro de digitação em um
            # perfil secundario so apareceria na hora de trocar de hardware.
            for nome in sorted(cfg["perfis"]):
                _validar(cfg["perfis"][nome], nome)
            print("perfis validados: %d" % len(cfg["perfis"]))
            if res["aviso"]:
                print("aviso: %s" % res["aviso"])
            return 0

        if args.comando == "shell":
            _imprimir_shell(res, cmdline)
            return 0
        if args.comando == "cmdline":
            print(cmdline)
            return 0

        saida = dict(res)
        saida["cmdline_kernel"] = cmdline
        if args.comando == "mostrar":
            print(json.dumps(saida, indent=2, ensure_ascii=False))
            return 0
    except ErroPerfil as exc:
        print("perfil_cpu: %s" % exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
