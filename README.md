# A Ponte: Central de Salas

Dois processos: um servidor MCP de salas de reunião (`servidor-mcp/`) e um agente (`agente/`) que é host MCP por dentro e servidor A2A por fora. O agente fala com o servidor só por HTTP.

## Como rodar

Requer Python 3.10 ou superior. Todos os comandos partem da raiz de um clone limpo.

### Linux / macOS (bash)

```bash
# 1. ambiente e dependencias (versoes travadas no pyproject.toml)
python3 -m venv .venv
.venv/bin/python -m pip install .

# 2. terminal 1: servidor MCP, na porta 7301. Gere um segredo novo; nunca reaproveite nem publique o valor.
export REQUEST_STATE_SECRET="$(python3 -c "import secrets; print(secrets.token_hex(32))")"
.venv/bin/python servidor-mcp/servidor.py

# 3. terminal 2: agente A2A, na porta 7300 (nao usa REQUEST_STATE_SECRET)
.venv/bin/python agente/agente.py

# 4. terminal 3: validador (sem dependencias externas)
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

### Windows (PowerShell)

```powershell
# 1. ambiente e dependencias
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install .

# 2. terminal 1: servidor MCP, na porta 7301
$env:REQUEST_STATE_SECRET = python -c "import secrets; print(secrets.token_hex(32))"
.\.venv\Scripts\python.exe servidor-mcp\servidor.py

# 3. terminal 2: agente A2A, na porta 7300
.\.venv\Scripts\python.exe agente\agente.py

# 4. terminal 3: validador
python validador\validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

Rode o validador com os dois processos **recém-iniciados**: as reservas ficam em memória, e as que uma execução cria mudam as alternativas oferecidas na seguinte. Para repetir, pare os dois processos (Ctrl+C) e suba de novo.

Reinicie os dois processos também antes de enviar à mão os pedidos de `exemplos/wire/`. O validador reserva `sala-fusca` e `sala-mirante` em 03/11/2026, das 14h às 15h, então, depois dele, o pedido de `sala-garagem` nesse intervalo (`exemplos/wire/08`) termina em `FAILED` com `Sem alternativas disponiveis no intervalo` em vez de pausar com `alternativas: sala-fusca, sala-mirante`. Para reiniciar o servidor MCP mantendo os `requestState` válidos, suba-o de novo no mesmo terminal: a variável continua definida ali. Gerar um segredo novo invalida os estados emitidos antes.

Sem `REQUEST_STATE_SECRET`, ou com menos de 32 bytes, o servidor MCP não sobe e diz como gerar a chave. Se o processo for reiniciado com o **mesmo** valor, os `requestState` emitidos antes continuam válidos.

O stderr do servidor MCP registra uma linha por request, com método, id, `traceparent` e as capabilities declaradas:

```
[mcp] metodo=tools/call id=7 traceparent=00-49b7b30ed89560a440fee3e538cd17eb-72aa2c1fc1222792-01 caps={"elicitation":{"form":{},"url":{}}} tool=reservar_sala
```

### Variáveis de ambiente opcionais

| Variável | Processo | Padrão | Para quê |
|---|---|---|---|
| `MCP_PORT` | servidor MCP | `7301` | porta do endpoint `/mcp` |
| `MCP_HOST` | servidor MCP | `127.0.0.1` e `::1` | se definida, escuta só nesse endereço |
| `AGENTE_PORT` | agente | `7300` | porta do endpoint `/a2a` e do card |
| `AGENTE_HOST` | agente | `127.0.0.1` e `::1` | se definida, escuta só nesse endereço |
| `AGENTE_URL_PUBLICA` | agente | `http://127.0.0.1:<AGENTE_PORT>/a2a` | URL publicada no Agent Card |
| `MCP_URL` | agente | `http://127.0.0.1:7301/mcp` | onde o agente encontra o servidor MCP |

`REQUEST_STATE_SECRET` é obrigatória no servidor MCP e não tem padrão.

## Onde a ponte acontece

