# Contrato — API de Pix para agentes (somente leitura)

API do **Coletor de Pix** (serviço `pix-dashboard`) para agentes que cruzam os
Pix recebidos com o xFood e com o CRM. Ela só **lê**: não grava, não confere,
não apaga.

Versão do servidor que implementa este contrato: `dedup-id-1` (aparece em
`GET /saude`, campo `versao`; 100% compatível com o contrato `ocultar-2h-1`).

---

## 1. URL base

```
https://<domínio do pix-dashboard>
```

O mesmo domínio do painel. O dono do sistema informa qual é.

## 2. Autenticação

Toda chamada leva o header:

```
Authorization: Bearer <token>
```

- O token vem de uma **variável de ambiente do agente** (sugestão:
  `PIX_AGENTE_TOKEN`). Nunca escreva o token no código, no prompt, em log ou
  em repositório.
- Use **só** `Authorization: Bearer`. Header próprio (`X-Token`, etc.) é
  descartado pelo proxy na frente do servidor.
- O token é **só de leitura** e **só vale nesta rota**. Ele não abre o painel,
  não confere Pix e não grava nada.

| Situação | Resposta |
|---|---|
| API desligada no servidor | `404` |
| Sem token, ou token errado | `401` `{"erro": "nao autorizado"}`, sem dizer o motivo |

Recebeu 401: pare e avise. Não tente de novo em loop.

## 3. O dia da loja ("ciclo")

**O dia da loja não é o dia do calendário.** Ele vai das **02:00** até **01:59**
do dia seguinte, no horário de **São Paulo** (UTC−03:00).

| Pix recebido em | Pertence ao ciclo |
|---|---|
| 2026-12-08 às 02:00 | `2026-12-08` |
| 2026-12-08 às 23:40 | `2026-12-08` |
| 2026-12-09 às 01:30 | `2026-12-08` (ainda é o expediente de segunda) |
| 2026-12-09 às 02:00 | `2026-12-09` |

Todo parâmetro de data (`dia`, `de`, `ate`) é um **ciclo**, no formato
`AAAA-MM-DD`. Cada Pix já vem com o campo `ciclo` calculado. Não recalcule a
partir do `recebido_em`.

### Ciclo fechado × ciclo aberto

- **Fechado** (`"fechado": true`): já passou das 02:00 seguintes. Não entra
  mais nenhum Pix nele.
- **Aberto** (`"fechado": false`): é o ciclo de hoje, **ainda em andamento**.
  A resposta é parcial e vai mudar.

> **Conferência e fechamento usam só ciclo fechado.** Para cruzar com o xFood
> ou o CRM, chame **sem `dia`** depois das 02:00: vem o último ciclo fechado.
> Se um intervalo `de`/`ate` incluir o ciclo de hoje, ignore no fechamento todo
> ciclo com `"fechado": false` em `totais.por_ciclo`.

## 4. Rotas

Só existe uma rota, com três formas de chamar.

### `GET /api/agente/pix`

Sem parâmetros: o **último ciclo fechado**. É a chamada da rotina de madrugada.

### `GET /api/agente/pix?dia=AAAA-MM-DD`

Um ciclo. Pode ser o de hoje (vem `"fechado": false`).

### `GET /api/agente/pix?de=AAAA-MM-DD&ate=AAAA-MM-DD`

Intervalo **inclusivo**, de **até 31 ciclos**.

### Parâmetro opcional `status`

Lista separada por vírgula. Padrão: `ok,sem_valor`.

| `status` | Significa | Conta como dinheiro? |
|---|---|---|
| `ok` | Comprovante do Nubank lido: valor e pagador conhecidos | **Sim** |
| `sem_valor` | É comprovante de Pix recebido, mas o valor não foi lido (`valor_centavos: null`) | Houve dinheiro, **valor desconhecido**: conferir no extrato |
| `suspeito` | E-mail do Nubank com cara de comprovante que o leitor **não reconheceu**. Pode ser um Pix com formato novo | **Não**. Serve para alertar um humano |

`ignorado` (comunicação comum do banco) **não** é servido.

Exemplo: `?status=ok,sem_valor,suspeito`.

### Limites e erros

| Caso | Resposta |
|---|---|
| Data em formato errado | `400` |
| `dia` junto com `de`/`ate`, ou `de` sem `ate` | `400` |
| `de` depois de `ate` | `400` |
| Data no futuro (depois do ciclo de hoje) | `400` |
| Mais de 31 ciclos | `400` |
| `status` fora de `ok`, `sem_valor`, `suspeito` | `400` |
| Mais de 2.000 Pix na resposta | `400`: peça um intervalo menor |

Todo erro vem como `{"erro": "<mensagem>"}`. Não há paginação, porque um dia
cabe numa resposta.

## 5. Resposta

