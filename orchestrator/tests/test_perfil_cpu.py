"""Testes do resolvedor de perfil de CPU (scripts/perfil_cpu.py).

O objetivo é garantir que trocar de hardware não quebre a topologia:
cada perfil precisa cobrir todos os núcleos físicos, sem sobreposição, e o
mapeamento SMT (threads irmãos) não pode vazar para taskset/isolcpus.

Roda o script como processo filho (é ferramenta de build, não um módulo do
pacote `assistente`):

    cd orchestrator && python3 -m unittest discover -s tests
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
SCRIPT = RAIZ / "scripts" / "perfil_cpu.py"
CONFIG = RAIZ / "config" / "hardware.json"


def rodar(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def shell_dict(*args):
    """`perfil_cpu.py shell` -> dict das variáveis exportadas."""
    saida = rodar("shell", *args)
    if saida.returncode != 0:
        raise AssertionError("shell falhou: %s" % saida.stderr)
    valores = {}
    for linha in saida.stdout.splitlines():
        linha = linha.strip()
        if linha.startswith("export "):
            linha = linha[len("export "):]
        if "=" not in linha:
            continue
        chave, valor = linha.split("=", 1)
        valores[chave] = valor.strip("'\"")
    return valores


def mostrar(*args):
    saida = rodar("mostrar", *args)
    if saida.returncode != 0:
        raise AssertionError("mostrar falhou: %s" % saida.stderr)
    return json.loads(saida.stdout)


def cpus(texto):
    """Expande "0-3,6" em {0,1,2,3,6}."""
    ids = set()
    for parte in str(texto).split(","):
        parte = parte.strip()
        if not parte:
            continue
        if "-" in parte:
            inicio, fim = parte.split("-", 1)
            ids.update(range(int(inicio), int(fim) + 1))
        else:
            ids.add(int(parte))
    return ids


def criar_sysfs(base, grupos, pacote=0):
    """Cria uma árvore sysfs falsa. `grupos` = lista de threads irmãos."""
    for core, irmaos in enumerate(grupos):
        for logico in irmaos:
            topo = Path(base, "devices", "system", "cpu", "cpu%d" % logico, "topology")
            topo.mkdir(parents=True, exist_ok=True)
            (topo / "thread_siblings_list").write_text(
                ",".join(str(i) for i in irmaos), encoding="utf-8"
            )
            (topo / "physical_package_id").write_text(str(pacote), encoding="utf-8")
            (topo / "core_id").write_text(str(core), encoding="utf-8")


class TestPerfilPadrao(unittest.TestCase):
    def test_reproduz_a_topologia_do_agents(self):
        valores = shell_dict("--config", str(CONFIG), "--sysfs", "/sys-nao-existe")
        self.assertEqual(valores["ASSISTENTE_LLAMA_CPUS"], "0-7")
        self.assertEqual(valores["ASSISTENTE_TTS_CPUS"], "8-10")
        self.assertEqual(valores["ASSISTENTE_ORQUESTRADOR_CPU"], "11")
        self.assertEqual(valores["ASSISTENTE_CPU_ISOLADAS"], "0-10")
        self.assertEqual(valores["ASSISTENTE_LLAMA_THREADS"], "8")

    def test_cmdline_do_perfil_padrao(self):
        saida = rodar("cmdline", "--config", str(CONFIG), "--sysfs", "/sys-nao-existe")
        self.assertEqual(saida.returncode, 0)
        linha = saida.stdout.strip()
        self.assertIn("isolcpus=0-10", linha)
        self.assertIn("nohz_full=0-10", linha)
        self.assertIn("rcu_nocbs=0-10", linha)
        self.assertIn("transparent_hugepage=madvise", linha)


class TestTodosOsPerfis(unittest.TestCase):
    def test_perfis_sao_coerentes(self):
        saida = rodar("validar", "--config", str(CONFIG), "--sysfs", "/sys-nao-existe")
        self.assertEqual(saida.returncode, 0, saida.stderr)

    def test_cada_perfil_cobre_todos_os_nucleos_sem_sobreposicao(self):
        perfis = json.loads(CONFIG.read_text(encoding="utf-8"))["perfis"]
        self.assertGreaterEqual(len(perfis), 4)
        for nome in perfis:
            with self.subTest(perfil=nome):
                dados = mostrar(
                    "--perfil", nome, "--config", str(CONFIG), "--sysfs", "/sys-nao-existe"
                )
                llama = cpus(dados["cpus_llama"])
                tts = cpus(dados["cpus_tts"])
                orq = cpus(dados["cpus_orquestrador"])
                self.assertFalse(llama & tts, "llama e tts se sobrepõem")
                self.assertFalse(llama & orq, "llama e orquestrador se sobrepõem")
                self.assertFalse(tts & orq, "tts e orquestrador se sobrepõem")
                self.assertEqual(
                    llama | tts | orq,
                    set(range(dados["nucleos_fisicos"])),
                    "perfil não cobre todos os núcleos físicos",
                )
                self.assertEqual(dados["threads_llama"], len(llama))
                self.assertEqual(
                    cpus(dados["cpus_isolados"]),
                    llama | tts,
                    "isolcpus deve conter llama + tts",
                )
                self.assertNotIn(
                    dados["cpus_orquestrador"],
                    dados["cpus_isolados"],
                    "o núcleo do orquestrador não pode estar isolado",
                )


class TestAutoDeclarado(unittest.TestCase):
    """`auto:N` declara os núcleos do DESTINO; é o modo do CI."""

    def test_auto_12_reproduz_o_agents(self):
        valores = shell_dict("--perfil", "auto:12", "--config", str(CONFIG))
        self.assertEqual(valores["ASSISTENTE_CPU_PERFIL"], "auto-12c")
        self.assertEqual(valores["ASSISTENTE_LLAMA_CPUS"], "0-7")
        self.assertEqual(valores["ASSISTENTE_TTS_CPUS"], "8-10")
        self.assertEqual(valores["ASSISTENTE_ORQUESTRADOR_CPU"], "11")
        self.assertEqual(valores["ASSISTENTE_LLAMA_THREADS"], "8")

    def test_auto_8(self):
        valores = shell_dict("--perfil", "auto:8", "--config", str(CONFIG))
        self.assertEqual(valores["ASSISTENTE_LLAMA_CPUS"], "0-4")
        self.assertEqual(valores["ASSISTENTE_TTS_CPUS"], "5-6")
        self.assertEqual(valores["ASSISTENTE_ORQUESTRADOR_CPU"], "7")

    def test_auto_N_independe_da_maquina_de_build(self):
        # Mesmo com sysfs de 4 núcleos (runner pequeno), auto:12 gera o alvo.
        with tempfile.TemporaryDirectory() as tmp:
            criar_sysfs(tmp, [[i] for i in range(4)])
            dados = mostrar(
                "--perfil", "auto:12", "--config", str(CONFIG), "--sysfs", tmp
            )
            self.assertEqual(dados["perfil"], "auto-12c")
            self.assertEqual(dados["cpus_llama"], "0-7")
            self.assertEqual(dados["deteccao"], "indices")
            self.assertIn("auto:12", dados["aviso"])

    def test_auto_N_igual_ao_build_usa_sysfs(self):
        # Build na própria máquina do tamanho declarado: mapeamento real vale.
        with tempfile.TemporaryDirectory() as tmp:
            criar_sysfs(tmp, [[i, i + 4] for i in range(4)])  # 4 núcleos, 8 CPUs
            dados = mostrar(
                "--perfil", "auto:4", "--config", str(CONFIG), "--sysfs", tmp
            )
            self.assertEqual(dados["deteccao"], "sysfs")
            # 4 núcleos -> 2 llama.cpp, 1 TTS, 1 SO (layout proporcional).
            self.assertEqual(dados["cpus_llama"], "0-1")
            self.assertEqual(dados["cpus_tts"], "2")
            self.assertEqual(dados["cpus_orquestrador"], "3")

    def test_auto_2_explica_como_corrigir(self):
        saida = rodar("shell", "--perfil", "auto:2", "--config", str(CONFIG))
        self.assertEqual(2, saida.returncode)
        self.assertIn("auto:N", saida.stderr)

    def test_auto_invalido(self):
        saida = rodar("shell", "--perfil", "auto:abc", "--config", str(CONFIG))
        self.assertEqual(2, saida.returncode)
        self.assertIn("auto:N", saida.stderr)


class TestDeteccao(unittest.TestCase):
    def test_auto_em_runner_pequeno_sugere_auto_N(self):
        with tempfile.TemporaryDirectory() as tmp:
            criar_sysfs(tmp, [[i, i + 2] for i in range(2)])  # 2 núcleos
            saida = rodar(
                "shell", "--perfil", "auto", "--config", str(CONFIG), "--sysfs", tmp
            )
            self.assertEqual(2, saida.returncode)
            self.assertIn("auto:N", saida.stderr)

    def test_auto_com_8_nucleos(self):
        with tempfile.TemporaryDirectory() as tmp:
            criar_sysfs(tmp, [[i] for i in range(8)])
            valores = shell_dict("--perfil", "auto", "--config", str(CONFIG), "--sysfs", tmp)
            self.assertEqual(valores["ASSISTENTE_CPU_PERFIL"], "auto-8c")
            self.assertEqual(valores["ASSISTENTE_LLAMA_CPUS"], "0-4")
            self.assertEqual(valores["ASSISTENTE_TTS_CPUS"], "5-6")
            self.assertEqual(valores["ASSISTENTE_ORQUESTRADOR_CPU"], "7")
            self.assertEqual(valores["ASSISTENTE_LLAMA_THREADS"], "5")

    def test_mapa_smt_intercalado(self):
        # 4 núcleos físicos com threads irmãos adjacentes (0,1), (2,3)...
        with tempfile.TemporaryDirectory() as tmp:
            criar_sysfs(tmp, [[0, 1], [2, 3], [4, 5], [6, 7]])
            valores = shell_dict(
                "--perfil", "desktop-4c", "--config", str(CONFIG), "--sysfs", tmp
            )
            # O representante de cada núcleo é o menor thread irmão: 0,2,4,6.
            self.assertEqual(valores["ASSISTENTE_LLAMA_CPUS"], "0,2")
            self.assertEqual(valores["ASSISTENTE_TTS_CPUS"], "4")
            self.assertEqual(valores["ASSISTENTE_ORQUESTRADOR_CPU"], "6")
            self.assertEqual(valores["ASSISTENTE_CPU_ISOLADAS"], "0,2,4")

    def test_maquina_menor_que_o_perfil_usa_indices(self):
        # Caso do CI: constrói imagem de 12 núcleos em um runner de 4.
        with tempfile.TemporaryDirectory() as tmp:
            criar_sysfs(tmp, [[i] for i in range(4)])
            dados = mostrar(
                "--perfil", "xeon-e5-2673v3", "--config", str(CONFIG), "--sysfs", tmp
            )
            self.assertEqual(dados["deteccao"], "indices")
            self.assertIn("12", dados["aviso"])
            self.assertEqual(dados["cpus_llama"], "0-7")

    def test_auto_12_estavel_em_maquina_maior(self):
        with tempfile.TemporaryDirectory() as tmp:
            criar_sysfs(tmp, [[i] for i in range(14)])
            valores = shell_dict(
                "--perfil", "auto:12", "--config", str(CONFIG), "--sysfs", tmp
            )
            self.assertEqual(valores["ASSISTENTE_LLAMA_CPUS"], "0-7")
            self.assertEqual(valores["ASSISTENTE_ORQUESTRADOR_CPU"], "11")

    def test_detectar_informa_nucleos_fisicos(self):
        with tempfile.TemporaryDirectory() as tmp:
            criar_sysfs(tmp, [[i, i + 16] for i in range(16)], pacote=0)
            saida = rodar("detectar", "--sysfs", tmp)
            self.assertEqual(saida.returncode, 0, saida.stderr)
            dados = json.loads(saida.stdout)
            self.assertEqual(dados["nucleos_fisicos"], 16)
            self.assertEqual(dados["cpus_logicas_por_nucleo"], list(range(16)))


class TestErros(unittest.TestCase):
    def test_perfil_inexistente_sai_com_2(self):
        saida = rodar("shell", "--perfil", "nao-existe", "--config", str(CONFIG))
        self.assertEqual(saida.returncode, 2)
        self.assertIn("nao existe", saida.stderr)

    def test_perfil_com_sobreposicao_e_rejeitado(self):
        with tempfile.TemporaryDirectory() as tmp:
            caminho = Path(tmp) / "hardware.json"
            caminho.write_text(
                json.dumps(
                    {
                        "perfil_ativo": "quebrado",
                        "perfis": {
                            "quebrado": {
                                "nucleos_fisicos": 4,
                                "llama": {"cpus": "0-3"},
                                "tts": {"cpus": "3"},
                                "orquestrador": {"cpus": "3"},
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            saida = rodar("shell", "--config", str(caminho))
            self.assertEqual(saida.returncode, 2)
            self.assertIn("ao mesmo tempo", saida.stderr)

    def test_perfil_que_extrapola_os_nucleos_e_rejeitado(self):
        with tempfile.TemporaryDirectory() as tmp:
            caminho = Path(tmp) / "hardware.json"
            caminho.write_text(
                json.dumps(
                    {
                        "perfil_ativo": "grande",
                        "perfis": {
                            "grande": {
                                "nucleos_fisicos": 4,
                                "llama": {"cpus": "0-7"},
                                "tts": {"cpus": "8-10"},
                                "orquestrador": {"cpus": "11"},
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            saida = rodar("shell", "--config", str(caminho))
            self.assertEqual(saida.returncode, 2)


if __name__ == "__main__":
    unittest.main()
