"""Utilidades de texto PT-BR para voz.

Este módulo concentra as três tarefas que mais afetam a qualidade percebida:

1. `limpar_para_tts`: transforma a saída do LLM (Markdown, números, siglas)
   em português falável. Modelos pequenos adoram listas com asteriscos e
   "R$ 1.234,56"; o TTS precisa ouvir "mil duzentos e trinta e quatro reais
   e cinquenta e seis centavos".
2. `FiltroThink`: remove `<think>...</think>` em streaming, inclusive quando
   a tag é cortada entre chunks do SSE. Nada do monólogo interno vai ao TTS.
3. `SegmentadorFrases`: corta o stream em frases para o TTS começar antes do
   LLM terminar, respeitando abreviações e limites de tamanho.

Tudo com stdlib e sem regex catastrófica: os textos são curtos (respostas de
voz), então clareza vale mais que micro-otimização.
"""

from __future__ import annotations

import re
import unicodedata
from typing import List, Optional, Tuple

# -----------------------------------------------------------------------------
# Normalização e tokens
# -----------------------------------------------------------------------------
_STOPWORDS = {
    "a", "ao", "aos", "as", "com", "como", "da", "das", "de", "dela", "dele",
    "do", "dos", "e", "ela", "ele", "em", "entre", "era", "essa", "esse",
    "esta", "este", "eu", "foi", "ha", "isso", "isto", "ja", "mais", "mas",
    "me", "mesmo", "meu", "minha", "muito", "na", "nas", "no", "nos", "o",
    "os", "ou", "para", "pela", "pelo", "por", "qual", "que", "quem", "sao",
    "se", "sem", "ser", "seu", "sua", "tem", "um", "uma", "voce", "você",
}


def remover_acentos(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto)
    return "".join(ch for ch in decomposto if not unicodedata.combining(ch))


def normalizar(texto: str) -> str:
    """Minúsculas, sem acentos, só letras/números/espaços (para chaves)."""
    if not texto:
        return ""
    texto = remover_acentos(texto).lower()
    texto = re.sub(r"[^a-z0-9\s]", " ", texto)
    return re.sub(r"\s+", " ", texto).strip()


def tokenizar(texto: str, minimo: int = 3) -> List[str]:
    tokens = [t for t in normalizar(texto).split() if len(t) >= minimo]
    return [t for t in tokens if t not in _STOPWORDS]


def truncar(texto: str, limite: int, sufixo: str = "…") -> str:
    texto = (texto or "").strip()
    if limite <= 0 or len(texto) <= limite:
        return texto
    corte = texto[:limite].rsplit(" ", 1)[0].rstrip(" ,;:")
    return corte + sufixo


# -----------------------------------------------------------------------------
# Markdown / HTML / símbolos
# -----------------------------------------------------------------------------
_RE_BLOCO_CODIGO = re.compile(r"```.*?```", re.S)
_RE_CODIGO_INLINE = re.compile(r"`([^`]*)`")
_RE_IMAGEM = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_RE_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_RE_HTML = re.compile(r"</?[A-Za-z][^<>]{0,80}>")
_RE_URL = re.compile(r"https?://\S+", re.I)
_RE_TITULO = re.compile(r"(?m)^\s{0,3}#{1,6}\s*")
_RE_CITACAO = re.compile(r"(?m)^\s{0,3}>\s?")
_RE_LISTA = re.compile(r"(?m)^\s{0,3}(?:[-*+•·]|\d{1,2}[.)])\s+")
_RE_ENFASE_PAR = re.compile(r"(?<!\w)([*_])([^*_\n]{1,120})\1(?!\w)")


def limpar_markdown(texto: str) -> str:
    """Remove sintaxe de Markdown/HTML preservando o conteúdo falável."""
    if not texto:
        return ""
    texto = _RE_BLOCO_CODIGO.sub(" ", texto)
    texto = _RE_CODIGO_INLINE.sub(r"\1", texto)
    texto = _RE_IMAGEM.sub(r"\1", texto)
    texto = _RE_LINK.sub(r"\1", texto)
    texto = _RE_URL.sub(" link ", texto)
    texto = _RE_HTML.sub(" ", texto)
    texto = _RE_TITULO.sub("", texto)
    texto = _RE_CITACAO.sub("", texto)
    texto = _RE_LISTA.sub("", texto)
    # Ênfase pareada primeiro; asteriscos soltos depois.
    texto = _RE_ENFASE_PAR.sub(r"\2", texto)
    texto = texto.replace("**", "").replace("__", "")
    texto = re.sub(r"[*#`~|]+", " ", texto)
    texto = texto.replace("_", " ")
    texto = re.sub(r"[ \t]+", " ", texto)
    texto = re.sub(r"\n{3,}", "\n\n", texto)
    return texto.strip()


