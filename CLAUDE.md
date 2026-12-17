# CLAUDE.md

## Objetivo

Desafio "A Ponte": um servidor MCP (salas de reuniao) e um agente que e host MCP por dentro e servidor A2A por fora. O contrato e o enunciado (o `README.md` do starter, hoje substituido pelo README da entrega; o original esta no historico do git) mais `exemplos/wire/`, cobrado por `validador/validar.py` (36 verificacoes: 1-20 MCP, 21-36 A2A).

## Estrutura

- `servidor-mcp/servidor.py`: MCPServer `central-de-salas` 1.0.0, Streamable HTTP stateless em `/mcp`, porta `MCP_PORT` (7301). Tools, resource `politica://uso` e o middleware ASGI que loga cada request no stderr.
- `servidor-mcp/dominio.py`: dados (lidos de `dados/` relativo a raiz do repo), regras de politica e reservas em memoria. Sem protocolo.
- `agente/agente.py`: servidor A2A (a2a-sdk, JSON-RPC v1.0) na porta `AGENTE_PORT` (7300), `/a2a`, card em `/.well-known/agent-card.json`. Guarda a Pausa (com o requestState) por task_id, em memoria.
- `agente/cliente_mcp.py`: host MCP (Client do SDK `mcp`) que o agente usa por dentro; fala com o servidor so por HTTP (`MCP_URL`).
- `dados/`, `validador/`, `exemplos/`: do starter. NUNCA alterar.

## Comandos (PowerShell)

```powershell
python -m venv .venv; .\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\python.exe servidor-mcp\servidor.py      # exige REQUEST_STATE_SECRET (>= 32 bytes)
.\.venv\Scripts\python.exe agente\agente.py
.\.venv\Scripts\python.exe validador\validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

Rode o validador sempre com os processos recem-iniciados (as reservas mudam o resultado). `git` nao esta no PATH: use `D:\git\cmd\git.exe`.

## Regras nao negociaveis

- Pacote `mcp` 2.3.0 (spec 2026-07-28), versoes travadas com `==` no `pyproject.toml`, nenhum SDK de LLM.
- Mensagens de erro de execucao exatamente como no README, com `isError: true`.
- Dois processos separados; o agente fala com o servidor so por HTTP, nunca importa o codigo dele.
- Agente sem regra de negocio de sala (conflito, politica, alternativas sao do servidor) e sem LLM: deterministico.
- Sem sessao: nada de inferir versao/capabilities de request anterior. Todo request leva `_meta` com protocolVersion e clientCapabilities.
- `requestState` assinado (HMAC/AEAD), expira entre 5 e 30 min, chave de `REQUEST_STATE_SECRET` (>= 32 bytes, nunca no codigo); sobrevive a restart. Para o agente ele e opaco: guardar e ecoar, nunca abrir.
- Retry MRTR com id JSON-RPC novo; o agente precisa ver o `input_required` cru (sem callback de elicitation).
- Log no stderr (nao o logging do protocolo) de cada request: metodo, id, traceparent.
- Limitacao real do SDK: documentar no README com evidencia, nao contornar reescrevendo o protocolo.