```json
{
  "dia": "2026-12-09",
  "fechado": true,
  "status": ["ok", "sem_valor"],
  "gerado_em": "2026-12-10T02:15:03.120931-03:00",
  "pix": [
    {
      "id": 812,
      "ciclo": "2026-12-09",
      "recebido_em": "2026-12-09T15:41:02.552190-03:00",
      "hora": "15:41",
      "valor_centavos": 17639,
      "valor": "176,39",
      "pagador": "Mateus Da Silva Assen",
      "status": "ok",
      "origem": "murilo-vaporstore",
      "origem_nome": "Vapor Store",
      "conferido_em": "2026-12-09T15:42:10.004113-03:00"
    },
    {
      "id": 815,
      "ciclo": "2026-12-09",
      "recebido_em": "2026-12-10T01:12:40.100000-03:00",
      "hora": "01:12",
      "valor_centavos": null,
      "valor": null,
      "pagador": null,
      "status": "sem_valor",
      "origem": "matheus-royal-podsilha",
      "origem_nome": "Royal / Pods Ilha",
      "conferido_em": null
    }
  ],
  "totais": {
    "geral":    {"quantidade": 2, "soma_centavos": 17639, "sem_valor": 1, "soma": "176,39"},
    "por_origem": {
      "murilo-vaporstore":      {"origem_nome": "Vapor Store",       "quantidade": 1, "soma_centavos": 17639, "sem_valor": 0, "soma": "176,39"},
      "matheus-royal-podsilha": {"origem_nome": "Royal / Pods Ilha", "quantidade": 1, "soma_centavos": 0,     "sem_valor": 1, "soma": "0,00"}
    },
    "por_ciclo": [
      {
        "ciclo": "2026-12-09", "fechado": true,
        "quantidade": 2, "soma_centavos": 17639, "sem_valor": 1, "soma": "176,39",
        "por_origem": { "...": "mesmo formato de totais.por_origem" }
      }
    ]
  }
}
```

Com `de`/`ate`, o topo traz `"de"` e `"ate"` no lugar de `"dia"`. O
`"fechado"` do topo só é `true` se **todos** os ciclos pedidos estiverem
fechados. `totais.por_ciclo` traz **um item por ciclo do intervalo**, inclusive
os que não tiveram Pix (`quantidade: 0`), cada um com o próprio `fechado`.

### Campos de cada Pix

| Campo | Tipo | Observação |
|---|---|---|
| `id` | inteiro | Estável. Use para não contar o mesmo Pix duas vezes |
| `ciclo` | `AAAA-MM-DD` | Dia da loja (regra das 02:00) |
| `recebido_em` | ISO 8601 com fuso | Quando o servidor recebeu o e-mail do banco. Pode atrasar até uns 3 min em relação ao Pix real |
| `hora` | `HH:MM` | Hora local (São Paulo) de `recebido_em` |
| `valor_centavos` | inteiro ou `null` | **Use este para somar.** `null` em `sem_valor` e às vezes em `suspeito` |
| `valor` | texto ou `null` | `"1.250,00"`: só para exibir |
| `pagador` | texto ou `null` | Nome como o banco escreveu. Pode vir cortado ou com caixa diferente da do CRM |
| `status` | texto | Ver tabela da seção 4 |
| `origem` | texto | Código da loja: `murilo-vaporstore` ou `matheus-royal-podsilha` |
| `origem_nome` | texto | `Vapor Store` / `Royal / Pods Ilha` |
| `conferido_em` | ISO 8601 ou `null` | Quando um funcionário apertou "Conferir" no tablet. `null` = ninguém conferiu |

Em `totais`, `soma_centavos` soma só os Pix com valor; `sem_valor` conta os que
não têm.

**Nunca vem:** o texto do e-mail, o hash de deduplicação e nenhum dado do
painel ou das pontes.

## 6. Cuidados ao cruzar com xFood e CRM

- **Não existe ID de transação do banco.** O Nubank não manda nenhum. Cruze
  por loja + valor + horário aproximado (tolerância de alguns minutos) + nome.
- **Dois Pix iguais no mesmo minuto:** a partir de `dedup-id-1` com a ponte
  `ponte-5`, a deduplicação usa o identificador único do e-mail (`Message-ID` /
  UID do Gmail) ou E2E/ID do Pix no corpo quando existir, então dois Pix do
  mesmo pagador, mesmo valor, mesma loja e mesmo minuto entram como **duas
  linhas distintas**. A deduplicação antiga por minuto fica apenas como
  fallback se uma ponte antiga não enviar ID.
- **Esta API não é o extrato do banco.** É o que o coletor conseguiu ler dos
  e-mails. Divergência se resolve no extrato do Nubank de cada loja.
- `suspeito` e `sem_valor` nunca são "dinheiro confirmado com valor". Reporte
  como pendência.

## 7. Histórico disponível

O servidor guarda **90 ciclos** por padrão (o dono pode mudar). Pedir um ciclo
mais antigo que isso devolve lista vazia, e não erro.

## 8. Exemplo (Python)

```python
import os, requests

BASE = os.environ["PIX_API_URL"]           # https://<domínio do pix-dashboard>
TOKEN = os.environ["PIX_AGENTE_TOKEN"]

r = requests.get(
    f"{BASE}/api/agente/pix",               # sem dia = último ciclo fechado
    headers={"Authorization": f"Bearer {TOKEN}"},
    timeout=20,
)
r.raise_for_status()
dados = r.json()
assert dados["fechado"]                    # fechamento só com ciclo fechado
for pix in dados["pix"]:
    ...
```
