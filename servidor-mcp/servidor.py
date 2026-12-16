"""Servidor MCP "central-de-salas": Streamable HTTP, stateless, em /mcp.

    python servidor-mcp/servidor.py          # porta 7301, ou MCP_PORT
"""

from __future__ import annotations

import json
import os
import socket
import sys

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel
from starlette.types import ASGIApp, Receive, Scope, Send

import dominio
from dominio import ErroDeRegra

HOST = os.environ.get("MCP_HOST", "127.0.0.1")
PORTA = int(os.environ.get("MCP_PORT", "7301"))

mcp = MCPServer("central-de-salas", version="1.0.0")


class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


def _validar(sala: str, inicio: str, fim: str):
    # ToolError vira resultado com isError: true, e nao erro de protocolo.
    try:
        return dominio.validar(sala, inicio, fim)
    except ErroDeRegra as e:
        raise ToolError(str(e)) from None


@mcp.tool()
async def listar_salas() -> ListaDeSalas:
    """Lista todas as salas com capacidade e recursos."""
    return ListaDeSalas(salas=[SalaOut(**s) for s in dominio.SALAS.values()])


@mcp.tool()
async def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    """Diz se uma sala esta livre no intervalo, e quais reservas conflitam."""
    ini, fi = _validar(sala, inicio, fim)
    em_conflito = dominio.conflitos(sala, ini, fi)
    return Disponibilidade(
        sala=sala,
        livre=not em_conflito,
        conflitos=[ConflitoOut(**dominio.como_dict(r)) for r in em_conflito],
    )


@mcp.tool()
async def reservar_sala(sala: str, inicio: str, fim: str, responsavel: str) -> ReservaOut:
    """Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar."""
    ini, fi = _validar(sala, inicio, fim)
    if dominio.conflitos(sala, ini, fi):
        # Provisorio: o MRTR (input_required com alternativas) entra na proxima etapa.
        raise ToolError("Conflito: a sala ja esta reservada nesse intervalo")
    # Sem await entre a checagem e a escrita: nenhuma outra corrotina intercala.
    reserva = dominio.criar_reserva(sala, ini, fi, responsavel)
    return ReservaOut(
        reserva=reserva.id,
        sala=reserva.sala,
        inicio=reserva.inicio,
        fim=reserva.fim,
        responsavel=reserva.responsavel,
        politica=dominio.POLITICA_VERSAO,
    )


@mcp.resource("politica://uso", name="politica-de-uso", mime_type="text/markdown")
def politica_de_uso() -> str:
    """Politica de uso das salas. A primeira linha declara a versao."""
    return dominio.POLITICA_TEXTO


def _registrar(corpo: bytes) -> None:
    """Uma linha no stderr por request: metodo, id, traceparent (e a tool ou a uri, quando houver)."""
    try:
        msg = json.loads(corpo)
    except ValueError:
        print("[mcp] request com corpo que nao e JSON", file=sys.stderr, flush=True)
        return
    if not isinstance(msg, dict):
        print("[mcp] request com corpo que nao e um objeto JSON-RPC", file=sys.stderr, flush=True)
        return
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
    linha = f"[mcp] metodo={msg.get('method')} id={json.dumps(msg.get('id'))} traceparent={meta.get('traceparent', '-')}"
    if msg.get("method") == "tools/call":
        linha += f" tool={params.get('name')}"
    elif msg.get("method") == "resources/read":
        linha += f" uri={params.get('uri')}"
    print(linha, file=sys.stderr, flush=True)


class LogDeRequests:
    """Middleware ASGI: registra o request antes de o SDK validar qualquer coisa.

    Fica fora do SDK de proposito: as rejeicoes de envelope (_meta incompleto,
    header divergente) acontecem antes do middleware do MCPServer e nao
    passariam por ele.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        partes: list[bytes] = []
        while True:
            evento = await receive()
            if evento["type"] != "http.request":
                break
            partes.append(evento.get("body", b""))
            if not evento.get("more_body"):
                break
        corpo = b"".join(partes)
        _registrar(corpo)

        entregue = False

        async def reenviar() -> dict:
            nonlocal entregue
            if not entregue:
                entregue = True
                return {"type": "http.request", "body": corpo, "more_body": False}
            return await receive()

        await self.app(scope, reenviar, send)


app = LogDeRequests(
    mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True, host=HOST)
)


def _sockets_de_loopback(porta: int) -> list[socket.socket]:
    """127.0.0.1 e ::1. No Windows, `localhost` tenta ::1 primeiro e, se ninguem
    escuta la, cada request espera ~2s antes de cair para o IPv4."""
    sockets = []
    for familia, endereco in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            s = socket.socket(familia, socket.SOCK_STREAM)
            s.bind((endereco, porta))
        except OSError:
            if familia == socket.AF_INET:
                raise
            continue  # maquina sem IPv6: fica so o IPv4
        sockets.append(s)
    return sockets


if __name__ == "__main__":
    if "MCP_HOST" in os.environ:
        uvicorn.run(app, host=HOST, port=PORTA, log_level="warning")
    else:
        servidor = uvicorn.Server(uvicorn.Config(app, host=HOST, port=PORTA, log_level="warning"))
        servidor.run(sockets=_sockets_de_loopback(PORTA))
