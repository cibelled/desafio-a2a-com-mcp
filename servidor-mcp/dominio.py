"""Regras de sala e de politica de uso, sem nada de protocolo.

Os dados vem de `dados/`, resolvido a partir da raiz do repositorio (e nao do
cwd). As reservas ficam em memoria: as criadas durante a execucao valem para
as consultas seguintes do mesmo processo e somem no restart.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
DADOS = RAIZ / "dados"

FUSO = timezone(timedelta(hours=-3))
ABERTURA = time(8, 0)
FECHAMENTO = time(20, 0)
DURACAO_MAXIMA = timedelta(hours=2)

ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"


class ErroDeRegra(Exception):
    """Violacao de regra de negocio. A mensagem e a exata do enunciado."""


@dataclass
class Reserva:
    id: str
    sala: str
    inicio: str
    fim: str
    responsavel: str


def _ler_json(nome: str) -> list[dict]:
    return json.loads((DADOS / nome).read_text(encoding="utf-8"))


SALAS: dict[str, dict] = {s["id"]: s for s in _ler_json("salas.json")}
POLITICA_TEXTO = (DADOS / "politica-de-uso.md").read_text(encoding="utf-8")
POLITICA_VERSAO = POLITICA_TEXTO.splitlines()[0].split(":", 1)[1].strip()

_reservas: list[Reserva] = [Reserva(**r) for r in _ler_json("reservas.json")]


def _parse(valor: str, campo: str) -> datetime:
    try:
        # fromisoformat do 3.10 nao aceita o sufixo Z.
        dt = datetime.fromisoformat(valor.replace("Z", "+00:00"))
    except ValueError:
        raise ErroDeRegra(f"Data invalida em {campo}: {valor}") from None
    # Sem offset, vale o horario de Sao Paulo, que e o da politica.
    return dt.replace(tzinfo=FUSO) if dt.tzinfo is None else dt.astimezone(FUSO)


def _na_janela(dt: datetime) -> bool:
    return ABERTURA <= dt.timetz().replace(tzinfo=None) <= FECHAMENTO


def validar(sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
    """Valida sala e politica, na ordem: sala, intervalo, janela, duracao."""
    if sala not in SALAS:
        raise ErroDeRegra(f"Sala inexistente: {sala}")
    ini, fi = _parse(inicio, "inicio"), _parse(fim, "fim")
    if fi <= ini:
        raise ErroDeRegra(ERRO_INTERVALO)
    if not (_na_janela(ini) and _na_janela(fi)):
        raise ErroDeRegra(ERRO_JANELA)
    if fi - ini > DURACAO_MAXIMA:
        raise ErroDeRegra(ERRO_DURACAO)
    return ini, fi


def conflitos(sala: str, ini: datetime, fi: datetime) -> list[Reserva]:
    return [
        r
        for r in _reservas
        if r.sala == sala and _parse(r.inicio, "inicio") < fi and ini < _parse(r.fim, "fim")
    ]


def alternativas(sala: str, ini: datetime, fi: datetime, limite: int = 3) -> list[str]:
    """Salas livres no intervalo com capacidade >= a da pedida (exceto ela),
    por capacidade crescente e, no empate, por id."""
    minima = SALAS[sala]["capacidade"]
    livres = [
        s
        for s in SALAS.values()
        if s["id"] != sala and s["capacidade"] >= minima and not conflitos(s["id"], ini, fi)
    ]
    livres.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in livres[:limite]]


def _proximo_id() -> str:
    maior = max((int(r.id.rsplit("-", 1)[1]) for r in _reservas), default=0)
    return f"res-{maior + 1:04d}"


def criar_reserva(sala: str, ini: datetime, fi: datetime, responsavel: str) -> Reserva:
    reserva = Reserva(_proximo_id(), sala, ini.isoformat(), fi.isoformat(), responsavel)
    _reservas.append(reserva)
    return reserva


def como_dict(reserva: Reserva) -> dict:
    return asdict(reserva)
