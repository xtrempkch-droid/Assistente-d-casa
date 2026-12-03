"""Relógio local, datas por extenso e eventos comemorativos.

O sistema operacional é configurado com TZ=America/Sao_Paulo; ainda assim,
usamos zoneinfo quando disponível para respeitar `identidade.timezone` mesmo
em bancada. Se faltar tzdata, caímos para o relógio local sem quebrar.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

from .text_utils import numero_para_palavras

_MESES = [
    "janeiro", "fevereiro", "março", "abril", "maio", "junho",
    "julho", "agosto", "setembro", "outubro", "novembro", "dezembro",
]
_SEMANA = [
    "segunda-feira", "terça-feira", "quarta-feira", "quinta-feira",
    "sexta-feira", "sábado", "domingo",
]


def agora(cfg: Optional[Any] = None) -> datetime:
    nome_tz = "America/Sao_Paulo"
    if cfg is not None:
        nome_tz = str(cfg.get("identidade.timezone", nome_tz))
    try:
        from zoneinfo import ZoneInfo  # Python 3.9+

        return datetime.now(ZoneInfo(nome_tz))
    except Exception:
        return datetime.now().astimezone()


def data_extenso(dt: datetime) -> str:
    return "%d de %s de %d" % (dt.day, _MESES[dt.month - 1], dt.year)


def data_curta(dt: datetime) -> str:
    return dt.strftime("%d/%m/%Y")


def dia_da_semana(dt: datetime) -> str:
    return _SEMANA[dt.weekday()]


def hora_por_extenso(dt: datetime) -> str:
    """Hora falada em PT-BR (para regra rápida, sem LLM)."""
    if dt.hour == 0 and dt.minute == 0:
        return "É meia-noite."
    if dt.hour == 12 and dt.minute == 0:
        return "É meio-dia."
    hora = "uma" if dt.hour == 1 else ("duas" if dt.hour == 2 else numero_para_palavras(dt.hour))
    if dt.minute == 0:
        return "São %s horas." % hora
    minuto = "um" if dt.minute == 1 else numero_para_palavras(dt.minute)
    return "São %s horas e %s minutos." % (hora, minuto)


def descricao_para_prompt(dt: datetime) -> str:
    return "%s, %s, %02d:%02d" % (
        dia_da_semana(dt), data_extenso(dt), dt.hour, dt.minute
    )


def faixa_do_dia(dt: datetime, faixas: Dict[str, Any]) -> str:
    """Retorna a faixa configurada (manha/tarde/noite/madrugada)."""
    hora = dt.hour
    if isinstance(faixas, dict):
        for nome, limites in faixas.items():
            try:
                inicio, fim = int(limites[0]), int(limites[1])
            except (TypeError, ValueError, IndexError):
                continue
            if inicio <= hora < fim:
                return str(nome)
    if 5 <= hora < 12:
        return "manha"
    if 12 <= hora < 18:
        return "tarde"
    if 18 <= hora < 24:
        return "noite"
    return "madrugada"


def _md(dt: datetime) -> int:
    return dt.month * 100 + dt.day


def _no_periodo(dt: datetime, de: Any, ate: Any) -> bool:
    try:
        inicio = int(de[0]) * 100 + int(de[1])
        fim = int(ate[0]) * 100 + int(ate[1])
    except (TypeError, ValueError, IndexError):
        return False
    hoje = _md(dt)
    if inicio <= fim:
        return inicio <= hoje <= fim
    return hoje >= inicio or hoje <= fim


def evento_do_dia(dt: datetime, datas: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Primeiro evento aplicável de datas.json (fixas ou períodos).

    Retorna {"nome": str, "frases": [str], "tipo": "fixa"|"periodo"} ou None.
    """
    if not isinstance(datas, dict):
        return None
    for evento in datas.get("fixas", []) or []:
        if not isinstance(evento, dict):
            continue
        try:
            mes, dia = int(evento.get("mes")), int(evento.get("dia"))
        except (TypeError, ValueError):
            continue
        ano = evento.get("ano")
        if ano is not None:
            try:
                if int(ano) != dt.year:
                    continue
            except (TypeError, ValueError):
                pass
        if (dt.month, dt.day) == (mes, dia):
            frases = [str(f) for f in (evento.get("frases") or []) if str(f).strip()]
            return {
                "nome": str(evento.get("nome") or "data especial"),
                "frases": frases,
                "tipo": "fixa",
            }
    for periodo in datas.get("periodos", []) or []:
        if not isinstance(periodo, dict):
            continue
        if _no_periodo(dt, periodo.get("de"), periodo.get("ate")):
            frases = [str(f) for f in (periodo.get("frases") or []) if str(f).strip()]
            return {
                "nome": str(periodo.get("nome") or "período especial"),
                "frases": frases,
                "tipo": "periodo",
            }
    return None
