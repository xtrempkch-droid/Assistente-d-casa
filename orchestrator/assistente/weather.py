"""Clima atual via Open-Meteo, com cache local em /memoria/cache/clima.json.

Por que Open-Meteo?
    Não exige chave de API, tem resposta JSON pequena e é rápido em CPU.
    O orquestrador consulta no máximo a cada `clima.ttl_s` (15 min por
    padrão); falhas de rede usam o último cache (marcado como stale) em vez
    de interromper a resposta.

Uso no pipeline:
    * pergunta sobre clima  -> `para_prompt()` (busca/cache completo);
    * gatilho de espera     -> `descrever_em_cache()` (NUNCA faz rede na
      thread de gatilhos; um gatilho não pode esperar 4 s de HTTP).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Optional

from .config import Config

LOG = logging.getLogger("assistente.clima")

# Códigos WMO usados pelo Open-Meteo.
_DESCRICOES = {
    0: "céu limpo",
    1: "quase limpo",
    2: "parcialmente nublado",
    3: "nublado",
    45: "neblina",
    48: "neblina com geada",
    51: "garoa leve",
    53: "garoa moderada",
    55: "garoa forte",
    56: "garoa congelante leve",
    57: "garoa congelante forte",
    61: "chuva leve",
    63: "chuva moderada",
    65: "chuva forte",
    66: "chuva congelante leve",
    67: "chuva congelante forte",
    71: "neve leve",
    73: "neve moderada",
    75: "neve forte",
    77: "grãos de neve",
    80: "pancadas de chuva leves",
    81: "pancadas de chuva moderadas",
    82: "pancadas de chuva fortes",
    85: "pancadas de neve leves",
    86: "pancadas de neve fortes",
    95: "trovoada",
    96: "trovoada com granizo leve",
    99: "trovoada com granizo forte",
}

_CODIGOS_COM_CHUVA = {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99}


class WeatherClient:
    def __init__(
        self,
        cfg: Config,
        relogio: Callable[[], float] = time.time,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.cfg = cfg
        self._relogio = relogio
        self.log = logger or LOG
        self.caminho_cache = cfg.cache_dir / "clima.json"
        self._lock = threading.Lock()

    # -- cache em arquivo --------------------------------------------------
    def _ler_cache(self) -> Optional[Dict[str, Any]]:
        try:
            dados = json.loads(self.caminho_cache.read_text(encoding="utf-8"))
            return dados if isinstance(dados, dict) else None
        except (OSError, ValueError):
            return None

    def _gravar_cache(self, dados: Dict[str, Any]) -> None:
        try:
            self.cfg.cache_dir.mkdir(parents=True, exist_ok=True)
            temporario = self.caminho_cache.with_name(
                "%s.tmp.%d" % (self.caminho_cache.name, os.getpid())
            )
            temporario.write_text(
                json.dumps(
                    {"buscado_em": int(self._relogio()), "dados": dados},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            os.replace(str(temporario), str(self.caminho_cache))
        except OSError as exc:
            self.log.warning("não foi possível gravar cache de clima: %s", exc)

    def _valido(self, cache: Optional[Dict[str, Any]]) -> bool:
        if not cache or not isinstance(cache.get("dados"), dict):
            return False
        try:
            idade = self._relogio() - float(cache.get("buscado_em", 0))
        except (TypeError, ValueError):
            return False
        dados = cache["dados"]
        try:
            mesma_localidade = (
                abs(float(dados.get("latitude", 0)) - self.cfg.get_float("identidade.latitude", 0)) < 0.05
                and abs(float(dados.get("longitude", 0)) - self.cfg.get_float("identidade.longitude", 0)) < 0.05
            )
        except (TypeError, ValueError):
            mesma_localidade = False
        return idade <= self.cfg.get_float("clima.ttl_s", 900.0) and mesma_localidade

    # -- HTTP --------------------------------------------------------------
    def _buscar_remoto(self) -> Optional[Dict[str, Any]]:
        base = str(self.cfg.get("clima.url", "https://api.open-meteo.com/v1/forecast"))
        params = {
            "latitude": self.cfg.get_float("identidade.latitude", -23.5505),
            "longitude": self.cfg.get_float("identidade.longitude", -46.6333),
            "current": ",".join(
                [
                    "temperature_2m",
                    "relative_humidity_2m",
                    "apparent_temperature",
                    "precipitation",
                    "weather_code",
                    "wind_speed_10m",
                ]
            ),
            "timezone": "auto",
            "temperature_unit": "celsius",
            "wind_speed_unit": "kmh",
            "precipitation_unit": "mm",
        }
        url = base + "?" + urllib.parse.urlencode(params)
        requisicao = urllib.request.Request(
            url,
            headers={
                "User-Agent": str(self.cfg.get("busca_web.user_agent", "AssistenteDeCasa/1.0")),
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(
                requisicao, timeout=self.cfg.get_float("clima.timeout_s", 4.0)
            ) as resposta:
                bruto = json.loads(resposta.read().decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001 - rede é sempre best-effort
            self.log.warning("Open-Meteo indisponível: %s", exc)
            return None

        atual = bruto.get("current") if isinstance(bruto, dict) else None
        if not isinstance(atual, dict):
            self.log.warning("Open-Meteo sem bloco 'current'")
            return None

        try:
            codigo = int(atual.get("weather_code", -1))
        except (TypeError, ValueError):
            codigo = -1
        return {
            "latitude": self.cfg.get_float("identidade.latitude", -23.5505),
            "longitude": self.cfg.get_float("identidade.longitude", -46.6333),
            "cidade": str(self.cfg.get("identidade.cidade", "casa")),
            "temperatura": _arredondar(atual.get("temperature_2m")),
            "aparente": _arredondar(atual.get("apparent_temperature")),
            "umidade": _arredondar(atual.get("relative_humidity_2m")),
            "precipitacao": _arredondar(atual.get("precipitation"), casas=1),
            "vento": _arredondar(atual.get("wind_speed_10m")),
            "codigo": codigo,
            "descricao": _DESCRICOES.get(codigo, "tempo indefinido"),
            "atualizado_em": int(self._relogio()),
        }

    # -- API pública -------------------------------------------------------
    def obter(self, forcar: bool = False) -> Optional[Dict[str, Any]]:
        with self._lock:
            cache = self._ler_cache()
            if not forcar and self._valido(cache):
                return dict(cache["dados"])
            dados = self._buscar_remoto()
            if dados is not None:
                self._gravar_cache(dados)
                return dados
            if cache and isinstance(cache.get("dados"), dict):
                self.log.info("usando clima em cache (stale)")
                antigos = dict(cache["dados"])
                antigos["stale"] = True
                return antigos
            return None

    def descrever(self, dados: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        dados = dados or self.obter()
        if not dados:
            return None
        temperatura = dados.get("temperatura")
        if temperatura is None:
            return None
        descricao = str(dados.get("descricao") or "tempo indefinido")
        try:
            chuva = float(dados.get("precipitacao") or 0) > 0
        except (TypeError, ValueError):
            chuva = False
        try:
            if int(dados.get("codigo") or -1) in _CODIGOS_COM_CHUVA:
                chuva = True
        except (TypeError, ValueError):
            pass
        return {
            "cidade": dados.get("cidade") or self.cfg.get("identidade.cidade", "casa"),
            "temperatura": int(round(float(temperatura))),
            "aparente": dados.get("aparente"),
            "descricao": descricao,
            "chuva": chuva,
            "vento": dados.get("vento"),
            "umidade": dados.get("umidade"),
            "stale": bool(dados.get("stale")),
        }

    def descrever_em_cache(self) -> Optional[Dict[str, Any]]:
        """Somente leitura do cache válido, sem rede (para gatilhos)."""
        cache = self._ler_cache()
        if not self._valido(cache):
            return None
        return self.descrever(cache.get("dados"))

    def frase_curta(self) -> Optional[str]:
        info = self.descrever_em_cache()
        if not info:
            return None
        return "%d graus, %s" % (info["temperatura"], info["descricao"])

    def para_prompt(self) -> str:
        info = self.descrever()
        if not info:
            return ""
        complemento = ", chuva" if info["chuva"] else ""
        atraso = " (cache antigo)" if info["stale"] else ""
        return (
            "Clima agora em %s: %d graus, %s%s%s. Fonte: Open-Meteo."
            % (info["cidade"], info["temperatura"], info["descricao"], complemento, atraso)
        )


def _arredondar(valor: Any, casas: int = 0) -> Optional[float]:
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return None
    return round(numero, casas) if casas else int(round(numero))