def _remover_simbolos(texto: str) -> str:
    """Troca emojis/símbolos gráficos por espaço; preserva pontuação de fala."""
    permitidos = set(".,!?;:…'-–—()/ºª°%")
    saida: List[str] = []
    for ch in texto:
        if ch.isalnum() or ch.isspace() or ch in permitidos:
            saida.append(ch)
        elif unicodedata.category(ch) in ("Pd", "Po"):
            saida.append(ch if ch in permitidos else " ")
        else:
            saida.append(" ")
    return re.sub(r"[ \t]+", " ", "".join(saida))


# -----------------------------------------------------------------------------
# Números por extenso (PT-BR)
# -----------------------------------------------------------------------------
_UNIDADES = [
    "zero", "um", "dois", "três", "quatro", "cinco", "seis", "sete", "oito",
    "nove", "dez", "onze", "doze", "treze", "quatorze", "quinze", "dezesseis",
    "dezessete", "dezoito", "dezenove",
]
_DEZENAS = {
    20: "vinte", 30: "trinta", 40: "quarenta", 50: "cinquenta", 60: "sessenta",
    70: "setenta", 80: "oitenta", 90: "noventa",
}
_CENTENAS = {
    100: "cem", 200: "duzentos", 300: "trezentos", 400: "quatrocentos",
    500: "quinhentos", 600: "seiscentos", 700: "setecentos", 800: "oitocentos",
    900: "novecentos",
}
_ESCALAS = [
    (1_000_000_000, "bilhão", "bilhões"),
    (1_000_000, "milhão", "milhões"),
    (1_000, "mil", "mil"),
]


