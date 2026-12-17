"""Agente "Central de Salas": servidor A2A (JSON-RPC, v1.0) por fora, host MCP por dentro.

    python agente/agente.py          # porta 7300, ou AGENTE_PORT

Traduz protocolo, nao decide nada de sala: o pedido vira tools/call em
reservar_sala, e o resultado do servidor MCP vira o estado da Task.
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import uvicorn
from a2a.helpers.proto_helpers import new_task_from_user_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import DefaultServerCallContextBuilder, create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentProvider, AgentSkill, TaskState
from starlette.applications import Starlette
from starlette.requests import Request

from cliente_mcp import ClienteMCP, Concluida, Erro, Pausa, normalizar_traceparent

HOST = os.environ.get("AGENTE_HOST", "127.0.0.1")
PORTA = int(os.environ.get("AGENTE_PORT", "7300"))
URL_PUBLICA = os.environ.get("AGENTE_URL_PUBLICA", f"http://127.0.0.1:{PORTA}/a2a")

EXEMPLO = "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
FORMATO = "reservar sala=<id> inicio=<iso> fim=<iso> responsavel=<nome>"
# Parse estrito: so a forma, sem validar sala, horario ou politica (isso e do servidor MCP).
PEDIDO = re.compile(r"reservar sala=(\S+) inicio=(\S+) fim=(\S+) responsavel=(\S+(?: \S+)*)")
ESCOLHA = re.compile(r"escolha=(\S+)")
RECUSA = "recusar"

CARD = AgentCard(
    name="Central de Salas",
    description="Reserva salas de reuniao da Hill Valley Tech.",
    provider=AgentProvider(organization="Hill Valley Tech", url="https://hillvalley.example"),
    version="1.0.0",
    supported_interfaces=[AgentInterface(url=URL_PUBLICA, protocol_binding="JSONRPC", protocol_version="1.0")],
    capabilities=AgentCapabilities(streaming=False, push_notifications=False, extended_agent_card=False),
    default_input_modes=["text/plain"],
    default_output_modes=["text/plain"],
    skills=[
        AgentSkill(
            id="reservar-sala",
            name="Reservar sala",
            description="Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
            tags=["salas", "agenda"],
            input_modes=["text/plain"],
            output_modes=["text/plain"],
            examples=[EXEMPLO],
        )
    ],
)


@dataclass(frozen=True)
class Espera:
    """O que o agente guarda de uma Task em INPUT_REQUIRED. Nunca sai do processo."""

    args: dict[str, Any]
    pausa: Pausa  # leva o requestState, opaco
    traceparent: str


class ExecutorDeReservas(AgentExecutor):
    def __init__(self, mcp: ClienteMCP) -> None:
        self.mcp = mcp
        # A ponte: task_id -> Espera. Sai daqui quando a Task deixa o INPUT_REQUIRED.
        self.esperas: dict[str, Espera] = {}

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        texto = context.get_user_input().strip()
        cabecalho = context.call_context.state.get("headers", {}).get("traceparent")
        if context.current_task is None:
            await event_queue.enqueue_event(new_task_from_user_message(context.message))  # SUBMITTED
            tarefa = TaskUpdater(event_queue, context.task_id, context.context_id)
            await self._pedido(tarefa, texto, normalizar_traceparent(cabecalho))
        else:
            tarefa = TaskUpdater(event_queue, context.task_id, context.context_id)
            await self._continuacao(tarefa, texto, cabecalho)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        self.esperas.pop(context.task_id, None)
        await TaskUpdater(event_queue, context.task_id, context.context_id).cancel()

    async def _pedido(self, tarefa: TaskUpdater, texto: str, traceparent: str) -> None:
        await tarefa.start_work()
        m = PEDIDO.fullmatch(texto)
        if m is None:
            await _terminar(tarefa, TaskState.TASK_STATE_FAILED, f"Pedido fora do formato. Use: {FORMATO}")
            return
        args = dict(zip(("sala", "inicio", "fim", "responsavel"), m.groups()))
        await self._aplicar(tarefa, args, traceparent, await self._mcp(self.mcp.reservar(args, traceparent)))

    async def _continuacao(self, tarefa: TaskUpdater, texto: str, cabecalho: str | None) -> None:
        espera = self.esperas.get(tarefa.task_id)
        if espera is None:
            await tarefa.start_work()
            await _terminar(tarefa, TaskState.TASK_STATE_FAILED, "Task sem pausa pendente neste agente.")
            return
        m = ESCOLHA.fullmatch(texto)
        escolha = m[1] if m else None
        if escolha != RECUSA and escolha not in espera.pausa.opcoes:
            # Fora do enum ou fora do formato: a mesma pausa, sem ir ao servidor MCP.
            await tarefa.requires_input(_mensagem(tarefa, _alternativas(espera.pausa)))
            return
        traceparent = normalizar_traceparent(cabecalho) if cabecalho else espera.traceparent
        await tarefa.start_work()
        retomada = self.mcp.retomar(espera.args, espera.pausa, None if escolha == RECUSA else escolha, traceparent)
        await self._aplicar(tarefa, espera.args, traceparent, await self._mcp(retomada))

    async def _mcp(self, chamada: Any) -> Concluida | Erro | Pausa:
        try:
            return await chamada
        except Exception as e:  # servidor MCP fora do ar ou incompativel
            return Erro(f"Falha ao falar com o servidor MCP: {e}")

    async def _aplicar(self, tarefa: TaskUpdater, args: dict[str, Any], traceparent: str, r: Any) -> None:
        """Resultado do ClienteMCP -> estado da Task."""
        if isinstance(r, Pausa):
            self.esperas[tarefa.task_id] = Espera(args, r, traceparent)
            await tarefa.requires_input(_mensagem(tarefa, _alternativas(r)))
            return
        self.esperas.pop(tarefa.task_id, None)
        if isinstance(r, Erro):
            await _terminar(tarefa, TaskState.TASK_STATE_FAILED, r.mensagem)
        elif not r.structured.get("reservado"):
            await _terminar(tarefa, TaskState.TASK_STATE_CANCELED, "Reserva recusada: nenhuma sala foi reservada.")
        else:
            dados = r.structured
            reserva = {k: dados.get(k) for k in ("reserva", "sala", "inicio", "fim", "responsavel")}
            reserva["politica"] = r.politica
            await tarefa.add_artifact([new_text_part(json.dumps(reserva))], name="reserva")
            texto = f"Reserva {reserva['reserva']} confirmada na {reserva['sala']}."
            await _terminar(tarefa, TaskState.TASK_STATE_COMPLETED, texto)


async def _terminar(tarefa: TaskUpdater, estado: TaskState, texto: str) -> None:
    """Estado terminal com a mensagem em status.message E no history, uma vez so.

    O TaskManager do SDK so move a status.message para o history quando chega o
    proximo status (task_manager.py:281-282), sem deduplicar por messageId; num
    estado terminal nao ha proximo status. Por isso a mesma mensagem sai antes num
    WORKING: o terminal a empurra para o history e fica com ela em status.message.
    Na pausa isso nao serve: a continuacao a moveria de novo (update_with_message).
    """
    mensagem = _mensagem(tarefa, texto)
    await tarefa.update_status(TaskState.TASK_STATE_WORKING, mensagem)
    await tarefa.update_status(estado, mensagem)


def _alternativas(pausa: Pausa) -> str:
    return "alternativas: " + ", ".join(pausa.opcoes)


def _mensagem(tarefa: TaskUpdater, texto: str):
    return tarefa.new_agent_message([new_text_part(texto)])


class ContextoV1(DefaultServerCallContextBuilder):
    """Sem o header A2A-Version, o SDK assume 0.3 e o handler 1.0 recusa com -32009
    (a2a/utils/version_validator.py). Este agente so fala 1.0, como declara o card,
    e o cliente do desafio nao manda o header: na falta dele, vale 1.0."""

    def build(self, request: Request) -> ServerCallContext:
        contexto = super().build(request)
        contexto.state["headers"].setdefault("a2a-version", "1.0")
        return contexto


mcp = ClienteMCP()
executor = ExecutorDeReservas(mcp)
handler = DefaultRequestHandler(agent_executor=executor, task_store=InMemoryTaskStore(), agent_card=CARD)


@asynccontextmanager
async def ciclo_de_vida(app: Starlette):
    # Um unico ClienteMCP vivo durante todo o processo.
    async with mcp:
        yield
    await handler.aclose()


app = Starlette(
    routes=[
        *create_agent_card_routes(CARD),
        *create_jsonrpc_routes(handler, "/a2a", context_builder=ContextoV1()),
    ],
    lifespan=ciclo_de_vida,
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
    print(f"[agente] A2A em {URL_PUBLICA}, MCP em {mcp.url}", file=sys.stderr, flush=True)
    if "AGENTE_HOST" in os.environ:
        uvicorn.run(app, host=HOST, port=PORTA, log_level="warning")
    else:
        servidor = uvicorn.Server(uvicorn.Config(app, host=HOST, port=PORTA, log_level="warning"))
        servidor.run(sockets=_sockets_de_loopback(PORTA))
