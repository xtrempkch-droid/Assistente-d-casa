"""Síntese de voz com dois modos de motor, cache e fallback por RTF.

Por que HTTP para Kokoro?
    O orquestrador é stdlib puro: não pode carregar ONNX Runtime via pip. A
    forma limpa de usar Kokoro-82M (pesos ONNX) é um serviço local persistente
    (systemd, preso aos núcleos 8-10) que mantém o modelo carregado e expõe
    um endpoint compatível com OpenAI `/v1/audio/speech`. O cliente abaixo só
    fala HTTP — modelo quente, latência baixa, zero dependência Python.

Por que comando para Piper?
    Piper distribui um binário nativo rápido. Uma chamada por frase é
    aceitável (carrega o ONNX em ~100-300 ms) e serve como fallback quando o
    serviço Kokoro está fora ou o RTF dele passa do limite.

RTF (real-time factor) = tempo_de_síntese / duração_do_áudio. Quanto menor,
melhor. O AGENTS.md fala em "fallback se RTF < 1,0"; a leitura fisicamente
coerente é "fallback se o motor não conseguir acompanhar o tempo real", ou
seja, RTF >= `tts.rtf_max` (padrão 1,0). O código registra o RTF medido em
cada áudio para você ajustar com dados de bancada.

Cache:
    /memoria/audio/<2 primeiros do hash>/<hash>.wav + linha em `audios`.
    O hash inclui texto, motor, voz e a assinatura do comando/URL, então
    trocar o modelo do Piper ou apontar para outro servidor invalida o cache.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import Config
from .db import Database, agora_epoch
from .text_utils import dividir_em_blocos

LOG = logging.getLogger("assistente.tts")
VERSAO_CACHE = "v1"


class ErroTTS(RuntimeError):
    """Falha de síntese; o pipeline tenta o próximo motor."""


@dataclass
class AudioPronto:
    caminho: Path
    duracao_ms: int
    engine: str
    voz: str
    rtf: float
    cache: bool
    bytes: int


class SintetizadorTTS:
    def __init__(
        self,
        cfg: Config,
        db: Database,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.cfg = cfg
        self.db = db
        self.log = logger or LOG
        self.audio_dir = cfg.audio_dir
        self.tmp_dir = cfg.tmp_dir
        self.max_chars = cfg.get_int("tts.max_chars_por_sintese", 320)
        self._lock = threading.Lock()
        self._taskset = shutil.which("taskset")
        # O perfil de CPU gravado no build (etc/assistente/cpu.env) tem
        # precedência sobre config.json: assim trocar o hardware não exige
        # editar dois arquivos.
        self._afinidade = os.environ.get("ASSISTENTE_TTS_CPUS") or str(
            cfg.get("tts.cpu_affinity", "") or ""
        )
        self._engines = self._carregar_motores()
        self._sinteses = 0
        self._disponibilidade: Dict[str, Tuple[float, bool]] = {}
        if self._engines:
            self.log.info(
                "motores TTS configurados: %s",
                ", ".join("%s(%s)" % (e["nome"], e["modo"]) for e in self._engines),
            )
        else:
            self.log.warning("nenhum motor de TTS habilitado; o assistente responderá só texto")

    @property
    def disponivel(self) -> bool:
        return bool(self._engines)

    @property
    def motores(self) -> List[str]:
        return [e["nome"] for e in self._engines]

    def _carregar_motores(self) -> List[Dict[str, Any]]:
        secao = self.cfg.secao("tts")
        primario = str(secao.get("motor_primario", "kokoro"))
        fallback = str(secao.get("fallback", "piper"))
        definicoes = secao.get("engines") or {}
        motores: List[Dict[str, Any]] = []
        vistos = set()
        for nome in (primario, fallback):
            if not nome or nome in vistos:
                continue
            spec = definicoes.get(nome)
            if not isinstance(spec, dict) or not spec.get("enabled", True):
                continue
            modo = str(spec.get("modo", "command")).lower()
            if modo == "command" and not spec.get("command"):
                self.log.warning("motor %s sem 'command'; ignorado", nome)
                continue
            if modo == "http" and not spec.get("url"):
                self.log.warning("motor %s sem 'url'; ignorado", nome)
                continue
            voz = str(spec.get("voice") or (secao.get("voz") if nome == primario else ""))
            motor = {
                "nome": nome,
                "modo": modo,
                "voz": voz,
                "url": str(spec.get("url", "")),
                "modelo": str(spec.get("model", nome)),
                "comando": list(spec.get("command") or []),
                "entrada": str(spec.get("input", "file")),
                "timeout": float(spec.get("timeout_s", secao.get("timeout_s", 30))),
                "rtf_max": float(spec.get("rtf_max", secao.get("rtf_max", 1.0))),
                "payload_extra": spec.get("payload_extra") or {},
                "assinatura": hashlib.sha256(
                    json.dumps(spec, sort_keys=True, ensure_ascii=False).encode("utf-8")
                ).hexdigest()[:16],
            }
            motores.append(motor)
            vistos.add(nome)
        return motores

    # -- API pública -------------------------------------------------------
    def sintetizar(self, texto: str, voz: Optional[str] = None) -> AudioPronto:
        texto = " ".join((texto or "").split())
        if not texto:
            raise ErroTTS("texto vazio")
        if not self._engines:
            raise ErroTTS("nenhum motor de TTS configurado")

        # 1) cache do motor primário (ou de um fallback já usado antes)
        for motor in self._engines:
            pronto = self._cache_obter(motor, texto, voz)
            if pronto is not None:
                self.log.debug("TTS cache HIT (%s): %s", motor["nome"], texto[:50])
                return pronto

        # 2) renderiza e escolhe o menor RTF que atenda ao limite
        tentativas: List[AudioPronto] = []
        vencedor: Optional[AudioPronto] = None
        for motor in self._engines:
            if not self._motor_pronto(motor):
                self.log.debug("TTS %s indisponível; pulando", motor["nome"])
                continue
            try:
                pronto = self._renderizar(motor, texto, voz)
            except ErroTTS as exc:
                self.log.warning("TTS %s falhou: %s", motor["nome"], exc)
                continue
            tentativas.append(pronto)
            if pronto.rtf <= motor["rtf_max"]:
                vencedor = pronto
                break
            self.log.warning(
                "TTS %s com RTF %.2f (> %.2f); tentando fallback",
                motor["nome"], pronto.rtf, motor["rtf_max"],
            )
        if vencedor is None and tentativas:
            vencedor = min(tentativas, key=lambda t: t.rtf)
            self.log.warning(
                "nenhum motor atingiu o RTF alvo; usando %s (RTF %.2f)",
                vencedor.engine, vencedor.rtf,
            )
        if vencedor is None:
            raise ErroTTS("todos os motores de TTS falharam")

        self._cache_guardar(vencedor, texto)
        # Descarta áudios não escolhidos para não sujar o cache em disco.
        for tentativa in tentativas:
            if tentativa is not vencedor and tentativa.caminho != vencedor.caminho:
                try:
                    tentativa.caminho.unlink()
                except OSError:
                    pass
        self._sinteses += 1
        if self._sinteses % 200 == 0:
            self.limpar_cache()
        return vencedor

    # -- disponibilidade ---------------------------------------------------
    def _motor_pronto(self, motor: Dict[str, Any], ttl: float = 10.0) -> bool:
        """Checagem rápida para não esperar 30 s de timeout por frase.

        HTTP: conexão TCP em 0,6 s (o serviço pode estar subindo; tenta de novo
        depois). Comando: o executável existe? O resultado fica em cache por
        `ttl` segundos para não repetir a checagem a cada frase.
        """
        agora = time.monotonic()
        cache = self._disponibilidade.get(motor["nome"])
        if cache is not None and agora - cache[0] < ttl:
            return cache[1]

        pronto = False
        if motor["modo"] == "http":
            try:
                partes = urllib.parse.urlsplit(motor["url"])
                host = partes.hostname or "127.0.0.1"
                porta = partes.port or (443 if partes.scheme == "https" else 80)
                with socket.create_connection((host, porta), timeout=0.6):
                    pronto = True
            except OSError:
                pronto = False
        else:
            comando = motor.get("comando") or []
            alvo = str(comando[0]) if comando else ""
            pronto = bool(alvo) and (
                Path(alvo).exists() or shutil.which(alvo) is not None
            )
        self._disponibilidade[motor["nome"]] = (agora, pronto)
        return pronto

    # -- cache -------------------------------------------------------------
    def _voz_efetiva(self, motor: Dict[str, Any], voz: Optional[str]) -> str:
        return voz or motor["voz"] or str(self.cfg.get("tts.voz", ""))

    def _hash(self, motor: Dict[str, Any], texto: str, voz: Optional[str]) -> str:
        base = "|".join(
            [
                motor["nome"],
                self._voz_efetiva(motor, voz),
                motor["assinatura"],
                # Texto exato (só whitespace normalizado): acentos e pontuação
                # mudam a prosódia e NÃO podem compartilhar o mesmo áudio.
                " ".join(texto.split()),
                VERSAO_CACHE,
            ]
        )
        return hashlib.sha256(base.encode("utf-8")).hexdigest()

    def _cache_obter(
        self, motor: Dict[str, Any], texto: str, voz: Optional[str]
    ) -> Optional[AudioPronto]:
        chave = self._hash(motor, texto, voz)
        linha = self.db.consultar_um("SELECT * FROM audios WHERE hash = ?", (chave,))
        if linha is None:
            return None
        caminho = Path(linha["caminho"])
        if not caminho.is_file():
            self.db.executar_contagem("DELETE FROM audios WHERE hash = ?", (chave,))
            return None
        self.db.executar(
            "UPDATE audios SET hits = hits + 1, ultimo_acesso = ? WHERE hash = ?",
            (agora_epoch(), chave),
        )
        return AudioPronto(
            caminho=caminho,
            duracao_ms=int(linha["duracao_ms"] or 0),
            engine=str(linha["engine"]),
            voz=str(linha["voz"] or ""),
            rtf=float(linha["rtf"] or 0.0),
            cache=True,
            bytes=int(linha["bytes"] or caminho.stat().st_size),
        )

    def _cache_guardar(self, pronto: AudioPronto, texto: str) -> None:
        # Recalcula a chave com o motor/voz efetivamente usados.
        motor = next(
            (m for m in self._engines if m["nome"] == pronto.engine),
            None,
        )
        if motor is None:
            return
        chave = self._hash(motor, texto, pronto.voz or None)
        self.db.executar(
            """
            INSERT INTO audios
                (hash, texto, engine, voz, caminho, duracao_ms, bytes, rtf,
                 criado_em, ultimo_acesso, hits)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(hash) DO UPDATE SET
                caminho = excluded.caminho,
                duracao_ms = excluded.duracao_ms,
                bytes = excluded.bytes,
                rtf = excluded.rtf,
                ultimo_acesso = excluded.ultimo_acesso
            """,
            (
                chave,
                texto,
                pronto.engine,
                pronto.voz,
                str(pronto.caminho),
                pronto.duracao_ms,
                pronto.bytes,
                pronto.rtf,
                agora_epoch(),
                agora_epoch(),
            ),
        )

    # -- renderização ------------------------------------------------------
    def _renderizar(self, motor: Dict[str, Any], texto: str, voz: Optional[str]) -> AudioPronto:
        blocos = dividir_em_blocos(texto, self.max_chars) or [texto]
        voz_efetiva = self._voz_efetiva(motor, voz)
        chave = self._hash(motor, texto, voz_efetiva)
        destino = self.audio_dir / chave[:2] / (chave + ".wav")
        destino.parent.mkdir(parents=True, exist_ok=True)

        trabalho = Path(tempfile.mkdtemp(prefix="tts-", dir=str(self.tmp_dir)))
        try:
            arquivos: List[Path] = []
            inicio = time.monotonic()
            for indice, bloco in enumerate(blocos):
                saida = trabalho / ("bloco-%03d.wav" % indice)
                self._executar_motor(motor, bloco, saida, voz_efetiva)
                arquivos.append(saida)
            decorrido = time.monotonic() - inicio

            if len(arquivos) == 1:
                final = arquivos[0]
            else:
                final = trabalho / "final.wav"
                _concatenar_wavs(arquivos, final)

            duracao_ms, taxa, canais = _medir_wav(final)
            if duracao_ms <= 0:
                raise ErroTTS("WAV gerado com duração zero")
            temporario = destino.with_name(destino.name + ".tmp.%d" % os.getpid())
            shutil.copyfile(str(final), str(temporario))
            os.replace(str(temporario), str(destino))
            rtf = decorrido / max(duracao_ms / 1000.0, 0.001)
            tamanho = destino.stat().st_size
            self.log.debug(
                "TTS %s: %.2fs de áudio em %.2fs (RTF %.2f, %d Hz, %d canais)",
                motor["nome"], duracao_ms / 1000.0, decorrido, rtf, taxa, canais,
            )
            return AudioPronto(
                caminho=destino,
                duracao_ms=duracao_ms,
                engine=motor["nome"],
                voz=voz_efetiva,
                rtf=rtf,
                cache=False,
                bytes=tamanho,
            )
        finally:
            shutil.rmtree(str(trabalho), ignore_errors=True)

    def _executar_motor(
        self, motor: Dict[str, Any], texto: str, saida: Path, voz: str
    ) -> None:
        if motor["modo"] == "http":
            self._executar_http(motor, texto, saida, voz)
        else:
            self._executar_comando(motor, texto, saida, voz)
        if not saida.is_file() or saida.stat().st_size < 44:
            raise ErroTTS("motor %s não produziu WAV válido" % motor["nome"])
        with open(str(saida), "rb") as fh:
            cabecalho = fh.read(12)
        if not (cabecalho.startswith(b"RIFF") and cabecalho[8:12] == b"WAVE"):
            raise ErroTTS("saída de %s não é RIFF/WAVE" % motor["nome"])

    def _executar_http(
        self, motor: Dict[str, Any], texto: str, saida: Path, voz: str
    ) -> None:
        payload: Dict[str, Any] = {
            "model": motor["modelo"],
            "input": texto,
            "voice": voz,
            "response_format": "wav",
        }
        if isinstance(motor.get("payload_extra"), dict):
            for chave, valor in motor["payload_extra"].items():
                payload.setdefault(chave, valor)
        requisicao = urllib.request.Request(
            motor["url"],
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "audio/wav",
                "User-Agent": "AssistenteDeCasa/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(requisicao, timeout=motor["timeout"]) as resposta:
                if int(resposta.status) != 200:
                    raise ErroTTS("HTTP %d do servidor TTS" % int(resposta.status))
                dados = resposta.read()
        except urllib.error.HTTPError as exc:
            detalhe = exc.read(600).decode("utf-8", "replace")
            raise ErroTTS("HTTP %d do TTS: %s" % (exc.code, detalhe[:300]))
        except urllib.error.URLError as exc:
            raise ErroTTS("servidor TTS inacessível (%s): %s" % (motor["url"], exc.reason))
        except (TimeoutError, socket.timeout):
            raise ErroTTS("timeout de %.1fs no servidor TTS" % motor["timeout"])
        except OSError as exc:
            raise ErroTTS("falha de rede no servidor TTS: %s" % exc)
        if len(dados) < 44:
            raise ErroTTS("resposta HTTP do TTS curta demais (%d bytes)" % len(dados))
        saida.write_bytes(dados)

    def _executar_comando(
        self, motor: Dict[str, Any], texto: str, saida: Path, voz: str
    ) -> None:
        comando = [str(parte) for parte in motor["comando"]]
        if not comando:
            raise ErroTTS("comando vazio para %s" % motor["nome"])
        texto_arquivo = saida.with_suffix(".txt")
        texto_arquivo.write_text(texto, encoding="utf-8")
        substituicoes = {
            "{text_file}": str(texto_arquivo),
            "{out_wav}": str(saida),
            "{voice}": voz,
            "{lang}": str(self.cfg.get("tts.idioma", "pt-br")),
            "{sample_rate}": str(self.cfg.get_int("tts.sample_rate", 24000)),
            "{model}": str(motor["modelo"]),
        }
        for indice, parte in enumerate(comando):
            for marcador, valor in substituicoes.items():
                parte = parte.replace(marcador, valor)
            comando[indice] = parte

        prefixo = []
        if self._taskset and self._afinidade:
            prefixo = [self._taskset, "-c", self._afinidade]
        comando = prefixo + comando

        entrada = None
        if motor["entrada"] == "stdin":
            entrada = texto.encode("utf-8")
        try:
            processo = subprocess.run(
                comando,
                input=entrada,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=motor["timeout"],
                check=False,
            )
        except FileNotFoundError:
            raise ErroTTS("executável não encontrado: %s" % comando[0])
        except subprocess.TimeoutExpired:
            raise ErroTTS("timeout de %.1fs em %s" % (motor["timeout"], motor["nome"]))
        if processo.returncode != 0:
            erro = (processo.stderr or b"").decode("utf-8", "replace")[-400:]
            raise ErroTTS(
                "%s retornou %d: %s" % (motor["nome"], processo.returncode, erro.strip())
            )

    # -- manutenção --------------------------------------------------------
    def limpar_cache(self, max_mb: Optional[int] = None, max_dias: Optional[int] = None) -> int:
        max_mb = int(max_mb if max_mb is not None else self.cfg.get_int("cache.audios_max_mb", 512))
        max_dias = int(max_dias if max_dias is not None else self.cfg.get_int("cache.ttl_audios_dias", 90))
        removidos = 0
        if max_dias > 0:
            corte = agora_epoch() - max_dias * 86400
            linhas = self.db.consultar(
                "SELECT hash, caminho FROM audios WHERE criado_em < ?", (corte,)
            )
            for linha in linhas:
                _apagar_seguro(Path(linha["caminho"]), self.audio_dir)
                self.db.executar_contagem("DELETE FROM audios WHERE hash = ?", (linha["hash"],))
                removidos += 1
        if max_mb > 0:
            limite = max_mb * 1024 * 1024
            total = int(self.db.escalar("SELECT COALESCE(SUM(bytes),0) FROM audios", (), 0) or 0)
            while total > limite:
                linhas = self.db.consultar(
                    """
                    SELECT hash, caminho, bytes FROM audios
                    ORDER BY COALESCE(ultimo_acesso, criado_em) ASC LIMIT 50
                    """
                )
                if not linhas:
                    break
                for linha in linhas:
                    _apagar_seguro(Path(linha["caminho"]), self.audio_dir)
                    self.db.executar_contagem("DELETE FROM audios WHERE hash = ?", (linha["hash"],))
                    total -= int(linha["bytes"] or 0)
                    removidos += 1
                    if total <= limite:
                        break
        if removidos:
            self.log.info("cache de áudio podado: %d arquivos", removidos)
        return removidos

    def diagnostico(self) -> List[Dict[str, Any]]:
        """Estado de cada motor sem sintetizar (usado por doctor/stats)."""
        resultado: List[Dict[str, Any]] = []
        for motor in self._engines:
            item: Dict[str, Any] = {"nome": motor["nome"], "modo": motor["modo"], "ok": False}
            if motor["modo"] == "http":
                item["alvo"] = motor["url"]
                try:
                    partes = urllib.parse.urlsplit(motor["url"])
                    host = partes.hostname or "127.0.0.1"
                    porta = partes.port or (443 if partes.scheme == "https" else 80)
                    with socket.create_connection((host, porta), timeout=0.7):
                        item["ok"] = True
                except OSError as exc:
                    item["erro"] = str(exc)
            else:
                comando = motor.get("comando") or []
                alvo = str(comando[0]) if comando else ""
                item["alvo"] = alvo
                item["ok"] = bool(alvo) and (
                    Path(alvo).exists() or shutil.which(alvo) is not None
                )
                if not item["ok"]:
                    item["erro"] = "executável não encontrado"
            resultado.append(item)
        return resultado

    def estatisticas(self) -> Dict[str, Any]:
        total = int(self.db.escalar("SELECT COUNT(*) FROM audios", (), 0) or 0)
        bytes_totais = int(self.db.escalar("SELECT COALESCE(SUM(bytes),0) FROM audios", (), 0) or 0)
        hits = int(self.db.escalar("SELECT COALESCE(SUM(hits),0) FROM audios", (), 0) or 0)
        rtf = self.db.escalar("SELECT AVG(rtf) FROM audios", (), None)
        return {
            "disponivel": self.disponivel,
            "motores": self.motores,
            "diagnostico": self.diagnostico(),
            "audios_cache": total,
            "cache_mb": round(bytes_totais / 1048576.0, 1),
            "hits": hits,
            "rtf_medio": round(float(rtf), 3) if rtf is not None else None,
        }


def _medir_wav(caminho: Path):
    try:
        with wave.open(str(caminho), "rb") as wav:
            quadros = wav.getnframes()
            taxa = wav.getframerate()
            canais = wav.getnchannels()
            duracao_ms = int(round(quadros * 1000.0 / taxa)) if taxa else 0
            return duracao_ms, taxa, canais
    except (wave.Error, EOFError, OSError) as exc:
        raise ErroTTS("WAV inválido: %s" % exc)


def _concatenar_wavs(arquivos: List[Path], destino: Path) -> None:
    parametros = None
    pedacos = []
    for arquivo in arquivos:
        with wave.open(str(arquivo), "rb") as wav:
            atual = (wav.getnchannels(), wav.getsampwidth(), wav.getframerate())
            if parametros is None:
                parametros = atual
            elif atual != parametros:
                raise ErroTTS("blocos de TTS com formatos diferentes: %s != %s" % (atual, parametros))
            pedacos.append(wav.readframes(wav.getnframes()))
    if parametros is None:
        raise ErroTTS("nenhum bloco para concatenar")
    with wave.open(str(destino), "wb") as saida:
        saida.setnchannels(parametros[0])
        saida.setsampwidth(parametros[1])
        saida.setframerate(parametros[2])
        for pedaco in pedacos:
            saida.writeframes(pedaco)


def _apagar_seguro(caminho: Path, raiz: Path) -> None:
    try:
        resolvido = caminho.resolve()
        raiz_resolvida = raiz.resolve()
        if raiz_resolvida in resolvido.parents:
            resolvido.unlink()
    except OSError:
        pass