def _grupo_ate_999(n: int) -> str:
    if n == 0:
        return ""
    if n < 20:
        return _UNIDADES[n]
    if n < 100:
        dezena = (n // 10) * 10
        resto = n % 10
        return _DEZENAS[dezena] + (" e " + _UNIDADES[resto] if resto else "")
    centena = (n // 100) * 100
    resto = n % 100
    base = _CENTENAS[centena]
    if resto == 0:
        return base
    if centena == 100:
        # 101 = "cento e um"; apenas 100 exato é "cem".
        base = "cento"
    return base + " e " + _grupo_ate_999(resto)


def numero_para_palavras(n: int) -> str:
    """Converte inteiro (até bilhões) em PT-BR falável."""
    if n < 0:
        return "menos " + numero_para_palavras(-n)
    if n == 0:
        return "zero"
    if n < 1000:
        return _grupo_ate_999(n)

    grupos = []
    resto = n
    for escala, singular, plural in _ESCALAS:
        quociente, resto = divmod(resto, escala)
        if quociente == 0:
            continue
        if escala == 1_000 and quociente == 1:
            texto = "mil"
        else:
            texto = numero_para_palavras(quociente) + " " + (
                singular if quociente == 1 else plural
            )
        grupos.append((escala, texto))
    if resto:
        grupos.append((1, _grupo_ate_999(resto)))

    if len(grupos) == 1:
        return grupos[0][1]
    unidades = resto if resto else 0
    saida = grupos[0][1]
    for indice, (escala, texto) in enumerate(grupos[1:], start=1):
        ultimo = indice == len(grupos) - 1
        if ultimo and (unidades < 100 or unidades % 100 == 0):
            saida += " e " + texto
        else:
            saida += " " + texto
    return saida


def _digitos_por_extenso(digitos: str) -> str:
    return " ".join(_UNIDADES[int(d)] for d in digitos if d.isdigit())


def _decimal_para_texto(inteiro: str, decimal: str) -> str:
    return numero_para_palavras(int(inteiro)) + " vírgula " + _digitos_por_extenso(decimal)


# -----------------------------------------------------------------------------
# Expansões para fala
# -----------------------------------------------------------------------------
_RE_MOEDA = re.compile(r"R\$\s*(\d{1,3}(?:\.\d{3})*|\d+)(?:,(\d{1,2}))?", re.I)
_RE_HORA_MIN = re.compile(r"\b(\d{1,2})[:h](\d{2})\b", re.I)
_RE_HORA = re.compile(r"\b(\d{1,2})\s*h\b", re.I)
_RE_PERCENTUAL = re.compile(r"(\d+(?:[.,]\d+)?)\s*%")
_RE_ORDINAL = re.compile(r"\b(\d{1,2})\s*([ºª])")
_RE_COMPOSTO = re.compile(r"\b\d+(?:\.\d+)+\b")
_RE_DECIMAL = re.compile(r"\b(\d+),(\d+)\b")
_RE_INTEIRO = re.compile(r"\b\d+\b")

_ORDINAIS = {
    1: ("primeiro", "primeira"), 2: ("segundo", "segunda"),
    3: ("terceiro", "terceira"), 4: ("quarto", "quarta"),
    5: ("quinto", "quinta"), 6: ("sexto", "sexta"),
    7: ("sétimo", "sétima"), 8: ("oitavo", "oitava"),
    9: ("nono", "nona"), 10: ("décimo", "décima"),
}

_UNIDADES_TTS: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"(?<=\d)\s*km/h\b", re.I), " quilômetros por hora"),
    (re.compile(r"(?<=\d)\s*km\b", re.I), " quilômetros"),
    (re.compile(r"(?<=\d)\s*kg\b", re.I), " quilogramas"),
    (re.compile(r"(?<=\d)\s*mg\b", re.I), " miligramas"),
    (re.compile(r"(?<=\d)\s*ml\b", re.I), " mililitros"),
    (re.compile(r"(?<=\d)\s*cm\b", re.I), " centímetros"),
    (re.compile(r"(?<=\d)\s*mm\b", re.I), " milímetros"),
    (re.compile(r"(?<=\d)\s*m²\b"), " metros quadrados"),
    (re.compile(r"(?<=\d)\s*m³\b"), " metros cúbicos"),
    (re.compile(r"(?<=\d)\s*GB\b"), " gigabytes"),
    (re.compile(r"(?<=\d)\s*MB\b"), " megabytes"),
    (re.compile(r"(?<=\d)\s*GHz\b", re.I), " gigahertz"),
    (re.compile(r"(?<=\d)\s*W\b"), " watts"),
    (re.compile(r"(?<=\d)\s*L\b"), " litros"),
    (re.compile(r"(?<=\d)\s*m\b"), " metros"),
    (re.compile(r"(?<=\d)\s*°C\b", re.I), " graus Celsius"),
    (re.compile(r"(?<=\d)\s*°F\b", re.I), " graus Fahrenheit"),
]

_SIGLAS: List[Tuple[re.Pattern, str]] = [
    # O lookahead evita casar prefixos de palavras comuns ("min" em "minutos",
    # "Dra" em "drama"), que é o erro clássico de expansão de siglas.
    (re.compile(r"\bp\.\s*ex\.?(?![A-Za-zÀ-ÿ])", re.I), "por exemplo"),
    (re.compile(r"\bvcs(?![A-Za-zÀ-ÿ])", re.I), "vocês"),
    (re.compile(r"\bvc(?![A-Za-zÀ-ÿ])", re.I), "você"),
    (re.compile(r"\bpq(?![A-Za-zÀ-ÿ])", re.I), "porque"),
    (re.compile(r"\btbm(?![A-Za-zÀ-ÿ])", re.I), "também"),
    (re.compile(r"\bqdo(?![A-Za-zÀ-ÿ])", re.I), "quando"),
    (re.compile(r"\bqto(?![A-Za-zÀ-ÿ])", re.I), "quanto"),
    (re.compile(r"\bqtd(?![A-Za-zÀ-ÿ])", re.I), "quantidade"),
    (re.compile(r"\bDr\.?(?![A-Za-zÀ-ÿ])", re.I), "doutor"),
    (re.compile(r"\bDra\.?(?![A-Za-zÀ-ÿ])", re.I), "doutora"),
    (re.compile(r"\bSrta\.?(?![A-Za-zÀ-ÿ])", re.I), "senhorita"),
    (re.compile(r"\bSra\.?(?![A-Za-zÀ-ÿ])", re.I), "senhora"),
    (re.compile(r"\bSr\.?(?![A-Za-zÀ-ÿ])", re.I), "senhor"),
    (re.compile(r"\bProf\.?(?![A-Za-zÀ-ÿ])", re.I), "professor"),
    (re.compile(r"\bProfa\.?(?![A-Za-zÀ-ÿ])", re.I), "professora"),
    (re.compile(r"\betc\.?(?![A-Za-zÀ-ÿ])", re.I), "et cetera"),
    (re.compile(r"\bex\.(?![A-Za-zÀ-ÿ])", re.I), "exemplo"),
    (re.compile(r"\baprox\.?(?![A-Za-zÀ-ÿ])", re.I), "aproximadamente"),
    (re.compile(r"\bobs\.?(?![A-Za-zÀ-ÿ])", re.I), "observação"),
    (re.compile(r"\bn[º°]\.?", re.I), "número"),
    (re.compile(r"\bart\.?(?![A-Za-zÀ-ÿ])", re.I), "artigo"),
    (re.compile(r"\bav\.?(?![A-Za-zÀ-ÿ])", re.I), "avenida"),
    (re.compile(r"\bmax\.?(?![A-Za-zÀ-ÿ])", re.I), "máximo"),
    (re.compile(r"\bmin\.?(?![A-Za-zÀ-ÿ])", re.I), "minutos"),
]


