"""Executa blocos `run:` do workflow do instalador em um diretório temporário.

Motivo: o workflow roda scripts embutidos em YAML, que nenhum outro teste
toca. Um `cp X dist/` antes de X existir passou por revisão, por shellcheck e
por dois commits, e só quebrou no runner (duas vezes). Este teste extrai o
bloco do YAML e executa de verdade, com uma imagem falsa.

Só stdlib: o YAML é lido por marcador de texto (o projeto não usa PyYAML).

    cd orchestrator && python3 -m unittest discover -s tests -t .

Os testes são pulados se faltar zstd/sgdisk (ferramentas de build).
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[2]
WORKFLOW = RAIZ / ".github" / "workflows" / "instalador.yml"

INDENT_PASSO = "      - name: "
INDENT_RUN = "        run: |"


def ler_workflow():
    if not WORKFLOW.is_file():
        raise unittest.SkipTest("workflow ausente: %s" % WORKFLOW)
    return WORKFLOW.read_text(encoding="utf-8")


def blocos_run(texto):
    """Mapeia nome do passo -> corpo do `run:` (texto já sem indentação)."""
    blocos = {}
    linhas = texto.splitlines()
    i = 0
    while i < len(linhas):
        linha = linhas[i]
        if not linha.startswith(INDENT_PASSO):
            i += 1
            continue
        nome = linha[len(INDENT_PASSO):].strip().strip('"').strip("'")
        corpo = []
        j = i + 1
        while j < len(linhas):
            atual = linhas[j]
            if atual.startswith(INDENT_PASSO):
                break
            if atual.strip() == "run: |":
                indent = len(atual) - len(atual.lstrip())
                k = j + 1
                while k < len(linhas):
                    alvo = linhas[k]
                    if alvo.strip() and (len(alvo) - len(alvo.lstrip())) <= indent:
                        break
                    corpo.append(alvo)
                    k += 1
                if corpo:
                    margem = len(corpo[0]) - len(corpo[0].lstrip())
                    corpo = [c[margem:] if c.strip() else "" for c in corpo]
                j = k
                break
            j += 1
        if corpo:
            blocos[nome] = "\n".join(corpo) + "\n"
        i = max(j, i + 1)
    return blocos


def ferramentas_ok(*nomes):
    return all(shutil.which(n) for n in nomes)


class TestBlocoEmpacotamento(unittest.TestCase):
    """O passo que gera o artifact e a Release."""

    NOME = "Empacotar para distribuição (zstd + partes)"

    def setUp(self):
        if not ferramentas_ok("zstd", "sha256sum", "split", "sgdisk", "find"):
            self.skipTest("faltam ferramentas de build (zstd/sgdisk)")
        self.blocos = blocos_run(ler_workflow())
        if self.NOME not in self.blocos:
            self.skipTest("passo %r não encontrado no workflow" % self.NOME)
        self.corpo = self.blocos[self.NOME]
        self.tmp = Path(tempfile.mkdtemp(prefix="wf-empac-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # Simula a saída do passo "Resolver perfil de CPU".
        self.ci_dir = self.tmp / ".ci"
        self.ci_dir.mkdir()
        (self.ci_dir / "perfil.json").write_text(
            '{"perfil": "auto-12c"}\n', encoding="utf-8"
        )

    def _imagem_falsa(self, mib_conteudo):
        """Imagem esparsa (como a real) com `mib_conteudo` de dados aleatórios."""
        img = self.tmp / "assistente-instalador.img"
        with open(img, "wb") as fh:
            fh.truncate(3 * 1024 * 1024 * 1024)      # 3 GiB aparentes
        if mib_conteudo:
            with open("/dev/urandom", "rb") as origem, open(img, "r+b") as dst:
                dst.seek(4096)
                dst.write(origem.read(mib_conteudo * 1024 * 1024))
        return img

    def _rodar(self, partes_esperadas, limite_bytes):
        env = dict(os.environ)
        env.update(
            {
                "RUNNER_TEMP": str(self.tmp / "runner-temp"),
                "GITHUB_WORKSPACE": str(RAIZ),
                "GITHUB_SHA": "0" * 40,
                "GITHUB_RUN_ID": "1",
                "PERFIL_CPU": "",
                "PERFIL_RESOLVIDO": "xeon-e5-2673v3",
                # O workflow define ASSISTENTE_OUT e CI_DIR no env global; o
                # script faz `cd "$ASSISTENTE_OUT"` e lê $CI_DIR/perfil.json.
                "ASSISTENTE_OUT": str(self.tmp),
                "CI_DIR": str(self.ci_dir),
            }
        )
        (self.tmp / "runner-temp").mkdir(parents=True, exist_ok=True)
        chave = self.tmp / "runner-temp" / "chave.pub"
        # O passo roda `ssh-keygen -lf` na chave; precisa ser uma chave real.
        if shutil.which("ssh-keygen"):
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "",
                 "-C", "teste@ci", "-f", str(self.tmp / "runner-temp" / "k")],
                check=True,
                capture_output=True,
            )
            shutil.copyfile(self.tmp / "runner-temp" / "k.pub", chave)
        else:  # pragma: no cover - ambiente sem openssh-client
            chave.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI teste@ci\n")
        corpo = self.corpo
        # Encurta o split para exercitar o caminho de partes com pouco disco.
        corpo = re.sub(
            r"LIMITE=\$\(\(1500 \* 1024 \* 1024\)\)",
            "LIMITE=%d" % limite_bytes,
            corpo,
        )
        # Os ${{ }} do YAML são resolvidos pelo runner; aqui já vêm do env.
        corpo = corpo.replace("${{ inputs.suite || 'bookworm' }}", "bookworm")
        corpo = corpo.replace("${{ inputs.tamanho || '6G' }}", "6G")
        script = self.tmp / "passo.sh"
        script.write_text("set -euo pipefail\n" + corpo, encoding="utf-8")
        resultado = subprocess.run(
            ["bash", str(script)],
            cwd=str(self.tmp),
            env=env,
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        return resultado

    def test_arquivo_unico(self):
        self._imagem_falsa(8)
        resultado = self._rodar(partes_esperadas=1, limite_bytes=1500 * 1024 * 1024)
        self.assertEqual(0, resultado.returncode, resultado.stdout + resultado.stderr)

        dist = self.tmp / "dist"
        for obrigatorio in (
            "SHA256SUMS",
            "METADADOS.txt",
            "juntar_imagem.sh",
            "assistente-instalador.img.zst",
        ):
            self.assertTrue((dist / obrigatorio).is_file(), "faltou %s" % obrigatorio)
        metadados = (dist / "METADADOS.txt").read_text(encoding="utf-8")
        for chave in ("perfil_cpu:", "tamanho_img_zst_bytes:", "partes:"):
            self.assertIn(chave, metadados)
        # O perfil gravado nos metadados é o resolvido pelo passo anterior.
        self.assertIn("perfil_cpu: auto-12c", metadados)
        self.assertIn("partes: 1", metadados)
        self.assertFalse(
            list(dist.glob("*.parte-*")),
            "com 8 MiB não deveria fatiar",
        )

    def test_fatiado_e_remontavel(self):
        self._imagem_falsa(12)
        resultado = self._rodar(partes_esperadas=2, limite_bytes=1024 * 1024)
        self.assertEqual(0, resultado.returncode, resultado.stdout + resultado.stderr)

        dist = self.tmp / "dist"
        partes = sorted(dist.glob("assistente-instalador.img.zst.parte-*"))
        self.assertGreaterEqual(len(partes), 2, "deveria ter fatiado")
        self.assertTrue((dist / "SHA256SUMS.partes").is_file())
        self.assertIn("partes: %d" % len(partes),
                      (dist / "METADADOS.txt").read_text(encoding="utf-8"))

        # O script entregue ao usuário precisa remontar o que foi fatiado.
        entrega = self.tmp / "entrega"
        entrega.mkdir()
        for arquivo in dist.iterdir():
            shutil.copy2(arquivo, entrega / arquivo.name)
        juntar = entrega / "juntar_imagem.sh"
        juntar.chmod(0o755)
        remonta = subprocess.run(
            ["bash", str(juntar)],
            cwd=str(entrega),
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
        )
        self.assertEqual(
            0, remonta.returncode, remonta.stdout + remonta.stderr
        )
        self.assertEqual(
            (self.tmp / "assistente-instalador.img").stat().st_size,
            (entrega / "assistente-instalador.img").stat().st_size,
        )


class TestBlocosNaoReferenciamArquivoInexistente(unittest.TestCase):
    """Heurística barata: `cp <arquivo> ...` exige que o arquivo exista antes."""

    def test_nenhum_cp_de_arquivo_gerado_depois(self):
        blocos = blocos_run(ler_workflow())
        problemas = []
        for nome, corpo in blocos.items():
            criados = set(re.findall(r">\s*([\w./-]+\.txt)", corpo))
            for alvo in re.findall(r"\bcp\s+([\w./-]+)", corpo):
                if alvo in criados:
                    # Criado com ">" no mesmo bloco: precisa vir antes do cp.
                    pos_cp = corpo.index("cp " + alvo)
                    pos_criacao = corpo.index("> " + alvo)
                    if pos_criacao > pos_cp:
                        problemas.append((nome, alvo))
        self.assertEqual([], problemas, "arquivo copiado antes de existir")


if __name__ == "__main__":
    unittest.main()
