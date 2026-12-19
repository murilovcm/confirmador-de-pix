# Coletor de Pix

Serviço independente. Recebe o e-mail de comprovante do Nubank (um script na
sua conta Google lê o Gmail e posta o corpo aqui), parseia, deduplica, grava em
SQLite, serve o painel e — se você quiser — repassa pro n8n.

Não compartilha código nem banco com a royal-loja.

```
Gmail ──> Apps Script ──POST──> Coletor ──┬──> Painel (navegador)
                                          └──> n8n ──> WhatsApp (opcional)
```

> **Dois canais já foram aposentados aqui.** A notificação do app do Mercado
> Pago, que chegava pelo MacroDroid no celular, e o e-mail do PicPay. Os
> parsers dos dois saíram junto com eles — código morto que sabe transformar
> texto em dinheiro é risco, não conveniência. Estão no histórico do git se um
> dia voltarem.

---

## 1. Gerar os segredos

```bash
python -c "import secrets; [print(secrets.token_urlsafe(32)) for _ in range(3)]"
```

Primeiro valor → `SECRET_KEY`. Segundo → `INGEST_TOKEN` (Vapor Store). Terceiro →
`INGEST_TOKEN_ROYAL` (Royal / Pods Ilha).
A `PAINEL_SENHA` você escolhe (vai ser digitada por gente).

**Os dois tokens de ingestão têm que ser diferentes**, e não por higiene: é por
eles que o servidor sabe de qual loja veio cada Pix. Token repetido faz as duas
lojas virarem uma só.

---

## 2. Subir no EasyPanel

Repositório novo no GitHub com estes arquivos. No EasyPanel:

- **Serviço:** App
- **Builder:** **Dockerfile** (não Nixpacks — o Dockerfile aqui é determinístico
  e evita o conflito de builder)
- **Porta:** `8000`
- **Domínio:** `caixa.seudominio.com`

### Volume — não pule este passo

Monte um volume em **`/data`**.

O SQLite vive em `/data/pix.db`. Sem volume, **todo deploy apaga o histórico** —
e você só descobre quando precisar conferir o fechamento de ontem.

### Variáveis de ambiente

```
SECRET_KEY=<primeiro token gerado>
INGEST_TOKEN=<segundo token gerado — Vapor Store>
INGEST_TOKEN_ROYAL=<terceiro token gerado — Royal / Pods Ilha>
PAINEL_SENHA=<senha do painel>
SENHA_BRUTOS=<segunda senha, só pra aba de não reconhecidas>
N8N_WEBHOOK_URL=<opcional, só pra repassar o Pix adiante — pode deixar vazio>
DB_PATH=/data/pix.db
LIMITE_HEARTBEAT_MIN=60
HORA_LIMPEZA=2
RETENCAO_DIAS=90
RETENCAO_IGNORADO_DIAS=7
AGENTE_PIX_TOKEN=<opcional — liga a API dos agentes; veja a seção 8>
```

`HORA_LIMPEZA` manteve o nome de quando a esta hora o histórico era apagado.
Hoje ela marca a **virada do dia da loja** (o painel zera) e a hora da
retenção. Veja a seção 8.

**Um token por loja, e não por acaso: o token é o que diz de qual loja veio o
Pix.** Veja *Duas lojas, um painel* na seção 4.7. Se você tem uma loja só, deixe
o `INGEST_TOKEN_ROYAL` vazio — aquela origem simplesmente não autentica.

`SENHA_BRUTOS` vazia **tranca a aba pra todo mundo** — é o lado seguro pra
falhar, mas significa que esquecer de configurar deixa `/brutos` inacessível.

---

## 3. Testar antes de ligar o Gmail

```bash
# 1. serviço no ar
curl https://caixa.seudominio.com/saude

# 2. sem token tem que dar 401
curl -i -X POST https://caixa.seudominio.com/ingest/pix --data "teste"

# 3. com token, um comprovante de mentira
curl -X POST https://caixa.seudominio.com/ingest/pix \
  -H "Authorization: Bearer SEU_TOKEN" \
  -H "Content-Type: text/plain" \
  --data $'Você recebeu um Pix de TESTE DA SILVA e o valor já está disponível na sua conta do Nubank.\nValor Recebido:\nR$ 12,34\n05 AGO às 18:51'
```

Esperado no passo 3:

```json
{"status":"ok","valor":1234,"pagador":"TESTE DA SILVA"}
```

Repita o passo 3 **igualzinho**: a segunda vez tem que responder
`{"status":"duplicado"}`. É a dedup funcionando — e repare que ela só dá certo
porque o horário vem no próprio texto (`05 AGO às 18:51`). Troque esse horário
e o mesmo comando cria uma linha nova.

No passo 1, confira também o campo `versao` — é o que prova qual código está
rodando no container. Se ele não bateu com o que você acabou de subir, o deploy
não pegou e o resto do teste está medindo código velho.

O objeto `pontes` do mesmo `/saude` faz o mesmo por cada ponte do Gmail, uma
entrada por loja, e vem `null` até aquela ponte mandar o primeiro e-mail. Veja
*As duas versões* na seção 9 — essa distinção já custou um Pix.

Depois abre `https://caixa.seudominio.com`, entra com a `PAINEL_SENHA`, e o
Pix de teste tem que estar lá.

**Só siga adiante se os três passos funcionarem.** Se algo falhar depois de
ligar o Gmail, você vai saber que o problema é no script, não no coletor.

---

## 4. Ligar o Gmail — Apps Script

A ponte é o `gmail-apps-script.gs` deste repositório. Ele roda **dentro da conta
Google que recebe o comprovante**: procura e-mail novo de minuto em minuto,
manda o corpo pro `/ingest/pix` e etiqueta o que já foi. Sem servidor pra manter
e sem custo.

### 4.1. Criar o projeto