def _expandir_moeda(texto: str) -> str:
    def troca(m: "re.Match[str]") -> str:
        inteiro = int(m.group(1).replace(".", ""))
        centavos = int((m.group(2) or "0").ljust(2, "0")[:2])
        partes = [
            numero_para_palavras(inteiro) + (" real" if inteiro == 1 else " reais")
        ]
        if centavos:
            partes.append(
                numero_para_palavras(centavos)
                + (" centavo" if centavos == 1 else " centavos")
            )
        return " e ".join(partes)

    return _RE_MOEDA.sub(troca, texto)


def _expandir_horarios(texto: str) -> str:
    def troca_min(m: "re.Match[str]") -> str:
        hora, minuto = int(m.group(1)), int(m.group(2))
        if hora == 0 and minuto == 0:
            return "meia-noite"
        if hora == 12 and minuto == 0:
            return "meio-dia"
        base = numero_para_palavras(hora) + (" hora" if hora == 1 else " horas")
        if minuto:
            base += " e " + numero_para_palavras(minuto) + (
                " minuto" if minuto == 1 else " minutos"
            )
        return base

    texto = _RE_HORA_MIN.sub(troca_min, texto)

    def troca_hora(m: "re.Match[str]") -> str:
        hora = int(m.group(1))
        return numero_para_palavras(hora) + (" hora" if hora == 1 else " horas")

    return _RE_HORA.sub(troca_hora, texto)


def _expandir_ordinais(texto: str) -> str:
    def troca(m: "re.Match[str]") -> str:
        n = int(m.group(1))
        par = _ORDINAIS.get(n)
        if not par:
            return m.group(0)
        return par[1] if m.group(2) == "ª" else par[0]

    return _RE_ORDINAL.sub(troca, texto)


def _expandir_compostos(texto: str) -> str:
    """Milhares (1.234) e versões (3.2.1) com semânticas diferentes."""

    def troca(m: "re.Match[str]") -> str:
        valor = m.group(0)
        if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", valor):
            return numero_para_palavras(int(valor.replace(".", "")))
        return " ponto ".join(numero_para_palavras(int(p)) for p in valor.split("."))

    return _RE_COMPOSTO.sub(troca, texto)


def expandir_numeros(texto: str) -> str:
    texto = _expandir_moeda(texto)
    texto = _expandir_horarios(texto)
    texto = _expandir_ordinais(texto)
    for padrao, substituicao in _UNIDADES_TTS:
        texto = padrao.sub(substituicao, texto)

    def troca_percentual(m: "re.Match[str]") -> str:
        bruto = m.group(1)
        if "," in bruto:
            inteiro, decimal = bruto.split(",", 1)
            palavras = _decimal_para_texto(inteiro, decimal)
        else:
            palavras = numero_para_palavras(int(bruto))
        return palavras + " por cento"

    texto = _RE_PERCENTUAL.sub(troca_percentual, texto)
    texto = _expandir_compostos(texto)
    texto = _RE_DECIMAL.sub(lambda m: _decimal_para_texto(m.group(1), m.group(2)), texto)
    texto = _RE_INTEIRO.sub(lambda m: numero_para_palavras(int(m.group(0))), texto)
    return texto


def expandir_siglas(texto: str) -> str:
    for padrao, substituicao in _SIGLAS:
        texto = padrao.sub(substituicao, texto)
    return texto


