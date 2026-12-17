"""Servidor MCP "central-de-salas": Streamable HTTP, stateless, em /mcp.

    python servidor-mcp/servidor.py          # porta 7301, ou MCP_PORT

Exige REQUEST_STATE_SECRET (>= 32 bytes) para selar o requestState do MRTR.
"""

from __future__ import annotations

import json
import os
import socket
import sys
from typing import Annotated, Literal

import uvicorn
from mcp.server.mcpserver import (
    AcceptedElicitation,
    Context,
    Elicit,
    ElicitationResult,
    MCPServer,
    RequestStateSecurity,
    Resolve,
)
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ElicitResult
from pydantic import BaseModel, ConfigDict, Field, create_model
from starlette.types import ASGIApp, Receive, Scope, Send

import dominio
from dominio import ErroDeRegra

HOST = os.environ.get("MCP_HOST", "127.0.0.1")
PORTA = int(os.environ.get("MCP_PORT", "7301"))
VALIDADE_DO_ESTADO = 600  # segundos; o enunciado pede entre 5 e 30 minutos


def _segredo_do_estado() -> bytes:
    """REQUEST_STATE_SECRET obrigatorio: sem ele (ou curto demais) o servidor nao sobe."""
    valor = os.environ.get("REQUEST_STATE_SECRET", "").strip()
    try:
        # O formato recomendado e token_hex(32): mede a aleatoriedade, nao os caracteres.
        bruto = bytes.fromhex(valor)
    except ValueError:
        bruto = valor.encode()
    if len(bruto) < 32:
        motivo = "nao definida" if not valor else f"com {len(bruto)} bytes"
        print(
            f"[mcp] REQUEST_STATE_SECRET {motivo}: sao necessarios ao menos 32 bytes de aleatoriedade.\n"
            '[mcp] Gere com: python -c "import secrets; print(secrets.token_hex(32))"',
            file=sys.stderr,
            flush=True,
        )
        sys.exit(2)
    return bruto


mcp = MCPServer(
    "central-de-salas",
    version="1.0.0",
    request_state_security=RequestStateSecurity(keys=[_segredo_do_estado()], ttl=VALIDADE_DO_ESTADO),
)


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
    reservado: bool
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


class Escolha(BaseModel):
    """Sala em que a reserva sera feita: a pedida, ou a alternativa escolhida no conflito."""

    # Schema da elicitation sem "title" no topo, como em exemplos/wire/03.
    model_config = ConfigDict(json_schema_extra=lambda schema: schema.pop("title", None))

    sala: str


def _schema_de_escolha(opcoes: list[str]) -> type[Escolha]:
    """Schema plano com `sala` restrita as alternativas, na ordem dada (enum; const se for uma so)."""
    return create_model(
        "Escolha",
        __base__=Escolha,
        sala=(Literal[tuple(opcoes)], Field(title="Sala", description="Sala alternativa escolhida")),
    )


async def escolha_de_sala(ctx: Context, sala: str, inicio: str, fim: str) -> Escolha | Elicit[Escolha]:
    """Resolver do MRTR. Roda de novo a cada rodada, a partir dos argumentos (que o
    RequestStateBoundary amarra ao requestState): nada fica em memoria entre o
    input_required e o retry."""
    ini, fi = _validar(sala, inicio, fim)
    if not dominio.conflitos(sala, ini, fi):
        return Escolha(sala=sala)
    opcoes = dominio.alternativas(sala, ini, fi)
    if not opcoes:
        # Sem pergunta, e portanto sem checagem de capability (-32021).
        raise ToolError("Sem alternativas disponiveis no intervalo")
    escolhida = _escolha_ainda_valida(ctx, opcoes)
    if escolhida is not None:
        return Escolha(sala=escolhida)
    # Primeira rodada, recusa, ou resposta que nao serve mais: o caminho do SDK
    # (checagem de capability, digest da pergunta, decline/cancel).
    return Elicit(
        "A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.",
        _schema_de_escolha(opcoes),
    )


def _escolha_ainda_valida(ctx: Context, opcoes: list[str]) -> str | None:
    """A sala aceita no retry, se ela ainda estiver entre as alternativas atuais.

    Sem isso, um retry cujas alternativas mudaram (por exemplo, depois de um restart
    que apagou reservas em memoria) e refeito como pergunta nova, mesmo quando a
    sala escolhida continua livre. Duas condicoes, e as duas sao obrigatorias:
    - requestState presente: o RequestStateBoundary ja o verificou (AEAD, validade,
      amarracao a tool e aos argumentos) antes de o resolver rodar. Sem ele, o
      inputResponses seria uma resposta forjada pelo cliente a uma pergunta que o
      servidor nunca fez, e nada amarraria a escolha a este pedido.
    - uma unica resposta, accept, com a sala entre as alternativas calculadas agora:
      a resposta antiga nao e confiavel por si, so a regra atual decide o que vale.
    """
    respostas = ctx.input_responses
    if ctx.request_state is None or not respostas or len(respostas) != 1:
        return None
    resposta = next(iter(respostas.values()))
    if not isinstance(resposta, ElicitResult) or resposta.action != "accept" or not resposta.content:
        return None
    escolhida = resposta.content.get("sala")
    return escolhida if escolhida in opcoes else None


@mcp.tool()
async def reservar_sala(
    sala: str,
    inicio: str,
    fim: str,
    responsavel: str,
    escolha: Annotated[ElicitationResult[Escolha], Resolve(escolha_de_sala)],
) -> ReservaOut:
    """Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar."""
    if not isinstance(escolha, AcceptedElicitation):
        # decline ou cancel: conclui sem reservar, e nao e erro.
        return ReservaOut(reservado=False, motivo="recusado")
    ini, fi = _validar(sala, inicio, fim)
    destino = escolha.data.sala
    # Revalida no corpo: a pedida precisa estar livre; uma alternativa, continuar entre as calculadas.
    if destino == sala:
        disponivel = not dominio.conflitos(sala, ini, fi)
    else:
        disponivel = destino in dominio.alternativas(sala, ini, fi)
    if not disponivel:
        raise ToolError(f"Sala indisponivel no intervalo: {destino}")
    # Sem await entre a checagem e a escrita: nenhuma outra corrotina intercala.
    reserva = dominio.criar_reserva(destino, ini, fi, responsavel)
    return ReservaOut(
        reserva=reserva.id,
        reservado=True,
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
    """Uma linha no stderr por request: metodo, id, traceparent, caps (e a tool ou a uri, quando houver)."""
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
    caps = meta.get("io.modelcontextprotocol/clientCapabilities")
    linha = (
        f"[mcp] metodo={msg.get('method')} id={json.dumps(msg.get('id'))} traceparent={meta.get('traceparent', '-')}"
        f" caps={'-' if caps is None else json.dumps(caps, separators=(',', ':'))}"
    )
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
            # Linux/macOS: sem isso, reiniciar logo apos matar o processo falha com
            # "Address already in use" (porta em TIME_WAIT). No Windows, SO_REUSEADDR
            # deixaria outro processo ocupar a porta em uso, entao fica de fora.
            if sys.platform != "win32":
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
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