O agente chama `tools/call` com `allow_input_required=True`. Por isso o `InputRequiredResult` do MCP chega cru a `agente/cliente_mcp.py`, na função `_pausa`. Ela o transforma numa `Pausa`, que guarda a chave do `inputRequests`, o campo e as opções da elicitation e o `requestState` opaco. Em `agente/agente.py`, `ExecutorDeReservas._aplicar` recebe essa `Pausa`, guarda tudo em `esperas[task_id]` (junto com os argumentos e o `traceparent`) e põe a Task em `TASK_STATE_INPUT_REQUIRED` com a linha `alternativas: ...`. Quando chega o `SendMessage` de continuação, `ExecutorDeReservas._continuacao` busca a `Espera` da Task e chama `ClienteMCP.retomar` (`cliente_mcp.py`). Essa função repete o `tools/call` original com um id de JSON-RPC novo, levando `inputResponses` com a mesma chave e o `requestState` sem nenhuma alteração: `accept` para uma escolha válida, `decline` para `escolha=recusar`. O `Client` do SDK recebe um `elicitation_callback` (`_nunca_responder`) que só levanta exceção. Ele existe para o SDK declarar a capability de elicitation e nunca roda. Se algum dia rodasse, o erro apareceria em vez de o ciclo fechar sozinho sem passar pela Task.

## Decisões técnicas

### requestState

- **Integridade e sigilo:** o servidor usa o `RequestStateSecurity` do SDK `mcp`, que sela o `requestState` com AES-256-GCM. Cifra e autentica; o agente só vê bytes opacos.
- **Chave:** vem de `REQUEST_STATE_SECRET`. Os 32 bytes mínimos são medidos depois de decodificar o hex, porque `token_hex(32)` gera 64 caracteres. Sem a variável, ou com ela curta, o servidor não sobe. Não há valor padrão nem segredo no código.
- **Validade:** 600 s (10 minutos). Um estado expirado ou adulterado é rejeitado com `-32602`.
- **Amarração ao pedido:** o estado selado fica amarrado à tool e aos argumentos. Um retry com argumentos diferentes dos selados é rejeitado.
- **Nada em memória no servidor:** entre o `input_required` e o retry, o servidor não guarda nada, por isso o retry funciona depois de um restart (com a mesma chave).
- **A escolha vale se a sala ainda estiver disponível:** no retry, o resolver do MRTR (`servidor.py`, `escolha_de_sala` e `_escolha_ainda_valida`) recalcula as alternativas a partir dos argumentos e aceita a sala respondida se ela ainda estiver entre as alternativas de agora. Isso vale mesmo que a lista tenha mudado: por exemplo, um restart apaga as reservas em memória e a lista cresce. A pergunta só é refeita quando a sala escolhida deixou de estar disponível. Recusa (`decline`/`cancel`) e primeira rodada seguem o caminho padrão do SDK, inclusive a checagem de capability (`-32021`). São duas salvaguardas, ambas obrigatórias:
  - a resposta só é considerada se vier com `requestState`. O `RequestStateBoundary` do SDK verifica cifra, validade e amarração aos argumentos antes de o resolver rodar, então um `inputResponses` sem `requestState` (uma resposta a uma pergunta que o servidor nunca fez) é ignorado e o servidor pergunta;
  - precisa ser uma única resposta, `accept`, com a sala dentro das alternativas calculadas agora. A resposta antiga não vale por si; quem decide é a regra atual.

  O corpo da tool revalida a sala escolhida antes de gravar, como defesa em profundidade: se ela não estiver disponível, a resposta é `Sala indisponivel no intervalo: <sala>`. O resolver recebe `input_responses` e `request_state` pela `Context` pública do SDK, sem tocar no digest da pergunta nem em código privado.

### Estado das Tasks

As Tasks ficam no `InMemoryTaskStore` do a2a-sdk. O que a ponte precisa para retomar fica no dicionário `esperas`, no processo do agente: os argumentos, a `Pausa` com o `requestState` e o `traceparent`. A entrada sai do dicionário quando a Task deixa o `INPUT_REQUIRED`. Esse dicionário nunca é exposto: o `requestState` não aparece no card, na Task, no artifact, em mensagens nem em log.

Um `SendMessage` para uma Task em estado terminal é recusado pelo próprio SDK, com `-32004`.