def limpar_para_tts(texto: str) -> str:
    """Pipeline completo de limpeza para síntese em PT-BR."""
    if not texto:
        return ""
    texto = limpar_markdown(texto)
    texto = expandir_siglas(texto)
    texto = expandir_numeros(texto)
    texto = _remover_simbolos(texto)
    # Listas/linhas viram pausas de fala; evita "ponto ponto".
    texto = re.sub(r"\n+", ". ", texto)
    texto = re.sub(r"([.!?…])\s*\.", r"\1", texto)
    texto = re.sub(r"[ \t]+", " ", texto)
    texto = re.sub(r"\s+([,.;:!?])", r"\1", texto)
    texto = re.sub(r"\.{2,}", "…", texto)
    return texto.strip(" \n\t-–—")


# -----------------------------------------------------------------------------
# Filtro de <think> em streaming
# -----------------------------------------------------------------------------
_RE_ABRE_THINK = re.compile(r"<\s*(think|thinking|reasoning)\s*>", re.I)
_RE_FECHA_THINK = re.compile(r"<\s*/\s*(think|thinking|reasoning)\s*>", re.I)
_MAX_TAG = 24


class FiltroThink:
    """Remove o monólogo interno de modelos reasoning, em streaming.

    Suporta `<think>`, `<thinking>` e `<reasoning>`, inclusive partidos entre
    chunks. Fora do bloco, mantém um pequeno sufixo para não imprimir uma tag
    pela metade; dentro, descarta tudo menos o sufixo que pode conter o
    fechamento. `flush()` libera o que restou fora do bloco.

    Observação de projeto: o llama.cpp pode ser configurado para separar o
    reasoning em `reasoning_content`; mesmo assim mantemos este filtro, pois
    modelos pequenos às vezes vazam `<think>` no `content`.
    """

    def __init__(self) -> None:
        self._buf = ""
        self._dentro = False

    @property
    def dentro_do_pensamento(self) -> bool:
        return self._dentro

    def feed(self, pedaco: str) -> str:
        if not pedaco:
            return ""
        self._buf += pedaco
        saida: List[str] = []
        while self._buf:
            if self._dentro:
                fechamento = _RE_FECHA_THINK.search(self._buf)
                if fechamento is None:
                    # Mantém um sufixo que pode ser o começo de </think...
                    if len(self._buf) > _MAX_TAG:
                        self._buf = self._buf[-_MAX_TAG:]
                    break
                self._buf = self._buf[fechamento.end():]
                self._dentro = False
                continue

            abertura = _RE_ABRE_THINK.search(self._buf)
            fechamento = _RE_FECHA_THINK.search(self._buf)
            if fechamento is not None and (
                abertura is None or fechamento.start() < abertura.start()
            ):
                saida.append(self._buf[:fechamento.start()])
                self._buf = self._buf[fechamento.end():]
                continue
            if abertura is None:
                # Emite tudo, exceto um possível "<thi" no final.
                corte = len(self._buf)
                ultimo_menor = self._buf.rfind("<")
                if ultimo_menor != -1 and len(self._buf) - ultimo_menor <= _MAX_TAG:
                    if ">" not in self._buf[ultimo_menor:]:
                        corte = ultimo_menor
                if corte:
                    saida.append(self._buf[:corte])
                    self._buf = self._buf[corte:]
                break
            saida.append(self._buf[:abertura.start()])
            self._buf = self._buf[abertura.end():]
            self._dentro = True
        return "".join(saida)

    def flush(self) -> str:
        resto = "" if self._dentro else self._buf
        self._buf = ""
        self._dentro = False
        return resto


def extrair_texto_visivel(texto: str) -> str:
    """Aplica o filtro a uma resposta já completa (cache, logs, testes)."""
    filtro = FiltroThink()
    return (filtro.feed(texto or "") + filtro.flush()).strip()


# -----------------------------------------------------------------------------
# Segmentação em frases
# -----------------------------------------------------------------------------
_ABREVIACOES = {
    "sr", "sra", "srta", "dr", "dra", "prof", "profa", "etc", "ex", "p.ex",
    "fig", "art", "av", "r", "nº", "no", "num", "vs", "ltda", "me", "eireli",
    "inc", "ltd", "sr", "sarg", "cel", "gen", "cap", "ten", "min", "max",
    "seg", "ter", "qua", "qui", "sex", "sab", "dom", "jan", "fev", "mar",
    "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez",
}


