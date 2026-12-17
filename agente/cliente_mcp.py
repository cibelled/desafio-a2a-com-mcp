"""Host MCP do agente: fala com o servidor de salas so por HTTP, pelo Client do SDK.

Nao conhece regra de sala: descobre as tools, le a politica, chama reservar_sala e
traduz o resultado em Concluida, Erro ou Pausa. O requestState e opaco: guardado na
Pausa e ecoado no retry, nunca aberto.

    async with ClienteMCP() as mcp:
        r = await mcp.reservar(args, traceparent)                   # Concluida | Erro | Pausa
        r = await mcp.retomar(args, pausa, "sala-x", traceparent)   # escolha None = recusa
"""

from __future__ import annotations

import os
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Union

from mcp import Client, MCPError
from mcp.types import (
    CallToolResult,
    ElicitRequest,
    ElicitRequestFormParams,
    ElicitResult,
    InputRequiredResult,
    TextContent,
    TextResourceContents,
)

MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")
TOOL = "reservar_sala"
POLITICA = "politica://uso"

_TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


class ServidorIncompativel(RuntimeError):
    """O servidor MCP nao oferece o que o agente precisa (tool ou politica)."""


@dataclass(frozen=True)
class Concluida:
    structured: dict[str, Any]
    politica: str  # versao lida de politica://uso


@dataclass(frozen=True)
class Erro:
    mensagem: str
    codigo: int | None = None  # so em erro de protocolo (JSON-RPC); isError da tool nao tem


@dataclass(frozen=True)
class Pausa:
    chave: str  # chave do inputRequests, devolvida igual no inputResponses
    campo: str  # propriedade do requestedSchema que recebe a escolha
    opcoes: list[str]  # enum (ou const) do requestedSchema, na ordem recebida
    request_state: str | None  # opaco
    politica: str


Resultado = Union[Concluida, Erro, Pausa]


async def _nunca_responder(context: Any, params: Any) -> ElicitResult:
    # O SDK so declara a capability de elicitation quando ha callback
    # (mcp/client/session.py:634-638), e sem ela o servidor responde -32021.
    # Com allow_input_required=True o InputRequiredResult volta cru e este
    # callback nunca roda; se rodar, o ciclo tentou fechar sem a Task A2A.
    raise RuntimeError("o agente nunca responde elicitation sozinho: o input_required deve subir para a Task A2A")


def normalizar_traceparent(traceparent: str | None) -> str:
    """O traceparent recebido, se valido; senao, a raiz de um trace novo."""
    m = _TRACEPARENT.match(traceparent or "")
    if m is None or m[1] == "0" * 32:
        return f"00-{secrets.token_hex(16)}-{secrets.token_hex(8)}-01"
    return m[0]


def _rastro(traceparent: str | None) -> Callable[[], dict[str, Any]]:
    """_meta por request: mesmo trace-id (e flags) do traceparent recebido, span-id novo.
    Sem traceparent valido, abre um trace novo, comum a todos os requests da chamada."""
    _, trace_id, _, flags = normalizar_traceparent(traceparent).split("-")
    return lambda: {"traceparent": f"00-{trace_id}-{secrets.token_hex(8)}-{flags}"}


def _texto(conteudo: list[Any]) -> str:
    return " ".join(c.text for c in conteudo if isinstance(c, TextContent))


class ClienteMCP:
    """Um Client vivo para o processo todo; nenhum estado de protocolo entre chamadas."""

    def __init__(self, url: str = MCP_URL) -> None:
        self.url = url
        # cache=None: tools/list e resources/read sempre vao ao servidor.
        self._client = Client(url, elicitation_callback=_nunca_responder, cache=None)

    async def __aenter__(self) -> ClienteMCP:
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._client.__aexit__(*exc)

    async def reservar(self, args: dict[str, Any], traceparent: str | None = None) -> Resultado:
        meta = _rastro(traceparent)
        await self._descobrir(meta)
        politica = await self._politica(meta)
        return await self._chamar(args, meta, politica)

    async def retomar(
        self, args: dict[str, Any], pausa: Pausa, escolha: str | None, traceparent: str | None = None
    ) -> Resultado:
        """Retry com id novo: a mesma chave do inputRequests e o requestState como veio."""
        if escolha is None:
            resposta = ElicitResult(action="decline")
        elif escolha in pausa.opcoes:
            resposta = ElicitResult(action="accept", content={pausa.campo: escolha})
        else:
            raise ValueError(f"escolha fora das opcoes {pausa.opcoes}: {escolha}")
        return await self._chamar(
            args, _rastro(traceparent), pausa.politica, {pausa.chave: resposta}, pausa.request_state
        )

    async def _descobrir(self, meta: Callable[[], dict[str, Any]]) -> None:
        nomes: list[str] = []
        cursor = None
        while True:
            pagina = await self._client.list_tools(cursor=cursor, meta=meta())
            nomes += [t.name for t in pagina.tools]
            cursor = pagina.next_cursor
            if cursor is None:
                break
        if TOOL not in nomes:
            raise ServidorIncompativel(f"o servidor MCP em {self.url} nao oferece a tool {TOOL}; tools: {nomes}")

    async def _politica(self, meta: Callable[[], dict[str, Any]]) -> str:
        lido = await self._client.read_resource(POLITICA, meta=meta())
        texto = next((c.text for c in lido.contents if isinstance(c, TextResourceContents)), "")
        rotulo, _, versao = (texto.splitlines() or [""])[0].partition(":")
        if rotulo.strip() != "versao" or not versao.strip():
            raise ServidorIncompativel(f"{POLITICA} nao declara a versao na primeira linha: {texto[:80]!r}")
        return versao.strip()

    async def _chamar(
        self,
        args: dict[str, Any],
        meta: Callable[[], dict[str, Any]],
        politica: str,
        input_responses: dict[str, ElicitResult] | None = None,
        request_state: str | None = None,
    ) -> Resultado:
        try:
            r = await self._client.session.call_tool(
                TOOL,
                args,
                input_responses=input_responses,
                request_state=request_state,
                meta=meta(),
                allow_input_required=True,
            )
        except MCPError as e:
            return Erro(e.message, e.code)
        if isinstance(r, InputRequiredResult):
            return _pausa(r, politica)
        if not isinstance(r, CallToolResult):
            return Erro(f"resultado inesperado de {TOOL}: {type(r).__name__}")
        if r.is_error:
            return Erro(_texto(r.content))
        if not isinstance(r.structured_content, dict):
            return Erro(f"{TOOL} concluiu sem structuredContent")
        return Concluida(r.structured_content, politica)


def _pausa(r: InputRequiredResult, politica: str) -> Resultado:
    """Le do inputRequests a unica elicitation em form mode e as opcoes do seu schema."""
    pedidos = r.input_requests or {}
    if len(pedidos) != 1:
        return Erro(f"input_required com {len(pedidos)} pedidos; o agente trata exatamente um")
    chave, pedido = next(iter(pedidos.items()))
    if not isinstance(pedido, ElicitRequest) or not isinstance(pedido.params, ElicitRequestFormParams):
        return Erro(f"input_required que nao e elicitation em form mode: {pedido.method}")
    for campo, schema in (pedido.params.requested_schema.get("properties") or {}).items():
        opcoes = schema.get("enum") or ([schema["const"]] if "const" in schema else None)
        if opcoes:
            return Pausa(chave, campo, [str(o) for o in opcoes], r.request_state, politica)
    return Erro("elicitation sem enum nem const para escolher")