1. [script.google.com](https://script.google.com) → **Novo projeto**
2. Renomeie pra `Coletor de Pix` (o nome aparece nos avisos de erro por e-mail)
3. Apaga o `function myFunction() {}` e cola o conteúdo do
   `gmail-apps-script.gs` inteiro

**Faça isso logado na conta que recebe o e-mail do Nubank.** O script só
enxerga o Gmail do dono dele — em outra conta ele roda liso e não acha nada.

### 4.2. Guardar o domínio e o token

**Configurações do projeto** (engrenagem) → **Propriedades do script** →
**Adicionar propriedade**, duas vezes:

| Propriedade | Valor |
|---|---|
| `CAIXA_URL` | `https://caixa.seudominio.com` (sem barra no fim) |
| `INGEST_TOKEN` | o mesmo `INGEST_TOKEN` das variáveis do EasyPanel |

Fora do código de propósito: assim o arquivo pode ser versionado e mostrado sem
carregar o token do caixa junto.

### 4.3. Conferir o filtro

`REMETENTE` é `nubank.com.br` — o domínio inteiro. **Não existe filtro de
assunto, e isso é intencional.**

O assunto já escondeu comprovante duas vezes. A primeira, um filtro exato demais
(`Você recebeu uma transferência via Pix`) que não enxergava a segunda variante.
A segunda, um Pix de R$ 176 que ficou de fora enquanto o conserto da primeira
existia no repositório e **nunca tinha sido colado no Apps Script** — o filtro
antigo continuou rodando por meses.

As duas têm a mesma raiz: o assunto é a parte do e-mail que o banco troca sem
avisar, e um filtro do lado do Gmail **descarta sem deixar rastro**. Encurtar a
frase só adiava a próxima mordida.

Agora a ponte não decide nada. Ela pega tudo do domínio do Nubank e manda pro
servidor, que é o único lugar onde uma decisão errada é recuperável: lá o e-mail
vira linha no `/brutos`, ganha etiqueta e volta pra fila quando você quiser.
Toda regra de "isto é dinheiro" mora no `e_nubank()` do `app.py`.

> **Nunca reponha um filtro de assunto ou de conteúdo aqui.** Nem "só pra
> diminuir o ruído": o ruído já tem lugar (`caixa-ruido`), e o que passa por
> este filtro é a única coisa que o sistema é capaz de enxergar.

Rode a função **`testarBusca`** (menu de funções → *Executar*). Na primeira
execução o Google pede autorização: *Revisar permissões* → escolher a conta →
*Avançado* → *Acessar Coletor de Pix (não seguro)* → *Permitir*. O aviso de "app
não verificado" é esperado — o app não verificado é o seu próprio script.

O log abre com a versão da ponte e um **VEREDITO** que diz onde aquele e-mail
vai parar:

```
versão desta ponte: ponte-4  (compare com o campo "ponte" do /saude)
marcador 1 "recebeu um Pix / uma transferência de": ACHOU
marcador 2 "Valor recebido": ACHOU
sinal 3 "R$ ... DD MMM às HH:MM": ACHOU
pagador: MATHEUS SANTANA CANEJO
valor que o servidor vai ler: R$ 12,34  (pelo rótulo)
horário do e-mail (chave de dedup): 05 AGO às 18:51
--> Vira Pix de R$ 12,34 no painel. Etiqueta: caixa-enviado
```

Os **dois marcadores precisam dar ACHOU** pra passar na lista branca — mas
passar na lista branca não é virar dinheiro. Quem decide isso é a linha
**`valor que o servidor vai ler`**: se ela disser `NAO ACHOU`, o comprovante
entra no painel como "Valor não lido" e vai pra `caixa-revisar`.

Essa linha existe por causa do 31/08/2026: os dois marcadores davam ACHOU, o
veredito dizia "vira Pix", e o painel mostrava quatro "Valor não lido". O
diagnóstico não tinha como mostrar a diferença — agora tem.

O horário também importa: é ele que segura a dedup, como explicado na seção 9.

Como a busca agora pega tudo do Nubank, é normal o `testarBusca` cair numa
newsletter e responder `--> Comunicação comum do Nubank`. Não é defeito — é a
triagem trabalhando. Rode de novo depois de receber um Pix de verdade.

### 4.4. Enviar um de verdade

Rode **`testarEnvio`**. O log deve mostrar `enviado: {"status":"ok",...}` e o
Pix tem que aparecer no painel.

Rode **de novo na mesma mensagem**: agora tem que vir `{"status":"duplicado"}` e
nenhuma linha nova. Se criar linha nova, o horário do e-mail não está sendo
lido — volte pro `testarBusca` e olhe aquela linha do veredito.

### 4.5. Ligar o automático

Rode **`instalarGatilho`** uma vez. Ele cria o disparo de 1 em 1 minuto (e
remove um anterior, se houver, pra não empilhar).

Confira em **Gatilhos** (ícone de relógio) que existe **um** gatilho de
`coletar`. Em **Execuções** você vê cada rodada e o log dela — é o primeiro
lugar pra olhar quando algo parar.

### 4.6. Teste final, com dinheiro de verdade

Manda R$ 0,01 de outra conta pro seu Nubank. Em até um minuto o painel apita.

Se aparecer "Valor não lido", o texto cru está em `/brutos`, na aba *Não
reconhecidos*, e é de lá que sai o ajuste do regex. Ele fica guardado pelos
`RETENCAO_DIAS` (90 por padrão), então não precisa correr antes das 2h.

### 4.7. Duas lojas, um painel

São dois sócios, duas contas Google e duas contas Nubank, mas **um painel só**:
os Pix das duas caem na mesma lista, ordenados por horário, cada linha com o
nome da loja escrito.

| Código interno | Quem recebe | Aparece no painel como | Token |
|---|---|---|---|
| `murilo-vaporstore` | Gmail do Murilo | **Vapor Store** | `INGEST_TOKEN` |
| `matheus-royal-podsilha` | Gmail do Matheus | **Royal / Pods Ilha** | `INGEST_TOKEN_ROYAL` |

#### O token é a loja

Não existe, em lugar nenhum da requisição, um campo dizendo de qual loja é o
Pix. Quem responde isso é **o token que autenticou**. A diferença não é
elegância, é modo de falha:

| | Ponte mal configurada resulta em |
|---|---|
| Se a loja fosse declarada (`?loja=royal`) | Pix entra na **loja errada**, e passa despercebido porque a linha *parece* certa |
| Como está (token = loja) | **401**. Não entra nada, o e-mail fica sem etiqueta e volta na rodada seguinte |

Dois efeitos colaterais bons: cada sócio guarda só o próprio token, e o
`gmail-apps-script.gs` fica **idêntico** nas duas contas — muda só a propriedade
`INGEST_TOKEN` do projeto. Num sistema onde ponte copiada e colada já ficou meses
atrás do repositório, ter um arquivo só pra manter vale bastante.

#### Instalar a segunda ponte

Na conta Google do **Matheus**, repita a seção 4 inteira, com uma diferença só:

| Propriedade do script | Valor |
|---|---|
| `CAIXA_URL` | **o mesmo** de sempre |
| `INGEST_TOKEN` | o `INGEST_TOKEN_ROYAL` do EasyPanel |

O arquivo colado é o mesmo. As etiquetas `caixa-enviado`, `caixa-revisar` e
`caixa-ruido` nascem sozinhas na caixa dele.

Depois de rodar o `testarEnvio` lá, o `/saude` prova que chegou:

```json
{ "versao": "brand-refresh-1",
  "pontes": { "murilo-vaporstore": "ponte-4", "matheus-royal-podsilha": "ponte-4" } }
```

`null` numa ponte quer dizer "nunca mandou nada" — ou não foi instalada, ou o
token dela está errado e está tomando 401 calado. **A ponte da Vapor não precisa
ser tocada:** ela usa o `INGEST_TOKEN` de sempre.

#### O som toca pelas duas

Decisão de operação, tomada de propósito: **qualquer tablet apita por Pix de
qualquer loja**, e qualquer funcionário confere Pix de qualquer loja. O custo é
que no balcão da Vapor o número de bips dobra e metade não é de lá.

O que segura isso de pé é a conferência cruzada. O pulso de 1 s só para quando
alguém clica em *Conferir* — então quem ouve precisa poder agir, senão o painel
apitaria 15 minutos por um Pix que não é dele. **Se um dia o som passar a tocar
só pela própria loja, a conferência cruzada tem que sair junto**, ou o balcão
fica com um alarme que ele não consegue desligar.

### As três etiquetas

A ponte marca no Gmail o que já processou, e a etiqueta diz **o que o coletor
respondeu**:

| Etiqueta | Significa | Você olha? |
|---|---|---|
| `caixa-enviado` | Virou Pix no painel (ou já estava lá) | Não |
| `caixa-revisar` | Tem cara de comprovante e o parser **não conseguiu ler** | **Sim** |
| `caixa-ruido` | Comunicação comum do Nubank — fatura, promoção, extrato | Não |
| *(sem etiqueta)* | Não chegou — erro de rede, 401, servidor fora. Volta na próxima rodada | — |

Essa separação existe porque **o coletor responde 200 nos três primeiros
casos.** Com uma etiqueta só, um e-mail que o parser não entendeu era marcado
como resolvido e nunca mais voltava.

A terceira nasceu junto com a busca larga. Sem ela, a newsletter do Nubank
cairia em `caixa-revisar` e afogaria o comprovante de verdade — o mesmo sumiço
de antes, só que numa etiqueta em vez de na caixa de entrada. Quem decide entre
revisar e ruído é a `triagem` do `app.py`, e ela é **palpite, não porteiro**:
errar não perde e-mail, só guarda na gaveta errada.

Numa thread com mensagens de tipos diferentes, vale a **mais grave**:
`caixa-revisar` > `caixa-enviado` > `caixa-ruido`. O Gmail agrupa conversas, e
marcar a thread inteira como ruído esconderia o comprovante do meio dela.

Isso não é hipótese: aconteceu na virada do PicPay pro Nubank. A ponte foi
atualizada antes do servidor, mandou comprovantes do Nubank pro parser antigo,
recebeu `ignorado` com status 200, etiquetou tudo — e quando o parser novo
subiu, não havia mais nada pra reprocessar. Os Pix ficaram só no `/brutos`.

**Para reprocessar**, busque `label:caixa-revisar` no Gmail, remova a etiqueta e
espere um minuto. A ponte pega de novo. Vale pra qualquer e-mail etiquetado —
remover a etiqueta é sempre o jeito de devolver um e-mail pra fila, inclusive em
`caixa-ruido`.

E o reprocessamento agora é honesto: um e-mail reenviado que **continua** sem
ser reconhecido volta pra fila de revisão, em vez de ser marcado como resolvido.
Antes o servidor respondia `duplicado` pra qualquer texto repetido, então tirar a
etiqueta depois de mexer no regex marcava o e-mail como pronto — mesmo quando o
conserto não tinha pegado.

> Sempre que ajustar o parser, olhe o `label:caixa-revisar` antes das 2h. É a
> fila de e-mails que entraram como `ignorado` e ainda podem virar Pix.

### Cada loja tem uma ponte só

Se o gatilho for removido, se a autorização do script for revogada ou se o
Google suspender o projeto por cota, **aquela loja para** — e nada no painel
grita. A única pista é a linha "Última atualização há X" envelhecendo, que agora
nomeia a ponte atrasada.

As duas contas são independentes: a da Vapor pode estar coletando normalmente
enquanto a do Matheus está parada há horas. É exatamente por isso que a linha de
status mostra a ponte **mais atrasada** e não a mais recente.

Duas coisas que valem a pena saber antes de acontecerem:

**O Google avisa por e-mail quando o gatilho falha.** Não ignore esse e-mail: em
geral ele é o primeiro sinal de que a coleta parou.

**Conta `@gmail.com` comum tem 90 minutos de execução por dia.** Rodando de
minuto em minuto, uma rodada vazia gasta poucos segundos e o dia inteiro cabe —
mas cabe sem folga larga. Se as Execuções começarem a acusar limite de cota,
troque o `everyMinutes(1)` do `instalarGatilho` por `everyMinutes(5)` e rode a
função de novo. Custa até 5 minutos de atraso no apito. Conta Workspace tem 6
horas por dia e não chega perto disso.

---

## 5. Ligar o n8n de saída (opcional)

Só serve pra repassar o Pix pra outro lugar — WhatsApp, planilha, o que for. O
painel e o alerta sonoro funcionam sem isso; `N8N_WEBHOOK_URL` vazia
simplesmente não dispara nada.

Cria um workflow com gatilho **Webhook (POST)**, copia a URL e coloca em
`N8N_WEBHOOK_URL`. O coletor dispara sozinho a cada Pix novo:

```json
{
  "id": 42,
  "valor_centavos": 17639,
  "valor_reais": 176.39,
  "pagador": "Mateus Da Silva Assen",
  "recebido_em": "2026-07-27T15:41:02-03:00",
  "hora": "15:41",
  "canal": "nubank",
  "origem": "murilo-vaporstore",
  "origem_nome": "Vapor Store"
}
```

`origem` é a **loja**; `canal` é o **banco**. Hoje o canal é constante porque só
existe o Nubank — os dois campos são separados justamente pra que, no dia em que
entrar um segundo banco, eles possam variar de forma independente sem quebrar
quem consome.

O disparo roda em thread separada com timeout de 8s: n8n fora do ar **não**
impede o Pix de ser gravado nem atrasa a resposta.

---

## 6. Rotas

| Rota | O que é |
|---|---|
| `/` | Painel (exige senha). Só o dia da loja corrente |
| `/brutos` | Área do dono: *Pix por dia* (histórico), *Não reconhecidos* e *Testar API*. Exige a senha do painel **e** a `SENHA_BRUTOS` |
| `/brutos/csv?dia=AAAA-MM-DD` | CSV de um dia, pro Excel. Mesmas duas senhas |
| `/api/agente/pix` | API dos agentes, somente leitura (`AGENTE_PIX_TOKEN`). Contrato em `CONTRATO_PIX_AGENTE.md` |
| `/saude` | Healthcheck, sem autenticação |
| `/ingest/pix` | POST do Apps Script (exige token) |
| `/ingest/ping` | Heartbeat (exige token) |

O desbloqueio de `/brutos` vale **15 minutos** e depois pede a senha de novo. É
de propósito: a sessão do painel dura 30 dias, e uma segunda senha que durasse o
mesmo não protegeria nada.

`/ingest/ping` continua de pé, mas **ninguém bate nele hoje** — o relógio do
painel anda pelos Pix que chegam. Ele fica disponível pra quando você quiser
manter o relógio vivo em hora parada (veja *Limites*).

---

## 7. Alerta sonoro no painel

O funcionário confia no ouvido, não na tela. Por isso o som tem botão de teste
próprio, no rodapé: **▶ Testar alerta**.

O teste toca o mesmo bip de um Pix novo e pergunta **"Ouviu o alerta?"**. A
confirmação é humana de propósito — o navegador consegue mandar tocar, mas não
consegue saber se o tablet está no mudo, com volume zero ou com um fone
esquecido conectado. Um teste que se autoaprova mentiria justamente nesses casos.

- **"Sim, ouvi"** → confirma e a mensagem some sozinha em 10 segundos.
- **"Não ouvi"** → abre a lista do que checar e **fica na tela** até alguém
  resolver e testar de novo. Estado de problema não some sozinho.

Se o som estiver desligado na hora do teste, ele é **ligado automaticamente** e
a tela avisa que ligou. Um botão de teste mudo faria o funcionário concluir que
o alerta quebrou.

### O pulso: insiste até alguém conferir

Um bip único, no instante da chegada, se perde se ninguém estava no balcão. Por
isso o alerta **repete a cada 1 segundo enquanto houver Pix não conferido**, e
para no clique em *Conferir*.

Vale para **qualquer** pendente, inclusive os que já estavam na tela quando a
página carregou. É de propósito: se o tablet reinicia sozinho com Pix pendente,
esses são justamente os que correm mais risco de serem esquecidos, porque
ninguém viu chegar.

Cada Pix novo reabre a janela inteira de insistência.

**O pulso desiste depois de 15 minutos** (≈ 900 bips) e o Pix continua na lista,
sem tarja de conferido, esperando o clique. O motivo é de operação, não técnico:
se 15 minutos de insistência não chamaram ninguém, não tem ninguém lá, e
continuar apitando a noite toda só ensina o funcionário a desligar o som de vez
— e aí você perde os Pix de verdade.

O limite continua sendo **tempo**, e não contagem de bips, mesmo com o intervalo
de 1 s. A pergunta que ele responde é "tem alguém no balcão?", e a resposta não
muda com a densidade do alerta. O que mudou foi o volume de insistência dentro
da janela: 900 bips no pior caso, contra 300 do intervalo antigo. Se o pessoal
começar a desligar o som, é este número que está alto — mexa nele antes de
encurtar a janela.

Os dois números vivem no topo do `<script>` do `painel.html`, junto do `bip()`:

```js
const INTERVALO_PULSO = 1000;         // 1s entre bips
const LIMITE_PULSO = 15 * 60 * 1000;  // 15 min de insistência
```

### Duas armadilhas que o painel agora cobre

**O som voltava desligado a cada reload.** Reinício do tablet, aba reaberta,
bateria acabada — e ninguém percebe um som ausente. Agora a preferência fica
salva no navegador e sobrevive ao reload.

**O navegador suspende o áudio.** Por política de autoplay, ele exige um toque
na tela antes de liberar som. Com a aba muito tempo em segundo plano isso pode
voltar a acontecer. Quando acontece, aparece a faixa âmbar *"Som travado pelo
navegador"* — qualquer toque na tela destrava. O painel checa esse estado a cada
4 segundos, junto com a atualização da lista, então a faixa aparece sozinha sem
depender de alguém testar.

> O teste de som **não** verifica se os Pix estão chegando. Quem faz isso é a
> linha "Última atualização há X". São dois problemas diferentes.

---

## 8. Às 2h o painel zera, e nada é apagado

### O dia da loja

O "dia" deste sistema vai das **02:00 às 01:59** do dia seguinte, no horário de
São Paulo. 01:30 de terça ainda é o expediente de segunda. Tudo que fala em dia
(painel, `/brutos`, API dos agentes, retenção) usa a mesma regra: `ciclo_atual`,
`inicio_ciclo` e `fim_ciclo` no `app.py`.

### O que acontece às 2h

**O painel comum zera sozinho.** O `/api/pix` só devolve Pix do ciclo atual,
então às 02:00 a lista dos tablets fica vazia sem apagar nada. O
`/api/conferir` também só aceita Pix do ciclo atual: um Pix de ontem dá 404, e
ninguém confere Pix velho pelo tablet.

**Os dados continuam no banco.** Até a versão `brand-refresh-1`, às 2h a
tabela era esvaziada inteira (`DELETE FROM pix` + `VACUUM`), e o dia sumia.
Agora o dia anterior fica disponível para:

- **o dono**, no `/brutos` (aba *Pix por dia*), atrás da `SENHA_BRUTOS`;
- **os agentes**, pela API somente leitura (veja abaixo).

Funcionário e tablet **não** veem o histórico: a sessão do painel não abre o
`/brutos` sem a segunda senha, e o `/api/pix` não aceita dia nenhum além do
corrente.

### Retenção

O que roda às 2h agora é a **retenção**, que apaga só o que passou do prazo,
contado em ciclos:

| Variável | Padrão | Vale para |
|---|---|---|
| `RETENCAO_DIAS` | `90` | todas as linhas. `0` = guardar para sempre |
| `RETENCAO_IGNORADO_DIAS` | `7` | só `ignorado` (comunicação comum do Nubank, sem texto guardado). `0` = guardar para sempre |

Com 90, ficam o ciclo atual e os 90 anteriores inteiros, e o 91º anterior sai
de uma vez às 2h. Valor inválido ou negativo vira **guardar para sempre**, com
erro no log: numa variável que decide o que se apaga, um erro de digitação não
pode virar "apagar tudo".

Quando apaga alguma coisa, roda `VACUUM`: sem ele as páginas liberadas
continuariam legíveis dentro do `.db`.

O `heartbeat` nunca entra na retenção. Ele é status da ponte, não dado de
cliente.

Se o container estiver fora do ar às 2h, a retenção roda assim que ele subir.
Com dois workers do gunicorn, só um roda: o outro perde a corrida pelo marcador
`limpeza_pix` (o `UPDATE` condicional na tabela `manutencao`) e não faz nada.
Deploy no meio do dia não dispara retenção.

O log do container mostra:

```
retenção do ciclo 2026-12-11: 0 registros apagados (ciclos antes de 2026-09-12), 14 ignorados apagados (antes de 2026-12-04)
```

**O que isso muda na privacidade:** antes, nome e valor de cliente sumiam do
servidor toda madrugada. Agora ficam pelos `RETENCAO_DIAS`, inclusive o texto
bruto dos e-mails `ok`, `sem_valor` e `suspeito`. O `ignorado` continua sem
texto guardado. Quem chega nesses dados é só quem tem a `SENHA_BRUTOS` ou um
token de agente. Se quiser encurtar, baixe o `RETENCAO_DIAS`.

### /brutos: a área do dono

Login do painel **e** `SENHA_BRUTOS`, valendo 15 minutos. Três abas:

- **Pix por dia** (abre por padrão, no ciclo que acabou de fechar). Tem seletor
  de dia com ← →, total por loja e geral, quantos ficaram sem conferir, e a
  tabela com hora, loja, valor, pagador, status e "conferido às". Mostra só
  `ok` e `sem_valor`; suspeitos e ruído aparecem só como contagem. O botão
  **Baixar CSV** gera um arquivo que o Excel abre com acento certo (UTF-8 com
  BOM, separador `;`). Nome de pagador que começa com `=`, `+`, `-` ou `@` sai
  com apóstrofo na frente, para o Excel não executar como fórmula.
- **Não reconhecidos**: o conteúdo do `/brutos` de antes. Os 50 suspeitos e sem
  valor mais recentes, com texto bruto e o ciclo de cada um. A contagem do
  ruído por loja é **do ciclo atual**, como antes, e logo abaixo vem o total
  guardado (últimos `RETENCAO_IGNORADO_DIAS`).
- **Testar API**: chama a API dos agentes com um token que você cola na hora.
  O token não é salvo e some ao recarregar. Serve para testar sem terminal.

Tudo que vem de e-mail é escapado.

### API dos agentes

Os agentes cruzam os Pix do dia com o xFood e com o CRM toda madrugada. A rota é
`GET /api/agente/pix`, somente leitura, e o contrato completo para quem integra
está em **`CONTRATO_PIX_AGENTE.md`**.

- **Token próprio**, `AGENTE_PIX_TOKEN`. Vazio = API desligada (404).
- Só `Authorization: Bearer`, pelo mesmo motivo do `/ingest`: o Traefik derruba
  header próprio.
- O token dos agentes **não** abre `/ingest`, painel nem conferência. Os tokens
  das pontes **não** abrem a API. Não é cuidado, é construção: são funções de
  checagem diferentes, cada uma conhecendo só os próprios tokens.
- Se o `AGENTE_PIX_TOKEN` for igual a um token de ponte, a API fica desligada e
  o log acusa. Token repetido faria a chave de leitura também gravar Pix.
- Sem `dia`, vem o **último ciclo fechado**, que é o que conferência e
  fechamento usam. Com `dia` pode vir o ciclo de hoje, marcado
  `"fechado": false`. Intervalo `de`/`ate` de até 31 ciclos, e acima de 2.000
  linhas responde 400.
- **Nunca** devolve `texto_bruto` nem `dedup_hash`.
- Cada acesso fica no log (rota, período, status, quantidade de linhas), sem o
  token.

Gere o token com o mesmo comando da seção 1, e guarde só no EasyPanel e na
configuração do agente.

**Quando o CRM entrar**, ele vai precisar de um token próprio, para dar para
revogar um sem derrubar o outro. É uma variável nova lida pelo `_token_agente`,
que hoje conhece um token só.

### Como voltar atrás

O banco não mudou de forma: nenhuma coluna nova, só o índice
`idx_pix_status_recebido`, e índice não carrega dado. Fazer deploy do commit
anterior funciona com o mesmo `/data/pix.db`. A única diferença é que, às 2h
seguintes, o código antigo vai **apagar tudo** que estiver guardado, inclusive o
histórico acumulado por esta versão.

---

## 9. Como o parser lê o e-mail

### Duas variantes do mesmo aviso

O Nubank não manda um formato — manda dois, e os dois apareceram no mesmo dia:

| | Variante "Pix" | Variante "transferência" |
|---|---|---|
| Assunto | Você recebeu uma transferência **via Pix** | Você recebeu uma transferência |
| Título | Pix recebido com sucesso. | O valor recebido já está disponível na sua conta. |
| Frase | Você recebeu **um Pix** de `<NOME>` e o valor já **está** disponível | Você recebeu **uma transferência** de `<NOME>` e o valor já **tá** |
| Rótulo | Valor **R**ecebido: | Valor **r**ecebido: |

Muda a abertura, muda o título, muda até a caixa alta do rótulo. **O que não
muda** — e é só nisso que os regex se apoiam:

1. o nome terminado por ` e o valor`
2. o rótulo `valor recebido` antes do `R$`
3. o horário logo depois do valor

### Lista branca: dois marcadores, senão não é dinheiro

Só vira recebimento se **os dois** existirem no texto: a abertura (`recebeu um
Pix de` **ou** `recebeu uma transferência de`) **e** `Valor recebido`. Um
marcador só não basta.

Isso importa mais aqui do que parece: **metade do e-mail do Nubank é
propaganda.** O bloco "Com o Nubank, você tem mais praticidade na hora de fazer
um Pix" cita Pix cinco vezes, e nenhuma delas é dinheiro entrando. Com uma lista
branca frouxa, um e-mail de marketing viraria Pix falso no painel.

### Triagem: o que fazer com o que não passou

Como a ponte manda **tudo** que o Nubank escreve, o que fica de fora da lista
branca ainda precisa ser separado — senão a fila de revisão vira caixa de
entrada. São dois destinos, e a diferença é só se o texto tem cara de
comprovante **de recebimento**:

| Status | Quando | Etiqueta | Aparece no painel |
|---|---|---|---|
| `suspeito` | Acertou **pelo menos um** dos três sinais e **não** é transferência enviada | `caixa-revisar` | Não |
| `ignorado` | Comunicação comum **ou transferência enviada (`Valor Enviado`)** | `caixa-ruido` | Não |

Comprovantes de transferência **enviada** pelo próprio titular (*"Transferência
realizada com sucesso"* / *"Transferência realizada para outra conta do Nubank"*
com `*Valor Enviado:*`) também trazem o cartão `R$ XX,XX` + `DD MMM às HH:MM`.
Por isso `e_saida_nubank` exige dois marcadores de saída **e** a ausência dos
marcadores de recebimento (`Você recebeu...` e `Valor recebido`), mandando-os
para `ignorado` (`caixa-ruido`, sem guardar texto bruto) em vez de gerar falsos
positivos em `suspeito`. Na primeira subida da versão `dedup-id-1`, as saídas
que já tinham caído em `suspeito` são reclassificadas uma vez para `ignorado`.

E um terceiro, para comprovante **reconhecido** que chegou fora de hora:

| Status | Quando | Etiqueta | Aparece no painel |
|---|---|---|---|
| `antigo` | A data do e-mail é de um dia da loja anterior e ele chegou com mais de 1h de atraso | `caixa-enviado` (o servidor responde `duplicado`) | Não, nem nos totais |

Ele existe por causa do "bug da manhã": o Gmail agrupa os comprovantes numa
conversa só, o primeiro Pix do dia tira a conversa da etiqueta e a ponte
reenvia a conversa inteira, inclusive os de ontem. Quando o banco ainda era
apagado às 2h, eles voltavam ao painel como Pix novos, todos com o horário da
chegada. Um Pix das 01:58 que chega às 02:03 não entra nessa regra e aparece
normalmente. Na primeira subida da versão `reenvio-antigo-1`, as linhas que já
tinham entrado assim são reclassificadas uma vez (nada é apagado).

Os três sinais:

1. a abertura — `recebeu um Pix de` / `recebeu uma transferência de`
2. o rótulo `valor recebido`
3. **a cifra colada num carimbo de hora** — `R$ 176,00  06 AGO às 11:38`

O terceiro é o mais valioso, e é o que fecha o buraco de verdade: ele **não
depende de uma palavra sequer da redação**. Se o Nubank reescrever o e-mail
inteiro — título novo, frase nova, rótulo novo — e mantiver só o cartãozinho
cinza com valor e hora, o comprovante ainda cai em `caixa-revisar` em vez de
sumir. Já a fatura ("R$ 1.240,00, vence em 10 AGO") não tem hora e não dispara.

**Isso é triagem, não porteiro.** Errar aqui não perde e-mail nenhum: os dois
status ganham etiqueta no Gmail, e remover a etiqueta devolve o e-mail pra fila.
A garantia é *nada desaparece*; acertar a gaveta é conforto.

### O que o funcionário vê — e o que ele não vê

Com a rede larga, a correspondência inteira do banco passa pelo servidor. Ela
**não chega no balcão**, e por dois mecanismos independentes:

- O `/api/pix` usa **lista de permissão** (`status IN ('ok','sem_valor')`), não
  lista de exclusão. Status novo não herda a vaga por descuido — tem que ser
  adicionado ali de propósito.
- O texto do que entra como `ignorado` **nem é gravado**. Só fica a marca de que
  passou, e o `/brutos` mostra a contagem em vez do conteúdo. Fatura, limite e
  proposta de empréstimo não existem dentro do banco de dados; texto que não é
  guardado não vaza.

Se um comprovante cair em `ignorado` por engano, o texto dele está inteiro no
Gmail sob `label:caixa-ruido` — que é o caminho de recuperação de verdade. O
`/brutos` sempre foi conveniência pra calibrar regex, nunca o lugar onde o
e-mail se salva.

### O e-mail é HTML puro — não existe `text/plain`

Isso muda o jogo em relação ao canal anterior. O `Content-Type` do e-mail é
`text/html` e ponto: quem produz o texto é o Gmail, achatando as tags. Por isso
a quebra de linha **não é confiável** — ela depende de como cada `<br>` e `</p>`
foram traduzidos, e isso pode mudar sem aviso.

Todos os regex atravessam quebra de linha de propósito. Nenhum conta linhas ou
posições: cada um procura o **rótulo** e pega o que vem depois.

Depois de achatado, o miolo fica assim (variante "transferência"):

```
O valor recebido já está disponível na sua conta.
Olá, <SEU NOME>.
Você recebeu uma transferência de Sabrina Ribeiro Silva e o valor já tá
na sua conta do Nubank.
Valor recebido:
R$ 0,17
05 AGO às 19:28
```

O nome vem no meio da frase, terminado por ` e o valor` — não numa linha
própria como no PicPay. O valor sai de `valor recebido`, nunca do primeiro `R$`
do texto (que pode ser promoção). Se o rótulo faltar, vira `sem_valor` e cai no
`/brutos` com o texto inteiro, pro regex se ajustar com o caso real na mão.

#### O asterisco do negrito — 31/08/2026

Em 31/08/2026, às 15:44, o Nubank trocou o template (os assets passaram a vir
de `cdn.nubank.com.br/core-marketing/emails-brand-refresh-2026/…`) e o rótulo
virou **negrito**:

```html
<strong>Valor recebido:</strong><br>R$ 157,99<br>31 AGO às 17:31
```

O Gmail achata negrito como `*texto*` no corpo em texto puro que a ponte
manda. O asterisco caiu exatamente entre o rótulo e a cifra, o regex do valor
exigia só espaço e dois-pontos ali, e **quatro comprovantes apareceram como
"Valor não lido"** — o dinheiro não sumiu (a lista branca continuou passando),
mas o caixa não sabia de quanto era.

A leitura do valor passou a ter duas camadas:

1. **Pelo rótulo** (`NUBANK_VALOR_RE`) — continua ancorado em `valor recebido`,
   mas agora atravessa ruído de **formatação** até a cifra: `*`, `_`, `:`,
   travessão, bullet, quebra de linha e invisíveis (`nbsp`, `zwsp`, `zwnj`,
   word-joiner). A classe **não tem letra nem dígito**, e isso é o ponto: ela
   trava na primeira palavra de verdade, então um `Valor recebido: tarifa de
   R$ 5,00` **não** vira dinheiro.

2. **Pelo cartão de valor** (`NUBANK_CARTAO_VALOR`), só se a primeira falhar —
   a cifra colada no carimbo de hora (`R$ 157,99  31 AGO às 17:31`), procurada
   **somente depois** do rótulo. Esse par não depende de uma palavra sequer da
   redação, então sobrevive a uma reescrita inteira do e-mail; e limitá-lo ao
   trecho posterior ao rótulo é o que impede um `R$` de rodapé ou de promoção
   de virar recebimento.

Valor e horário saem do **mesmo match**, nos dois caminhos. Separados, uma
próxima mexida do Nubank poderia quebrar só um dos dois e o painel mostraria
valor certo com horário de outro e-mail — e o horário é a chave de dedup.

### Dedup: ID único do e-mail / transação (com fallback legado)

O e-mail atual do Nubank não traz E2EID nem número de comprovante no corpo.
Antes da `ponte-5` / `dedup-id-1`, a chave era `loja + valor + nome + horário`,
o que descartava um segundo Pix idêntico (mesmo pagador, mesmo valor, mesma
loja e mesmo minuto).

Agora a deduplicação segue esta prioridade:

1. **E2E / ID da transação no corpo** (`tx|<origem>|<id>`), caso o banco passe
   a incluir um E2EID BACEN (`E...` de 32 caracteres) ou `ID da transação`.
2. **Identificador único do e-mail** enviado pela `ponte-5` na URL: cabeçalho
   RFC `Message-ID` (`msgid|<origem>|<message_id>`) ou, se ausente, UID do
   Gmail (`gmail|<origem>|<msg.getId()>`).
3. **Fallback legado** (`loja + valor + nome + horário` para `ok`;
   `raw|loja|texto` nos demais status), usado apenas quando nenhum ID único
   existe (por exemplo, ponte antiga ou teste manual via `curl`).

**Migração sem duplicar histórico:** linhas antigas gravadas antes da `dedup-id-1`
têm `id_externo = NULL` e o `dedup_hash` legado. Quando a `ponte-5` reenvia um
e-mail já processado antes da migração, o servidor encontra a linha legada sem
`id_externo`, vincula o novo `id_externo` a ela e responde `duplicado` — sem
criar linha nova. Já dois Pix novos idênticos no mesmo minuto chegam com
`Message-ID` / UID distintos e entram como duas linhas separadas.

O horário usado no fallback continua sendo **o que o próprio e-mail declara**
(`05 AGO às 18:51`), não o instante em que ele chegou no coletor, para que
retentativas da ponte antiga não dupliquem. E a **loja (`origem`)** continua
entrando em todas as chaves: são duas contas Nubank independentes.

O custo dessa escolha está nos *Limites conhecidos*, e é real. Leia.

### Quando o Nubank mudar o texto

1. Copia o texto cru de `/brutos`, aba *Não reconhecidos* (fica guardado pelos
   `RETENCAO_DIAS`). Se o e-mail
   não estiver lá, procura `label:caixa-ruido` no Gmail — a triagem pode ter
   errado a gaveta, e o texto do que vira ruído não é guardado no servidor
2. Ajusta o regex correspondente no `app.py` — os nomes começam com `NUBANK_`
3. Roda o `testarBusca` no Apps Script: o veredito diz na hora se voltou a casar
4. Deploy, e bumpa o `VERSAO` pra conseguir provar pelo `/saude` que subiu
5. **No Gmail, busca `label:caixa-revisar` e remove a etiqueta** — a ponte
   reprocessa os e-mails que tinham entrado como `suspeito`

O passo 5 é o que transforma o conserto do regex em Pix no painel. Sem ele,
você arruma o parser e os comprovantes antigos continuam de fora.

Se você mexeu no `.gs` em vez do `app.py`, o passo 4 é outro: colar o arquivo no
`script.google.com` **e bumpar o `VERSAO_PONTE`**. Deploy não leva o `.gs` junto.

> **Ordem do deploy:** servidor primeiro, Apps Script depois. Ponte nova
> mandando pra servidor velho recebe `ignorado` com status 200 — e aí os
> comprovantes vão parar no `caixa-revisar` em vez do painel. Não é perda
> definitiva (é pra isso que a etiqueta existe), mas é meia hora de susto.

### As duas versões, e por que elas existem

`/saude` devolve campos de **códigos diferentes**:

```json
{ "versao": "brand-refresh-1",
  "pontes": { "murilo-vaporstore": "ponte-4", "matheus-royal-podsilha": "ponte-4" } }
```

`versao` é o servidor, que sobe por deploy. Cada entrada de `pontes` é o
`VERSAO_PONTE` que aquele Apps Script declarou da última vez que mandou um
e-mail — e esse **não sobe por deploy nenhum**: o `gmail-apps-script.gs` é
copiado e colado à mão dentro do `script.google.com`, e o Google não tem ideia de
que este repositório existe. Com duas contas, agora **cada uma pode ficar pra
trás sozinha**.

Foi exatamente aí que o Pix de R$ 176 se perdeu. O filtro de assunto tinha sido
corrigido no repositório (commit `a7ea593`), a correção estava certa, e a ponte
no Google continuou meses rodando a versão antiga. **O conserto existia e não
estava rodando**, e nada no sistema reclamava.

Por isso: **toda vez que colar o `.gs` num dos Apps Script, bumpe o
`VERSAO_PONTE`** — e cole nos **dois**, senão as contas ficam em versões
diferentes. Confira no `/saude` que as duas entradas de `pontes` mudaram. A que
não bater com o arquivo está rodando código velho, e é o primeiro lugar pra
olhar quando um comprovante daquela loja sumir.

O importante: **e-mail não reconhecido nunca vira confirmação de dinheiro.**
Ele é guardado e fica visível, mas não aparece como Pix confirmado no painel.

---

## 10. Worker IMAP IDLE (Pix em segundos)

O Apps Script (seção 4) roda de 1 em 1 minuto. Para o Pix do Nubank aparecer no
painel em **segundos**, o repositório traz o `imap_worker.py`: um worker em
Python que mantém uma conexão **IMAP IDLE** aberta por conta Gmail e envia os
e-mails pro `/ingest/pix` assim que eles chegam.

**Ele convive com o Apps Script sem duplicar nada:**

- Escuta a pasta **"Todos os e-mails"** localizada pela flag special-use
  `\All` (funciona em português, inglês ou qualquer idioma da conta), não só a
  `INBOX`.
- Lê em modo somente leitura (`readonly=True` + `BODY.PEEK`): **não marca como
  lido** e **não mexe em etiquetas** — as etiquetas `caixa-enviado`,
  `caixa-revisar` e `caixa-ruido` continuam sendo do Apps Script.
- Envia o mesmo `Message-ID` e o `X-GM-MSGID` em hexadecimal minúsculo (igual
  ao `msg.getId()` do Apps Script). Quando o Apps Script ou a conta backup
  reenvia o mesmo e-mail segundos depois, o servidor devolve `duplicado` e o
  painel fica com uma linha só.
- Roda uma thread por conta, renova o IDLE a cada ~25 min e reconecta com
  backoff se a rede oscilar. Conta sem variável preenchida é pulada com aviso
  no log, sem derrubar as demais.

### 10.1. Como gerar a senha de app do Gmail

O Gmail não aceita a senha normal da conta via IMAP — é obrigatório usar uma
**Senha de app** (16 letras), gerada separadamente em **cada** conta Google
(`vapor`, `vaporreserva`, `royal`, `royalreserva`):

1. Acesse [myaccount.google.com](https://myaccount.google.com) logado na conta
   Gmail desejada → **Segurança**.
2. Ative a **Verificação em duas etapas** (2FA). O Google só libera senhas de
   app depois que o 2FA está ligado.
3. Na barra de busca da Conta Google, procure por **"Senhas de app"** (ou abra
   direto [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords)).
4. Informe um nome (ex.: `pix-caixa-imap`) e clique em **Criar**.
5. Copie os 16 caracteres gerados (o worker remove espaços automaticamente se
   você colar no formato `aaaa bbbb cccc dddd`) e guarde na variável
   `IMAP_<NOME>_SENHA` correspondente.
6. No Gmail dessa conta, confira em **Configurações → Ver todas as
   configurações → Encaminhamento e POP/IMAP** que o **IMAP está ativado**, e
   em **Marcadores** que **"Todos os e-mails"** está com **Mostrar em IMAP**
   marcado.

### 10.2. Subir o serviço no EasyPanel

Crie um **segundo serviço** no mesmo projeto do EasyPanel, apontando pro mesmo
repositório:

- **Serviço:** App
- **Builder:** **Dockerfile** (o **mesmo `Dockerfile`** do coletor web)
- **Comando (Start Command):** `python imap_worker.py`
- **Domínio:** **sem domínio** (o worker só faz conexões de saída; não expõe
  HTTP)
- **Volume:** **não precisa** (o banco continua no serviço web em `/data`)

#### Variáveis de ambiente do worker

```
CAIXA_URL=https://caixa.seudominio.com
IMAP_CONTAS=vapor,vaporreserva,royal,royalreserva

IMAP_VAPOR_USER=vapor@gmail.com
IMAP_VAPOR_SENHA=<senha de app da conta vapor>
IMAP_VAPOR_TOKEN=<mesmo valor de INGEST_TOKEN (Vapor Store)>

IMAP_VAPORRESERVA_USER=vaporreserva@gmail.com
IMAP_VAPORRESERVA_SENHA=<senha de app da conta vaporreserva>
IMAP_VAPORRESERVA_TOKEN=<mesmo valor de INGEST_TOKEN (Vapor Store)>

IMAP_ROYAL_USER=royal@gmail.com
IMAP_ROYAL_SENHA=<senha de app da conta royal>
IMAP_ROYAL_TOKEN=<mesmo valor de INGEST_TOKEN_ROYAL (Royal / Pods Ilha)>

IMAP_ROYALRESERVA_USER=royalreserva@gmail.com
IMAP_ROYALRESERVA_SENHA=<senha de app da conta royalreserva>
IMAP_ROYALRESERVA_TOKEN=<mesmo valor de INGEST_TOKEN_ROYAL (Royal / Pods Ilha)>
```

- `vapor` e `vaporreserva` usam o mesmo token da origem `murilo-vaporstore`
  (`INGEST_TOKEN`).
- `royal` e `royalreserva` usam o mesmo token da origem `matheus-royal-podsilha`
  (`INGEST_TOKEN_ROYAL`).
- Se quiser subir primeiro só uma ou duas contas, deixe as outras vazias (ou
  remova-as de `IMAP_CONTAS`): qualquer conta incompleta é pulada com aviso no
  log sem afetar as demais.
- Os logs saem direto em `stdout` com horário, nome da conta e status
  (`ok`, `duplicado`, `sem_valor`, `suspeito`, `ignorado`), sem nunca registrar
  senhas ou tokens.

---

## Limites conhecidos

**Não é fonte de verdade.** É tela de conferência. O rodapé instrui a conferir no
app em caso de dúvida ou valor alto — mantenha esse texto.

**A ponte não tem deploy — ela tem copiar e colar, agora em duas contas.** É o
ponto mais frágil do sistema, e o que já custou um Pix: o `.gs` corrigido no
repositório não chega no Google sozinho, e ninguém percebe a diferença. Com duas
contas o risco dobra, porque dá pra colar numa e esquecer da outra. O objeto
`pontes` do `/saude` existe pra tornar isso visível, mas ele só **denuncia** a
deriva — não impede. Confira as duas depois de toda alteração no `.gs`.

**Uma ponte por loja, e frágil em pontos que não são seus.** Gmail, autorização
do script e cota do Apps Script: qualquer um dos três parando derruba a coleta
**daquela loja**. Não existe backup local como havia no celular — o e-mail continua na
caixa, mas ninguém o lê sozinho depois.

O consolo é que o e-mail **não se perde**: se a ponte ficou dias fora, é só
tirar as etiquetas `caixa-enviado` / `caixa-revisar` / `caixa-ruido` e alargar o
`newer_than` da busca que o script reenvia tudo. A dedup segura o que já tinha
entrado, porque a chave usa o horário declarado no e-mail e não muda com o
reenvio.

**O relógio mede venda, não ponte.** O ping só acontece quando chega e-mail. Não
existe batida periódica, então **"Última atualização há 2 horas" pode ser tanto
ponte morta quanto loja parada** — a tela não sabe diferenciar e não vai fingir
que sabe.

Com duas lojas, a linha passa a mostrar a **ponte mais atrasada**, e a nomear
qual é: *"Royal / Pods Ilha sem atualização há 2 horas"*. Antes ela mostrava a
mais recente, o que com duas pontes era um bug de esconder problema — a loja que
parou de mandar ficava atrás da que continua vendendo, e a linha seguia verde
afirmando que estava tudo em dia.

Consequência prática: `LIMITE_HEARTBEAT_MIN` (60 min) precisa ser maior que a
maior hora morta normal da loja. Se a linha ficar âmbar todo dia sem motivo, o
pessoal aprende a ignorá-la e você perde o aviso justamente no dia em que ele
for verdadeiro. Suba o número antes que isso aconteça.

Se um dia quiser o relógio medindo a ponte de verdade, é uma função a mais no
Apps Script batendo em `/ingest/ping` a cada 10 minutos — a rota já existe e já
aceita o mesmo token.

**O painel não grita.** Por decisão de projeto não existe faixa de alarme nem
aviso de "ponte offline": a única pista é a linha **"Última atualização há X"**,
que fica verde e vira âmbar depois de `LIMITE_HEARTBEAT_MIN`. Isso evita alarme
falso — mas significa que uma ponte morta é discreta. Se ninguém olhar a linha,
ninguém percebe.

**Dois Pix iguais no mesmo minuto (resolvido com `ponte-5` + `dedup-id-1`).**
Com a `ponte-5` enviando `msg` (`msg.getId()`) e `message_id` (RFC `Message-ID`),
cada e-mail do Nubank vira um registro independente mesmo quando o mesmo cliente
envia o mesmo valor duas vezes no mesmo minuto na mesma loja. O limite antigo
(colisão no mesmo minuto) só permanece ativo como fallback enquanto alguma conta
ainda rodar ponte antiga (`ponte-4` ou anterior) sem enviar ID. Confira em
`/saude` que as duas lojas estão em `ponte-5`.

**O som não distingue loja, e isso foi escolhido.** Todo tablet apita por Pix de
qualquer loja, e qualquer funcionário confere Pix de qualquer loja. No balcão da
Vapor isso dobra o número de bips e metade não é de lá — o risco conhecido é
alguém desligar o som, que é justamente como se perde um Pix de verdade. As duas
metades andam juntas: **se um dia o som passar a tocar só pela própria loja, a
conferência cruzada tem que sair junto**, senão o balcão fica com um alarme de
15 minutos que ele não consegue desligar.

**Conferência diária, agora com dois extratos.** No fechamento, cruza o extrato
de **cada** conta Nubank com o que passou pelo painel — é o que pega qualquer
Pix que uma das pontes perdeu. O painel do balcão zera às 2h, mas o dia
continua no `/brutos` (aba *Pix por dia*, com total por loja e CSV) e na API dos
agentes, que fazem esse cruzamento de madrugada. O extrato continua sendo a
fonte de verdade: o coletor só sabe o que conseguiu ler dos e-mails.