class SegmentadorFrases:
    """Acumula texto e devolve frases prontas para TTS.

    - não corta em abreviações ("Sr. Silva"), iniciais ("J. Silva") nem em
      decimais ("3.14");
    - espera o próximo chunk quando a pontuação está no fim do buffer, para
      não emitir uma frase antes de saber se é reticências/abreviação;
    - força corte em `max_chars` para o TTS nunca receber um bloco gigante.
    """

    def __init__(self, min_chars: int = 8, max_chars: int = 280) -> None:
        self.min_chars = max(1, int(min_chars))
        self.max_chars = max(60, int(max_chars))
        self._buf = ""

    @property
    def pendente(self) -> str:
        return self._buf

    def _achar_corte(self, inicio: int) -> Optional[int]:
        i, n = inicio, len(self._buf)
        while i < n:
            ch = self._buf[i]
            if ch == "\n":
                return i + 1 if i + 1 < n else None
            if ch in ".!?…":
                j = i + 1
                while j < n and self._buf[j] in ".!?…":
                    j += 1
                if j >= n:
                    return None
                if not self._buf[j].isspace():
                    i = j
                    continue
                if ch == "." and self._eh_abreviacao(i):
                    i = j
                    continue
                return j
            i += 1
        return None

    def _eh_abreviacao(self, pos_ponto: int) -> bool:
        anterior = self._buf[:pos_ponto]
        m = re.search(r"([A-Za-zÀ-ÿ0-9.]+)$", anterior)
        if not m:
            return False
        token = m.group(1).lower().rstrip(".")
        if token in _ABREVIACOES:
            return True
        # Inicial de nome ("J. Silva"), mas não fim de frase ("Eu fui.").
        if len(token) == 1 and token.isalpha():
            return True
        return False

    def feed(self, pedaco: str) -> List[str]:
        if pedaco:
            self._buf += pedaco
        frases: List[str] = []
        busca = 0
        while True:
            corte = self._achar_corte(busca)
            if corte is None:
                break
            candidato = self._buf[:corte].strip()
            if len(candidato) < self.min_chars and len(self._buf) - corte < self.max_chars:
                busca = corte
                continue
            if candidato:
                frases.append(candidato)
            self._buf = self._buf[corte:].lstrip()
            busca = 0

        while len(self._buf) > self.max_chars:
            janela = self._buf[: self.max_chars]
            espaco = janela.rfind(" ")
            corte_forcado = espaco if espaco > self.max_chars // 2 else self.max_chars
            candidato = self._buf[:corte_forcado].strip()
            if candidato:
                frases.append(candidato)
            self._buf = self._buf[corte_forcado:].lstrip()
        return frases

    def flush(self) -> List[str]:
        resto = self._buf.strip()
        self._buf = ""
        if len(resto) <= self.max_chars:
            return [resto] if resto else []
        return dividir_em_blocos(resto, self.max_chars)


def dividir_em_blocos(texto: str, max_chars: int) -> List[str]:
    """Divide um texto grande para um motor de TTS com limite de caracteres."""
    texto = (texto or "").strip()
    if not texto:
        return []
    if max_chars <= 0 or len(texto) <= max_chars:
        return [texto]
    segmentador = SegmentadorFrases(min_chars=1, max_chars=max_chars)
    blocos = segmentador.feed(texto) + segmentador.flush()
    final: List[str] = []
    for bloco in blocos:
        while len(bloco) > max_chars:
            janela = bloco[:max_chars]
            corte = janela.rfind(" ")
            if corte <= max_chars // 2:
                corte = max_chars
            final.append(bloco[:corte].strip())
            bloco = bloco[corte:].strip()
        if bloco:
            final.append(bloco)
    return [b for b in final if b]


def formatar_data_hora(dt) -> str:
    """Data/hora curta para o prompt (não para TTS)."""
    dias = ["segunda-feira", "terça-feira", "quarta-feira", "quinta-feira",
            "sexta-feira", "sábado", "domingo"]
    meses = ["janeiro", "fevereiro", "março", "abril", "maio", "junho",
             "julho", "agosto", "setembro", "outubro", "novembro", "dezembro"]
    return "%s, %d de %s de %d, %02d:%02d" % (
        dias[dt.weekday()], dt.day, meses[dt.month - 1], dt.year, dt.hour, dt.minute
    )