O SDK só move a `status.message` para o `history` quando chega o status seguinte, e não deduplica por `messageId`. Por isso, nos estados terminais o agente emite a mesma mensagem primeiro num `WORKING` e depois no estado final (`agente.py`, `_terminar`). Assim ela fica em `status.message` e, uma vez só, no `history`, como em `exemplos/wire/10`.

Na pausa isso não é possível, porque a continuação moveria a mensagem para o `history` uma segunda vez. Enquanto a Task está pausada, a linha `alternativas: ...` fica só em `status.message` (o `exemplos/wire/09` a mostra também no `history`). Ela entra no `history` quando a Task é retomada.

### traceparent

O agente lê o header `traceparent` do request A2A e propaga o mesmo trace-id no `_meta` de todos os requests MCP daquela Task, com um span-id novo por request. O trace-id fica guardado com a `Espera`, de modo que uma continuação sem header reusa o da Task. Se a Task chega sem `traceparent`, o agente gera um.

### Divergências com o enunciado, com evidência

**Capability de elicitation: `form` e `url`, não só `form`.** O enunciado pede `{"elicitation": {"form": {}}}`. O cliente do SDK `mcp` 2.3.0 só declara a capability de elicitation quando recebe um `elicitation_callback`, e então declara sempre os dois modos: `{"elicitation": {"form": {}, "url": {}}}` (`mcp/client/session.py:634-638`, em `ClientSession._build_capabilities`). Sem callback, o `_meta` sai com `clientCapabilities: {}` e o servidor responde `-32021` com `requiredCapabilities: {"elicitation": {"form": {}}}`.

Também não dá para declarar só `form` pelo `_meta` da chamada. O transporte sobrescreve a chave (`meta[CLIENT_CAPABILITIES_META_KEY] = capabilities`, `session.py:166`), e no fio o valor continua `{}`. Nem `Client` nem `ClientSession` têm parâmetro público para escolher os modos. Daí o callback que só levanta exceção, descrito acima. O `url: {}` a mais é um superconjunto que o servidor aceita, e o stderr do servidor registra as `caps` de cada request como evidência.

**Header `A2A-Version`.** Sem esse header, o a2a-sdk 1.4.1 assume a versão `0.3` (`a2a/utils/version_validator.py`), e o handler 1.0 recusa com `-32009`:

```
{"code": -32009, "message": "A2A version '0.3' is not supported by this handler. Expected version '1.0'."}
```

O validador e `exemplos/wire/08` não mandam o header. O agente só fala 1.0, como o card declara, então `ContextoV1` (`agente.py`) usa o ponto de extensão público `context_builder` do SDK para assumir `1.0` quando o header falta. Quem manda o header explícito continua sendo validado pelo SDK normalmente.

### Mensagens próprias, fora do enunciado

- `Data invalida em <campo>: <valor>`: erro de execução do servidor MCP quando `inicio` ou `fim` não é uma data ISO 8601 (sem fuso, vale o horário de São Paulo, `-03:00`).
- `Sala indisponivel no intervalo: <sala>`: erro de execução da revalidação no corpo da tool, se a sala escolhida não estiver disponível na hora de gravar.
- `Pedido fora do formato. Use: reservar sala=<id> inicio=<iso> fim=<iso> responsavel=<nome>`: a Task termina em `FAILED` quando o texto não segue o formato fixo. O parse é só de forma; sala, horário e política são validados pelo servidor MCP.

### Rede, determinismo

Os dois processos escutam em `127.0.0.1` e `::1`. No Windows, `localhost` tenta `::1` primeiro e, quando ninguém escuta ali, cada request espera cerca de 2 s antes de cair para o IPv4. Escutar nos dois endereços torna `localhost` imediato sem expor nada fora da máquina. Numa máquina sem IPv6, fica só o IPv4.

O agente não usa LLM nem SDK de provedor de LLM. O pedido e a resposta à pausa são interpretados por expressão regular, e o resultado da tool vira estado da Task por regra fixa. O mesmo pedido produz sempre o mesmo resultado.

## Saída do validador

Execução com os dois processos recém-iniciados:

```
trace-id desta execucao: 49b7b30ed89560a440fee3e538cd17eb
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```
