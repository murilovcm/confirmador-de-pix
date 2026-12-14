"""
Coletor de Pix — serviço independente.

Recebe TUDO que o Nubank manda por e-mail — de um Apps Script que lê o Gmail e
posta o corpo aqui — e é aqui, e só aqui, que se decide o que é dinheiro.
Parseia, deduplica, grava em SQLite, empurra para o n8n e serve o dashboard.

A ponte não filtra mais nada, e isso é a lição mais cara deste projeto: filtro
do lado do Gmail descarta e-mail sem deixar rastro nenhum, e já escondeu dois
comprovantes por causa de assunto que o banco mudou sem avisar. Aqui, o que não
é reconhecido vira linha visível e recuperável. Ver `triagem` mais abaixo.

Já passaram por aqui dois canais aposentados: notificação do app do Mercado
Pago via MacroDroid no celular, e o e-mail do PicPay. Os parsers dos dois
saíram junto com eles — código morto que sabe transformar texto em dinheiro é
risco, não conveniência. Estão no histórico do git se um dia voltarem.

Não compartilha código nem banco com a royal-loja.
"""

import csv
import hashlib
import hmac
import io
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from html import escape

import requests
from flask import (
    Flask, Response, g, jsonify, redirect, render_template, request, session,
    url_for
)
from markupsafe import Markup

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("pix-caixa")

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "")
app.permanent_session_lifetime = timedelta(days=30)

TZ = timezone(timedelta(hours=-3))
DB_PATH = os.environ.get("DB_PATH", "/data/pix.db")
PAINEL_SENHA = os.environ.get("PAINEL_SENHA", "")
SENHA_BRUTOS = os.environ.get("SENHA_BRUTOS", "")
N8N_WEBHOOK = os.environ.get("N8N_WEBHOOK_URL", "").strip()
# Depois disso o painel pinta a idade da ultima atualizacao de ambar. Nao gera
# alarme nem faixa: so tira o verde de quem afirma que esta tudo em dia.
# Como o ping so acontece quando chega e-mail, este numero mede "tempo sem Pix
# nenhum", nao "ponte caiu". Menor que a maior hora morta da loja = alarme falso.
LIMITE_HEARTBEAT_MIN = int(os.environ.get("LIMITE_HEARTBEAT_MIN", "60"))

# --------------------------------------------------------------------------
# As origens — e o token de cada uma
#
# São dois sócios, duas contas Google e duas contas Nubank, mas UM painel só: os
# Pix das duas caem na mesma lista, cada linha carimbada com o nome da loja.
#
# O TOKEN É A ORIGEM. Não existe campo "de qual loja é isto" em lugar nenhum da
# requisição — quem responde essa pergunta é o token que autenticou. A diferença
# não é elegância, é modo de falha:
#
#   origem declarada -> ponte mal configurada lança Pix na loja errada, e isso
#                       passa despercebido porque a linha PARECE certa.
#   origem do token  -> ponte mal configurada leva 401 e não entra nada. O
#                       e-mail fica sem etiqueta e volta na rodada seguinte.
#
# De quebra, cada sócio guarda só o próprio token, e o gmail-apps-script.gs fica
# IDÊNTICO nas duas contas — muda só a propriedade INGEST_TOKEN do projeto. Num
# sistema onde ponte copiada e colada já ficou meses atrás do repositório (veja
# VERSAO_PONTE no .gs), ter um arquivo só pra manter vale muito.
#
# INGEST_TOKEN continua sendo o da Vapor Store, com o mesmo nome de sempre: a
# ponte que já roda hoje não precisa ser tocada pra continuar funcionando.
ORIGENS = {
    "murilo-vaporstore": {
        "nome": "Vapor Store",
        "token": os.environ.get("INGEST_TOKEN", ""),
    },
    "matheus-royal-podsilha": {
        "nome": "Royal / Pods Ilha",
        "token": os.environ.get("INGEST_TOKEN_ROYAL", ""),
    },
}

# Pra onde vão as linhas que já existiam antes deste campo, e a ponte antiga
# chamada "email". A Vapor Store era a única fonte até aqui.
ORIGEM_ANTIGA = "murilo-vaporstore"


def nome_origem(codigo: str) -> str:
    """Rótulo curto, pro balcão. Origem desconhecida devolve o próprio código em
    vez de vazio: linha sem carimbo é pior que linha com carimbo feio."""
    return ORIGENS.get(codigo, {}).get("nome") or codigo or "?"

# Hora em que o dia da loja vira. A loja já fechou, não há pedido em voo.
# O nome ficou de quando a esta hora o histórico era APAGADO; hoje ela só marca
# a virada do ciclo (o painel zera sozinho) e a hora da retenção. Ver
# "Ciclo da loja" mais abaixo. O nome não muda porque já está no EasyPanel.
HORA_LIMPEZA = int(os.environ.get("HORA_LIMPEZA", "2"))

# Quanto tempo o desbloqueio de /brutos vale antes de pedir a senha de novo.
VALIDADE_BRUTOS_MIN = 15

# Teto da API dos agentes. Um dia cabe com folga numa resposta só; passar
# disto quer dizer que o pedido foi largo demais, não que falta paginação.
AGENTE_MAX_CICLOS = 31
AGENTE_MAX_LINHAS = 2000
# O que a API aceita em `status=`. `ignorado` fica de fora: é a correspondência
# comum do banco, sem texto guardado, e não tem nada que um agente precise.
AGENTE_STATUS_PERMITIDOS = ("ok", "sem_valor", "suspeito")
AGENTE_STATUS_PADRAO = ("ok", "sem_valor")

# Marcador de build — serve pra provar qual versão do código está rodando
# no container. Bumpar a cada deploy que precise ser verificado.
# TEMPORÁRIO: remover junto com /saude/headers quando o 401 estiver resolvido.
VERSAO = "dedup-id-1"


def relogio() -> datetime:
    """O relógio do serviço, num lugar só.

    Tudo que pergunta "que horas são" passa por aqui — os testes trocam esta
    função para viver às 01:59 e às 02:00 sem esperar a madrugada."""
    return datetime.now(TZ)


def _int_env(nome: str, padrao: int) -> int:
    """Lê um número de dias do ambiente, NA HORA, e nunca derruba o serviço.

    Valor inválido ou negativo vira 0 = guardar para sempre, com erro no log.
    É o lado seguro pra errar numa variável que decide o que se apaga: um
    `RETENCAO_DIAS=9O` digitado errado não pode virar "apagar tudo"."""
    bruto = os.environ.get(nome, "").strip()
    if not bruto:
        return padrao
    try:
        n = int(bruto)
    except ValueError:
        log.error("%s=%r inválido — guardando para sempre até corrigir", nome, bruto)
        return 0
    if n < 0:
        log.error("%s=%r negativo — guardando para sempre até corrigir", nome, bruto)
        return 0
    return n


def retencao_dias() -> int:
    return _int_env("RETENCAO_DIAS", 90)


def retencao_ignorado_dias() -> int:
    return _int_env("RETENCAO_IGNORADO_DIAS", 7)


# --------------------------------------------------------------------------
# Banco
# --------------------------------------------------------------------------

ESQUEMA = """
CREATE TABLE IF NOT EXISTS pix (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    valor_centavos  INTEGER,
    pagador         TEXT,
    texto_bruto     TEXT NOT NULL,
    status          TEXT NOT NULL,          -- ok | sem_valor | suspeito | ignorado | antigo
    dedup_hash      TEXT NOT NULL UNIQUE,
    recebido_em     TEXT NOT NULL,
    conferido_em    TEXT,
    conferido_por   TEXT,
    -- Qual loja recebeu. Vem do token que autenticou, nunca do corpo da
    -- requisicao. Ver ORIGENS.
    origem          TEXT,
    -- Identificador único externo (E2E/ID da transação, Message-ID ou UID do
    -- Gmail). NULL em registros legados (pré-migração) ou quando a ponte não
    -- envia ID. Índice único criado no init_db após o ALTER TABLE.
    id_externo      TEXT
);
CREATE INDEX IF NOT EXISTS idx_pix_recebido_em ON pix(recebido_em DESC);
CREATE INDEX IF NOT EXISTS idx_pix_status ON pix(status);
-- Para as consultas por ciclo (painel, /brutos, API dos agentes) depois que o
-- banco passou a guardar meses em vez de um dia. Só índice: nenhuma coluna
-- muda, e apagar o índice não perde dado nenhum.
CREATE INDEX IF NOT EXISTS idx_pix_status_recebido ON pix(status, recebido_em);

CREATE TABLE IF NOT EXISTS heartbeat (
    origem      TEXT PRIMARY KEY,
    ultimo_ping TEXT NOT NULL,
    -- Versão que a ponte declarou na última vez que bateu aqui. Ver
    -- VERSAO_PONTE no gmail-apps-script.gs: o arquivo é colado à mão dentro do
    -- script.google.com, e sem isto não há como saber, de fora, se o que está
    -- rodando lá é o mesmo código do repositório.
    versao      TEXT
);

CREATE TABLE IF NOT EXISTS manutencao (
    chave           TEXT PRIMARY KEY,
    ultima_execucao TEXT NOT NULL
);
"""


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=10)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL")
        g.db.execute("PRAGMA busy_timeout=5000")
    return g.db


@app.teardown_appcontext
def fechar_db(_=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.executescript(ESQUEMA)
    # Banco novo já nasce com o ciclo corrente marcado como feito: sem isso,
    # um deploy às 15h dispararia a limpeza na hora e levaria o dia junto.
    con.execute(
        "INSERT OR IGNORE INTO manutencao (chave, ultima_execucao) VALUES (?, ?)",
        ("limpeza_pix", ciclo_atual()),
    )
    # Sobra da ponte do celular, aposentada. A tabela heartbeat nao e limpa as
    # 2h, entao essa linha ficaria parada pra sempre no banco fingindo ser uma
    # ponte que ninguem mais alimenta.
    con.execute("DELETE FROM heartbeat WHERE origem = 'celular'")
    # Banco que já existia não ganha a coluna pelo CREATE ... IF NOT EXISTS.
    # Sem esta linha, o campo que prova a versão da ponte só apareceria em
    # instalação nova — justo onde ele não faz falta.
    if "versao" not in {c[1] for c in con.execute("PRAGMA table_info(heartbeat)")}:
        con.execute("ALTER TABLE heartbeat ADD COLUMN versao TEXT")
        log.info("heartbeat: coluna 'versao' adicionada")

    # Mesmo caso, pra coluna que diz de qual loja veio o Pix. O que já estava
    # gravado é anterior ao Matheus entrar, então é tudo Vapor Store.
    if "origem" not in {c[1] for c in con.execute("PRAGMA table_info(pix)")}:
        con.execute("ALTER TABLE pix ADD COLUMN origem TEXT")
        log.info("pix: coluna 'origem' adicionada")
    con.execute("UPDATE pix SET origem = ? WHERE origem IS NULL", (ORIGEM_ANTIGA,))

    # Coluna do identificador único externo (E2E/ID do Pix, Message-ID ou UID
    # do Gmail). Fica NULL nas linhas antigas, e o índice único parcial garante
    # unicidade só onde existe ID sem tocar nas linhas legadas.
    if "id_externo" not in {c[1] for c in con.execute("PRAGMA table_info(pix)")}:
        try:
            con.execute("ALTER TABLE pix ADD COLUMN id_externo TEXT")
            log.info("pix: coluna 'id_externo' adicionada")
        except sqlite3.OperationalError as e:
            if "duplicate column name" not in str(e).lower():
                raise
    con.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_pix_id_externo
           ON pix(id_externo) WHERE id_externo IS NOT NULL"""
    )

    # A ponte antiga se chamava "email", de quando existia uma só. Renomear em
    # vez de deixar as duas: sem isso o painel mostraria uma ponte fantasma
    # envelhecendo pra sempre ao lado da real. Mesmo motivo do DELETE acima.
    #
    # OR IGNORE + DELETE porque `origem` é PRIMARY KEY: se a ponte nova já tiver
    # batido antes desta subida, as duas linhas existem ao mesmo tempo e o
    # UPDATE puro estouraria com IntegrityError, derrubando o init_db inteiro.
    # Nesse caso a linha nova é a boa e a velha vai embora.
    con.execute(
        "UPDATE OR IGNORE heartbeat SET origem = ? WHERE origem = 'email'",
        (ORIGEM_ANTIGA,),
    )
    con.execute("DELETE FROM heartbeat WHERE origem = 'email'")
    con.commit()
    reclassificar_reenvios_antigos(con)
    reclassificar_saidas_suspeitas(con)
    con.close()
    log.info("banco pronto em %s", DB_PATH)


def reclassificar_reenvios_antigos(con):
    """Uma vez só: tira do painel e dos totais o que já entrou pelo bug da manhã.

    Antes de e_reenvio_antigo existir, o comprovante de ontem reenviado entrava
    como `ok` com o horário da chegada. Aqui ele vira `antigo` pela mesma regra
    da ingestão, aplicada ao `recebido_em` gravado. Nada é apagado.

    Roda uma vez por banco (chave em `manutencao`); com dois workers, o
    INSERT OR IGNORE decide quem faz.
    """
    cur = con.execute(
        "INSERT OR IGNORE INTO manutencao (chave, ultima_execucao) VALUES (?, ?)",
        ("reclassifica_antigo_1", relogio().isoformat()),
    )
    if cur.rowcount == 0:
        con.rollback()
        return 0
    ids = []
    for pid, texto, recebido_em in con.execute(
        "SELECT id, texto_bruto, recebido_em FROM pix WHERE status IN ('ok', 'sem_valor')"
    ):
        _, quando = ler_valor(texto or "")
        if e_reenvio_antigo(quando, datetime.fromisoformat(recebido_em)):
            ids.append(pid)
    con.executemany("UPDATE pix SET status = 'antigo' WHERE id = ?", [(i,) for i in ids])
    con.commit()
    log.info("reenvios antigos reclassificados: %s linha(s) %s", len(ids), ids[:50])
    return len(ids)


def reclassificar_saidas_suspeitas(con):
    """Uma vez só: tira de `suspeito` as transferências enviadas (`Valor Enviado`).

    Antes de e_saida_nubank existir na triagem, toda transferência enviada pelo
    titular caía em `suspeito` porque também traz o cartão `R$ ... DD MMM às HH:MM`.
    Aqui ela vira `ignorado` e o texto é trocado por TEXTO_NAO_GUARDADO, sem
    alterar `id` nem `dedup_hash` (evitando duplicata se a ponte reenviar).

    Roda uma vez por banco (chave em `manutencao`); com dois workers, o
    INSERT OR IGNORE decide quem faz.
    """
    cur = con.execute(
        "INSERT OR IGNORE INTO manutencao (chave, ultima_execucao) VALUES (?, ?)",
        ("reclassifica_saidas_1", relogio().isoformat()),
    )
    if cur.rowcount == 0:
        con.rollback()
        return 0
    ids = []
    for pid, texto in con.execute(
        "SELECT id, texto_bruto FROM pix WHERE status = 'suspeito'"
    ):
        if e_saida_nubank(texto or ""):
            ids.append(pid)
    con.executemany(
        "UPDATE pix SET status = 'ignorado', texto_bruto = ? WHERE id = ?",
        [(TEXTO_NAO_GUARDADO, i) for i in ids],
    )
    con.commit()
    log.info("saídas em suspeito reclassificadas para ignorado: %s linha(s) %s",
             len(ids), ids[:50])
    return len(ids)


def reprocessar_suspeitos(con=None, desde_ciclo=None, aplicar=True):
    """Reprocessa linhas `suspeito` no próprio registro, sem nunca duplicar.

    Pode ser chamada em modo simulação (`aplicar=False`) ou aplicação
    (`aplicar=True`), opcionalmente limitada a partir de um ciclo (`AAAA-MM-DD`).
    Útil após ajustes de parser/triagem para atualizar registros já salvos no
    SQLite sem criar linhas novas nem disparar duplicatas.
    """
    fechar = con is None
    if con is None:
        con = sqlite3.connect(DB_PATH, timeout=10)
    try:
        sql = """SELECT id, origem, texto_bruto, recebido_em, dedup_hash, id_externo
                 FROM pix WHERE status = 'suspeito'"""
        params = []
        if desde_ciclo:
            sql += " AND recebido_em >= ?"
            params.append(inicio_ciclo(desde_ciclo).isoformat())
        sql += " ORDER BY id"

        resumo = {
            "analisados": 0,
            "para_ignorado": [],
            "para_ok": [],
            "para_sem_valor": [],
            "para_antigo": [],
            "mantidos": [],
            "pulados_duplicado": [],
            "aplicado": bool(aplicar),
        }

        for pid, origem, texto, recebido_em, _, id_ext in con.execute(sql, params).fetchall():
            resumo["analisados"] += 1
            origem_efetiva = origem or ORIGEM_ANTIGA
            bruto = texto or ""
            centavos, pagador, novo_status, quando = parse(bruto)

            if novo_status == "suspeito":
                resumo["mantidos"].append(pid)
                continue

            if novo_status == "ignorado":
                resumo["para_ignorado"].append(pid)
                if aplicar:
                    con.execute(
                        "UPDATE pix SET status = 'ignorado', texto_bruto = ? WHERE id = ?",
                        (TEXTO_NAO_GUARDADO, pid),
                    )
                continue

            momento = datetime.fromisoformat(recebido_em)
            status_final = (
                "antigo" if e_reenvio_antigo(quando, momento) else novo_status
            )

            # Evita promover um suspeito legado se o mesmo Pix já existe como
            # outra linha no banco (por exemplo, reenviado manualmente depois).
            novo_hash_legado = None
            if novo_status == "ok":
                novo_hash_legado = hash_dedup_legado(
                    origem_efetiva, bruto, "ok", centavos, pagador, quando, momento
                )
                if id_ext is None:
                    ja = con.execute(
                        "SELECT id FROM pix WHERE dedup_hash = ? AND id <> ?",
                        (novo_hash_legado, pid),
                    ).fetchone()
                    if ja is not None:
                        resumo["pulados_duplicado"].append(pid)
                        continue

            chave_resumo = f"para_{status_final}"
            resumo[chave_resumo].append(pid)
            if aplicar:
                con.execute(
                    """UPDATE pix
                       SET valor_centavos = ?, pagador = ?, status = ?
                       WHERE id = ?""",
                    (centavos, pagador, status_final, pid),
                )
                if id_ext is None and novo_hash_legado:
                    try:
                        con.execute(
                            "UPDATE pix SET dedup_hash = ? WHERE id = ?",
                            (novo_hash_legado, pid),
                        )
                    except sqlite3.IntegrityError:
                        pass

        if aplicar:
            con.commit()
        return resumo
    finally:
        if fechar:
            con.close()


# --------------------------------------------------------------------------
# Ciclo da loja e retenção
#
# O DIA DA LOJA NÃO É O DIA DO CALENDÁRIO. Ele vai das HORA_LIMPEZA (02:00) até
# 01:59 do dia seguinte, no horário de São Paulo: 01:30 de terça ainda é o
# expediente de segunda. Tudo que fala em "dia" — painel, /brutos, API dos
# agentes, retenção — usa ciclo_atual / inicio_ciclo / fim_ciclo, e nada mais.
#
# ATÉ A VERSÃO brand-refresh-1, às 2h a tabela `pix` era APAGADA inteira. Agora
# às 2h nada some do banco: o painel comum filtra pelo ciclo, então a lista
# zera sozinha na virada, e o dia anterior continua no /brutos (só o dono) e na
# API dos agentes. O que roda às 2h é só a RETENÇÃO: apaga o que passou de
# RETENCAO_DIAS ciclos (padrão 90; 0 = nunca), e o `ignorado` — que nem texto
# tem — de RETENCAO_IGNORADO_DIAS (padrão 7; 0 = nunca).
#
# O `heartbeat` nunca entra na retenção: é status da ponte, não dado de cliente.
#
# São dois workers do gunicorn, logo esta rotina nasce duas vezes. Quem apaga é
# decidido por um UPDATE condicional: o primeiro processo a marcar o ciclo leva,
# o segundo enxerga rowcount 0 e não faz nada. A chave continua `limpeza_pix`
# pra um deploy não achar que o ciclo de hoje ainda não rodou.
# --------------------------------------------------------------------------

def _como_data(dia) -> date:
    return dia if isinstance(dia, date) else date.fromisoformat(dia)


def ciclo_atual(momento=None) -> str:
    """Dia do ciclo vigente, como 'AAAA-MM-DD'.

    Antes da hora de corte ainda se está no expediente do dia anterior: 01:00 de
    terça pertence ao ciclo de segunda. É isso também que impede a retenção de
    rodar duas vezes na mesma madrugada.
    """
    momento = momento or relogio()
    momento = momento.astimezone(TZ)
    ref = momento if momento.hour >= HORA_LIMPEZA else momento - timedelta(days=1)
    return ref.date().isoformat()


def inicio_ciclo(dia) -> datetime:
    """Primeiro instante do ciclo `dia` (inclusive): dia às 02:00, São Paulo."""
    d = _como_data(dia)
    return datetime(d.year, d.month, d.day, HORA_LIMPEZA, tzinfo=TZ)


def fim_ciclo(dia) -> datetime:
    """Fim do ciclo `dia`, EXCLUSIVO: o dia seguinte às 02:00.

    Exclusivo de propósito, e não "01:59:59": `recebido_em` tem microssegundo,
    e um Pix às 01:59:59.5 cairia no vão entre um ciclo e o outro. Use sempre
    `recebido_em >= inicio AND recebido_em < fim`.

    Sobre comparar como TEXTO: `recebido_em` é gravado em isoformat com o mesmo
    fuso fixo (-03:00), e o limite sai sem microssegundo ("...T02:00:00-03:00").
    Na posição em que um tem ".123" e o outro "-03", o '.' vem depois do '-' na
    tabela ASCII — então um instante com microssegundo ordena depois do limite
    redondo, que é o certo. Os testes cobrem os dois formatos.
    """
    return inicio_ciclo(_como_data(dia) + timedelta(days=1))


def ciclo_de(recebido_em: str) -> str:
    """A qual ciclo pertence um `recebido_em` gravado."""
    return ciclo_atual(datetime.fromisoformat(recebido_em))


def ciclo_fechado(dia) -> bool:
    return _como_data(dia) < _como_data(ciclo_atual())


def limpar_historico():
    """Retenção do ciclo corrente, se ainda não rodou. NÃO apaga o dia.

    Devolve False quando outro worker (ou uma rodada anterior) já cuidou do
    ciclo; True quando esta chamada foi a que rodou — tendo apagado algo ou não.
    """
    ciclo = ciclo_atual()
    dias = retencao_dias()
    dias_ign = retencao_ignorado_dias()
    con = sqlite3.connect(DB_PATH, timeout=10)
    try:
        con.execute("PRAGMA busy_timeout=10000")
        cur = con.execute(
            """UPDATE manutencao SET ultima_execucao = ?
               WHERE chave = 'limpeza_pix' AND ultima_execucao < ?""",
            (ciclo, ciclo),
        )
        if cur.rowcount == 0:
            con.rollback()
            return False

        apagados = apagados_ign = 0
        corte = corte_ign = None
        # Conta pelo CICLO, não por 24h corridas: com 90, fica o ciclo atual e
        # os 90 anteriores inteiros, e o 91º anterior sai de uma vez às 2h.
        if dias > 0:
            corte = (_como_data(ciclo) - timedelta(days=dias)).isoformat()
            apagados = con.execute(
                "DELETE FROM pix WHERE recebido_em < ?",
                (inicio_ciclo(corte).isoformat(),),
            ).rowcount
        if dias_ign > 0:
            corte_ign = (_como_data(ciclo) - timedelta(days=dias_ign)).isoformat()
            apagados_ign = con.execute(
                "DELETE FROM pix WHERE status = 'ignorado' AND recebido_em < ?",
                (inicio_ciclo(corte_ign).isoformat(),),
            ).rowcount
        con.commit()

        if apagados or apagados_ign:
            # VACUUM devolve as páginas liberadas ao sistema: sem ele os
            # registros apagados continuariam legíveis dentro do arquivo .db.
            con.isolation_level = None
            con.execute("VACUUM")

        log.info(
            "retenção do ciclo %s: %s registros apagados (ciclos antes de %s), "
            "%s ignorados apagados (antes de %s)",
            ciclo, apagados, corte or "nenhum — guardar para sempre",
            apagados_ign, corte_ign or "nenhum — guardar para sempre",
        )
        return True
    finally:
        con.close()


def _loop_limpeza():
    # Na subida, cobre o ciclo perdido caso o container estivesse fora do ar às
    # 2h — sem isso a retenção daquele dia seria pulada em silêncio.
    while True:
        try:
            limpar_historico()
        except Exception:
            log.exception("falha na retenção automática")

        momento = relogio()
        alvo = momento.replace(hour=HORA_LIMPEZA, minute=0, second=0, microsecond=0)
        if alvo <= momento:
            alvo += timedelta(days=1)
        time.sleep(max(60, (alvo - momento).total_seconds()))


LIXO_NOME = re.compile(r"^(o\s+valor|valor|pix|voc[eê]|sua|seu)\b", re.I)


def para_centavos(t: str) -> int:
    """Aceita '90', '90,5', '90,50', '1.250', '1.250,50'."""
    t = t.strip().rstrip(".")
    if "," in t:
        inteiro, dec = t.rsplit(",", 1)
        return int(inteiro.replace(".", "") or 0) * 100 + int(dec.ljust(2, "0")[:2])
    return int(t.replace(".", "")) * 100


def limpar_nome(n: str):
    n = " ".join(n.split()).strip(" -–—:.,*_")
    n = re.sub(r"^[\d.\-]+\s*", "", n)          # remove CPF mascarado colado
    if len(n) < 3 or LIXO_NOME.match(n):
        return None
    return n[:60]


# --------------------------------------------------------------------------
# Parser — e-mail do Nubank, "Você recebeu uma transferência via Pix".
#
# LISTA BRANCA: só vira dinheiro o texto que casar com os DOIS marcadores do
# comprovante. Qualquer outra coisa é guardada em /brutos e nunca conta como
# recebimento — e isso importa mais aqui do que importava no PicPay, porque
# metade deste e-mail é propaganda: o bloco "Com o Nubank, você tem mais
# praticidade na hora de fazer um Pix" cita Pix cinco vezes e nenhuma delas é
# dinheiro entrando.
#
# ATENÇÃO — este e-mail é text/html PURO, sem parte text/plain. O texto que
# chega aqui é o HTML já achatado pela ponte, e por isso a quebra de linha não
# é confiável: depende de como cada <br> e </p> foram traduzidos. Todos os
# regex atravessam quebra de linha de propósito.
#
# O Nubank manda DUAS variantes do mesmo aviso — as duas apareceram no mesmo
# dia, e a segunda passou despercebida porque o texto muda:
#
#   Variante "Pix"                        Variante "transferência"
#   ------------------------------        ------------------------------
#   Pix recebido com sucesso.             O valor recebido já está
#   Olá, <SEU NOME>.                      disponível na sua conta.
#   Você recebeu um Pix de <NOME>         Olá, <SEU NOME>.
#   e o valor já está disponível          Você recebeu uma transferência
#   na sua conta do Nubank.               de <NOME> e o valor já tá na
#   Valor Recebido:                       sua conta do Nubank.
#   R$ 0,02                               Valor recebido:
#   05 AGO às 18:51                       R$ 0,17
#                                         05 AGO às 19:28
#
# Muda a abertura ("um Pix" / "uma transferência"), muda o título e muda até a
# caixa alta do rótulo do valor. O que NÃO muda: o nome terminado por "e o
# valor", o rótulo "valor recebido" antes do R$, e o horário logo depois. Os
# regex se apoiam só nessas três âncoras.
#
# NÃO EXISTE identificador da transação em nenhuma das variantes — nem UUID, nem
# número de comprovante, nada. Foi procurado no fonte cru inteiro. É por isso
# que a dedup depende de valor + nome + horário; veja o comentário em
# ingest_pix.
# --------------------------------------------------------------------------

# A abertura das duas variantes, num lugar só: é a âncora de todos os regex
# abaixo, e cada cópia solta dela seria um jeito de esquecer uma variante.
_RECEBEU = r"voc[eê]\s+recebeu\s+(?:um\s+pix|uma\s+transfer[eê]ncia)\s+de"

NUBANK_ABERTURA = re.compile(_RECEBEU, re.I)
NUBANK_ROTULO_VALOR = re.compile(r"valor\s+recebido", re.I)

NUBANK_NOME_RES = [
    # O nome vem no meio da frase, terminado por " e o valor". Non-greedy pra
    # parar no PRIMEIRO "e o valor" e não engolir a frase inteira.
    re.compile(_RECEBEU + r"\s+(?P<nome>.{3,60}?)\s+e\s+o\s+valor\b", re.I | re.S),
    # Reserva, caso o Nubank passe a quebrar linha depois do nome. Sem isso,
    # uma mudança de layout derrubaria o nome em silêncio.
    re.compile(
        _RECEBEU + r"\s*:?\s*(?P<nome>.{3,60}?)\s*(?=$|valor\s+recebido)",
        re.I | re.M,
    ),
]

# Ruído de FORMATAÇÃO entre o rótulo e a cifra. Custou os Pix do dia 31/08.
#
# O rótulo virou "<strong>Valor recebido:</strong><br>R$ 157,99" no template
# `emails-brand-refresh-2026`, e o Gmail achata negrito como *texto* no corpo
# em texto puro que a ponte manda. O asterisco caiu bem no meio de
# `recebido\s*:?\s*R\$`, o valor parou de ser lido, e quatro comprovantes
# viraram "Valor não lido" no painel.
#
# A classe abaixo NÃO CONTÉM LETRA NEM DÍGITO, e isso é o ponto: ela pula
# decoração ("*", "_", ":", travessão, bullet, invisível, quebra de linha) e
# trava na primeira palavra de verdade. Um "Valor recebido: tarifa de R$ 5,00"
# não passa — que é o motivo de este parser nunca ter caído no primeiro "R$"
# solto do texto.
_RUIDO_FORMATO = r"[\s:*_.\-–—|•\u00a0\u200b\u200c\u2060]"

# O carimbo de hora que o PRÓPRIO e-mail declara ("05 AGO às 18:51"). É a chave
# que faz a dedup sobreviver a reenvio (veja ingest_pix), e sai do MESMO match
# do valor: separado, um dia o Nubank quebraria só um dos dois e o painel
# mostraria valor certo com horário de outro e-mail.
_CARIMBO = r"\d{1,2}\s+\w{3,}\s+[àa]s\s+\d{1,2}:\d{2}"

# Caminho principal: ancorado no rótulo, que é o que garante que este R$ é o do
# comprovante e não o de uma promoção. O carimbo é opcional aqui — se o Nubank
# tirar a hora, perde-se a dedup forte, não o dinheiro.
NUBANK_VALOR_RE = re.compile(
    r"valor\s+recebido\b" + _RUIDO_FORMATO + r"{0,40}"
    r"R\$\s*(?P<valor>\d[\d.]*(?:,\d{1,2})?)"
    r"(?:\s*(?P<quando>" + _CARIMBO + r"))?",
    re.I,
)

# A assinatura do cartão de valor: a cifra COLADA no carimbo de hora
# ("R$ 176,00  06 AGO às 11:38"). Vale mais que qualquer outro sinal porque não
# depende de UMA PALAVRA SEQUER da redação — se o Nubank reescrever o e-mail
# inteiro e só mantiver o cartãozinho, este ainda acha o valor.
#
# Serve a dois donos: é o fallback do parser (só o que vier DEPOIS do rótulo,
# veja ler_valor) e é um dos SINAIS_COMPROVANTE da triagem lá embaixo.
NUBANK_CARTAO_VALOR = re.compile(
    r"R\$\s*(?P<valor>\d[\d.]*(?:,\d{1,2})?)\s*(?P<quando>" + _CARIMBO + r")",
    re.I,
)


def ler_valor(bruto: str):
    """Devolve (centavos, quando) do comprovante, ou (None, None).

    Duas camadas, e a ordem importa: primeiro o rótulo, que é específico;
    o cartão só entra quando o rótulo falha, e mesmo assim SÓ A PARTIR do
    rótulo. Buscar o cartão no texto inteiro deixaria um R$ de rodapé ou de
    propaganda virar dinheiro — é justamente o que este parser nunca fez.
    """
    m = NUBANK_VALOR_RE.search(bruto)
    if not m:
        rotulo = NUBANK_ROTULO_VALOR.search(bruto)
        if rotulo:
            m = NUBANK_CARTAO_VALOR.search(bruto, rotulo.end())
    if not m:
        return None, None
    quando = m.group("quando")
    return para_centavos(m.group("valor")), " ".join(quando.split()) if quando else None


# --------------------------------------------------------------------------
# E-mail velho reenviado — o "bug da manhã"
#
# O Gmail agrupa os comprovantes do Nubank numa CONVERSA só (mesmo remetente,
# mesmo assunto). A ponte busca conversa sem etiqueta, e o primeiro Pix do dia
# que cai numa conversa de ontem tira ela da etiqueta: a ponte reenvia a
# conversa INTEIRA, os comprovantes de ontem junto. Até a versão
# brand-refresh-1 o banco era apagado às 2h, a dedup não lembrava de nada, e
# toda manhã os Pix de ontem voltavam pro painel com o horário da chegada —
# vários "09:21" seguidos, somando no total do dia.
#
# A dedup sozinha não basta: ela falha se a linha original não existe mais
# (retenção, banco restaurado) ou se a chave mudou (regex do nome mexido entre
# versões). Por isso a regra abaixo, que olha a data que o PRÓPRIO e-mail
# declara: comprovante de um dia da loja anterior ao atual, chegando com mais
# de TOLERANCIA_ATRASO_MIN de atraso, não é Pix novo. Vira `antigo`: fica
# gravado (história e dedup), mas fora do painel, dos totais e da API.
#
# A tolerância existe pro Pix das 01:58 que chega às 02:03: ele é do ciclo de
# ontem, mas é dinheiro que ninguém conferiu ainda, e tem que aparecer.
# --------------------------------------------------------------------------

TOLERANCIA_ATRASO_MIN = 60

_MESES = {
    "jan": 1, "fev": 2, "feb": 2, "mar": 3, "abr": 4, "apr": 4, "mai": 5,
    "may": 5, "jun": 6, "jul": 7, "ago": 8, "aug": 8, "set": 9, "sep": 9,
    "out": 10, "oct": 10, "nov": 11, "dez": 12, "dec": 12,
}
_CARIMBO_PARTES = re.compile(
    r"(?P<dia>\d{1,2})\s+(?P<mes>\w{3,})\s+[àa]s\s+(?P<h>\d{1,2}):(?P<m>\d{2})", re.I
)


def data_do_email(quando, referencia: datetime):
    """"05 AGO às 18:51" -> datetime em São Paulo, ou None se não der pra ler.

    O e-mail não traz o ano: vale o da `referencia` (o instante da chegada), e
    se isso cair mais de um dia no futuro, é do ano anterior (Pix de 31/12
    reenviado em janeiro).
    """
    if not quando:
        return None
    m = _CARIMBO_PARTES.search(quando)
    if not m:
        return None
    mes = _MESES.get(m.group("mes")[:3].lower())
    if not mes:
        return None
    ref = referencia.astimezone(TZ)
    try:
        dt = datetime(ref.year, mes, int(m.group("dia")),
                      int(m.group("h")), int(m.group("m")), tzinfo=TZ)
        if dt > ref + timedelta(days=1):
            dt = dt.replace(year=ref.year - 1)
    except ValueError:
        return None
    return dt


def e_reenvio_antigo(quando, chegada: datetime) -> bool:
    """True quando o comprovante é de um dia da loja que já passou."""
    dt = data_do_email(quando, chegada)
    if dt is None:
        return False
    return (ciclo_atual(dt) < ciclo_atual(chegada)
            and chegada - dt > timedelta(minutes=TOLERANCIA_ATRASO_MIN))


def e_nubank(bruto: str) -> bool:
    """Só é comprovante se os DOIS marcadores existirem — o promocional do
    próprio Nubank fala em Pix e transferência o tempo todo, e não pode virar
    dinheiro."""
    return bool(NUBANK_ABERTURA.search(bruto) and NUBANK_ROTULO_VALOR.search(bruto))


# --------------------------------------------------------------------------
# Triagem do que NÃO passou na lista branca
#
# A ponte não filtra mais por assunto. Um Pix de R$ 176 sumiu porque o Nubank
# mandou a variante "transferência" com um assunto que não continha "Você
# recebeu", e o filtro do Gmail engoliu o e-mail antes de qualquer código
# olhar pra ele: sem etiqueta, sem /brutos, sem log. Agora TUDO que vem do
# domínio do Nubank chega aqui — e a newsletter do banco vem junto.
#
# Se todo esse ruído caísse na mesma fila, `caixa-revisar` deixaria de
# significar "o parser quebrou, vai lá consertar" e viraria uma segunda caixa
# de entrada. No dia em que um comprovante de verdade caísse lá, ele sumiria
# no meio da propaganda — o mesmo problema de antes, num lugar novo.
#
# Por isso o que não é comprovante vira dois status:
#
#   suspeito  -> cheira a comprovante. É o sinal de que o Nubank mexeu na
#                redação. Vai pra `caixa-revisar` e você olha.
#   ignorado  -> comunicação comum do banco. Vai pra `caixa-ruido` e ninguém
#                olha.
#
# ISSO É TRIAGEM, NÃO PORTEIRO. Errar aqui não perde e-mail: os dois status
# viram linha no /brutos, os dois ganham etiqueta no Gmail, e remover a
# etiqueta devolve o e-mail pra fila na rodada seguinte. A garantia é "nada
# desaparece"; acertar a gaveta é só conforto.
# --------------------------------------------------------------------------

# Comprovante de transferência ENVIADA pelo titular (saída de dinheiro).
# O e-mail de saída do Nubank também traz o cartão `R$ XX,XX / DD MMM às HH:MM`
# (`NUBANK_CARTAO_VALOR`), o que fazia a triagem classificá-lo como `suspeito`
# e gerar falsos positivos no /brutos, na etiqueta caixa-revisar e na API dos
# agentes. Exige DOIS marcadores de saída + AUSÊNCIA dos marcadores de
# recebimento pra nunca engolir um Pix recebido.
NUBANK_SAIDA_ABERTURA = re.compile(
    r"(?:transfer[eê]ncia\s+realizada\b"
    r"|(?:sua|a)\s+transfer[eê]ncia\s+para\b"
    r"|o\s+valor\s+j[aá]\s+foi\s+enviado\b"
    r"|pix\s+(?:enviado|realizado)\b"
    r"|voc[eê]\s+(?:enviou|fez)\s+(?:um\s+pix|uma\s+transfer[eê]ncia)\b)",
    re.I,
)
NUBANK_ROTULO_ENVIADO = re.compile(r"valor\s+enviado\b", re.I)


def e_saida_nubank(bruto: str) -> bool:
    """True quando o e-mail é claramente comprovante de saída (transferência
    enviada pelo próprio titular), e NÃO tem sinal de recebimento."""
    if NUBANK_ABERTURA.search(bruto) or NUBANK_ROTULO_VALOR.search(bruto):
        return False
    return bool(NUBANK_SAIDA_ABERTURA.search(bruto) and NUBANK_ROTULO_ENVIADO.search(bruto))


# NUBANK_CARTAO_VALOR está definido lá em cima, junto do parser: desde que ele
# virou também o fallback de leitura do valor, uma segunda cópia aqui seria um
# jeito de consertar um e esquecer o outro.

# Um sinal já basta pra mandar pra revisão. O limite é frouxo de propósito: os
# três são específicos o bastante pra propaganda não acertar nenhum por acaso,
# e o custo de um falso positivo é um e-mail a mais numa fila que você já olha.
# Comprovante de saída (`e_saida_nubank`) sai antes como `ignorado`.
SINAIS_COMPROVANTE = (NUBANK_ABERTURA, NUBANK_ROTULO_VALOR, NUBANK_CARTAO_VALOR)


def triagem(bruto: str) -> str:
    if e_saida_nubank(bruto):
        return "ignorado"
    return "suspeito" if any(s.search(bruto) for s in SINAIS_COMPROVANTE) else "ignorado"


# O que entra como `ignorado` é gravado SEM O TEXTO.
#
# A rede larga trouxe a correspondência inteira do banco pra dentro do
# servidor: fatura, limite, extrato, proposta de empréstimo. Nada disso tem a
# ver com Pix recebido, e o funcionário não tem por que esbarrar nisso — o
# /brutos tem link no rodapé do painel, e senha errada um dia é senha vazada
# outro dia. Texto que não é guardado não vaza.
#
# O que se perde: se um comprovante for classificado como ruído (formato
# reescrito por inteiro, sem acertar nenhum dos três sinais), o texto dele não
# estará no /brutos. Ele continua inteiro no Gmail, sob `label:caixa-ruido`, e
# remover a etiqueta o devolve pra fila — que é o caminho de recuperação de
# verdade. O /brutos sempre foi conveniência pra calibrar regex, nunca o lugar
# onde o e-mail se salva.
TEXTO_NAO_GUARDADO = "(comunicação comum do Nubank — texto não guardado)"


def parse(bruto: str):
    """Retorna (centavos, pagador, status, quando).

    `quando` é o horário que o e-mail declara, em texto cru ("05 AGO às
    18:51"), não convertido: ele só serve de chave de dedup, e converter só
    criaria um jeito novo de falhar.
    """
    if not e_nubank(bruto):
        return None, None, triagem(bruto), None

    centavos, quando = ler_valor(bruto)
    if centavos is None:
        # Continua sem fallback pro primeiro "R$" solto do texto, de propósito:
        # ele pode ser tarifa ou promoção. Vira sem_valor, cai no /brutos com o
        # texto inteiro e o regex se ajusta com o caso real na mão.
        return None, None, "sem_valor", quando

    nome = None
    for regex in NUBANK_NOME_RES:
        m = regex.search(bruto)
        if m:
            nome = limpar_nome(m.group("nome"))
            if nome:
                break

    return centavos, nome, "ok", quando


# --------------------------------------------------------------------------
# n8n — empurra assim que grava, sem bloquear a resposta pro coletor
# --------------------------------------------------------------------------

def avisar_n8n(payload: dict):
    if not N8N_WEBHOOK:
        return

    def _envia():
        try:
            requests.post(N8N_WEBHOOK, json=payload, timeout=8)
        except requests.RequestException as e:
            log.warning("n8n nao respondeu: %s", e)

    threading.Thread(target=_envia, daemon=True).start()


# --------------------------------------------------------------------------
# Ingestão
# --------------------------------------------------------------------------

def origem_do_token():
    """Qual loja está mandando isto — ou None se o token não bate com nenhuma.

    Autenticar e identificar a origem são a MESMA operação aqui, de propósito.
    Ver o comentário em ORIGENS: origem que vem do token não tem como ser
    declarada errada, e ponte mal configurada leva 401 em vez de lançar Pix na
    loja errada.
    """
    enviado = request.headers.get("X-Ingest-Token", "")
    if not enviado:
        # O Traefik do EasyPanel remove o X-Ingest-Token em requisições
        # externas; o Authorization: Bearer passa.
        auth = request.headers.get("Authorization", "")
        enviado = auth[7:] if auth.lower().startswith("bearer ") else auth

    for codigo, cfg in ORIGENS.items():
        # `if not cfg["token"]` antes da comparação, e não depois: origem sem
        # token configurado tem o campo vazio, e sem esta guarda uma requisição
        # sem Authorization nenhum casaria com ela.
        if not cfg["token"]:
            continue
        if hmac.compare_digest(enviado, cfg["token"]):
            return codigo
    return None


def extrair_texto() -> str:
    """Aceita text/plain, form-urlencoded ou JSON.

    O n8n manda text/plain: o corpo do e-mail vem com acento, quebra de linha e
    nome com apóstrofo (`Sant'Anna`), e texto puro não tem escape pra dar errado.
    """
    dados = request.get_json(silent=True)
    if isinstance(dados, dict) and dados.get("texto"):
        return str(dados["texto"])
    if request.form.get("texto"):
        return request.form["texto"]
    return request.get_data(as_text=True) or ""


def registrar_ping(origem):
    # A ponte declara a versão dela na querystring. Fica gravada pra o /saude
    # conseguir responder "o código que está rodando no Google é o mesmo do
    # repositório?" — pergunta que já ficou sem resposta por meses e custou um
    # Pix. Ver VERSAO_PONTE no gmail-apps-script.gs.
    versao = (request.args.get("ponte") or "")[:40] or None
    db = get_db()
    db.execute(
        """INSERT INTO heartbeat (origem, ultimo_ping, versao) VALUES (?, ?, ?)
           ON CONFLICT(origem) DO UPDATE SET
               ultimo_ping = excluded.ultimo_ping,
               -- COALESCE pra uma ponte antiga, que não manda versão nenhuma,
               -- não apagar o que a nova já tinha declarado.
               versao = COALESCE(excluded.versao, heartbeat.versao)""",
        (origem, relogio().isoformat(), versao),
    )
    db.commit()


# --------------------------------------------------------------------------
# Identificadores únicos para deduplicação (E2E/ID do Pix e ID do e-mail)
# --------------------------------------------------------------------------

_URL_RE = re.compile(r"https?://\S+", re.I)

# E2EID padrão BACEN do Pix: 'E' + 8 dígitos ISPB + 12 dígitos AAAAMMDDHHMM +
# 11 alfanuméricos = 32 caracteres.
NUBANK_E2E_RE = re.compile(r"\b(E\d{20}[A-Za-z0-9]{11})\b")

# ID explícito de transação/E2E caso o banco passe a incluir no corpo.
# Exige pelo menos 1 dígito no valor pra não casar palavras comuns.
NUBANK_TX_ID_RE = re.compile(
    r"(?:id\s+da\s+transa[cç][aã]o|id\s+do\s+pix|c[oó]digo\s+e2e|end[\s-]*to[\s-]*end(?:\s*id)?|e2eid)\b"
    + _RUIDO_FORMATO + r"{0,40}"
    r"(?P<id>(?:E\d{20}[A-Za-z0-9]{11}"
    r"|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|(?=[A-Za-z0-9\-]*\d)[A-Za-z0-9][A-Za-z0-9\-]{7,63}))\b",
    re.I,
)


def extrair_id_transacao(bruto: str):
    """Extrai E2EID do Pix ou ID da transação do corpo, se existir.

    Remove URLs antes de buscar pra nunca confundir tokens de tracking
    (SendGrid) com identificador da transação.
    """
    sem_urls = _URL_RE.sub(" ", bruto)
    m = NUBANK_E2E_RE.search(sem_urls)
    if m:
        return m.group(1)
    m = NUBANK_TX_ID_RE.search(sem_urls)
    if m:
        return m.group("id")
    return None


def _limpar_id_externo(valor):
    if valor is None:
        return None
    v = re.sub(r"[\r\n\t\x00]+", "", str(valor)).strip().strip("<>").strip()
    if not v or any(c.isspace() for c in v):
        return None
    return v[:200]


def extrair_id_email():
    """Identificador único do e-mail enviado pela ponte: (tipo, valor) ou (None, None).

    Aceita querystring (padrão da ponte, já que o Traefik do EasyPanel remove
    headers X-*), JSON ou form. Prefere o Message-ID RFC quando presente e usa
    o UID do Gmail (`msg.getId()`) como alternativa garantida.
    """
    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        dados = {}

    for fonte in (request.args, dados, request.form):
        mid = _limpar_id_externo(fonte.get("message_id"))
        if mid:
            return "msgid", mid

    for fonte in (request.args, dados, request.form):
        for chave in ("msg", "msg_id", "gmail_id", "uid"):
            gid = _limpar_id_externo(fonte.get(chave))
            if gid:
                return "gmail", gid

    return None, None


def _hash_texto(chave: str) -> str:
    return hashlib.sha256(chave.encode("utf-8")).hexdigest()


def hash_dedup_legado(origem, texto, status, centavos, pagador, quando, agora) -> str:
    """Chave histórica de dedup (`origem|valor|pagador|quando` ou `raw|origem|texto`).

    Usada como fallback quando não há ID único do e-mail nem da transação, e na
    migração para reconhecer registros antigos já gravados sem `id_externo`
    evitando duplicatas.
    """
    if status == "ok":
        referencia = quando or f"{agora:%Y%m%d%H%M}"
        chave = f"{origem}|{centavos}|{(pagador or '').lower()}|{referencia}"
    else:
        chave = f"raw|{origem}|{texto}"
    return _hash_texto(chave)


def montar_id_externo(origem, texto, status_parse, email_tipo, email_id):
    """Chave única externa: E2E/ID da transação > Message-ID > Gmail UID, ou None."""
    if status_parse != "ignorado":
        tx_id = extrair_id_transacao(texto)
        if tx_id:
            return f"tx|{origem}|{tx_id}"
    if email_tipo and email_id:
        return f"{email_tipo}|{origem}|{email_id}"
    return None


def _buscar_existente(db, id_externo, dedup, hash_legado, hash_raw, status_parse, agora):
    """Encontra linha já gravada correspondente a esta entrega, ou None.

    1. Com `id_externo`: busca primeiro pelo próprio `id_externo` / `dedup`.
       Se não achar, procura UMA linha legada (`id_externo IS NULL`) com o
       `hash_legado` (ou `hash_raw` se antes era suspeito/sem_valor/ignorado),
       garantindo que e-mails já processados antes da migração não dupliquem
       quando reenviados pela ponte nova — sem nunca colidir dois Pix novos
       distintos (cada um já nasce com o próprio `id_externo`).
    2. Sem `id_externo` (ponte antiga / fallback): mantém a dedup legada por
       `dedup_hash`, e também localiza `hash_raw` pendente pra atualizar no lugar.
    """
    if id_externo:
        linha = db.execute(
            """SELECT id, status, recebido_em, id_externo FROM pix
               WHERE id_externo = ? OR dedup_hash = ?""",
            (id_externo, dedup),
        ).fetchone()
        if linha is not None:
            return linha

        candidata = db.execute(
            """SELECT id, status, recebido_em, id_externo FROM pix
               WHERE dedup_hash = ? AND id_externo IS NULL""",
            (hash_legado,),
        ).fetchone()
        if candidata is not None:
            if (status_parse != "ok"
                    or abs((agora - datetime.fromisoformat(candidata["recebido_em"])).days) < 180):
                return candidata

        if status_parse in ("ok", "sem_valor"):
            candidata = db.execute(
                """SELECT id, status, recebido_em, id_externo FROM pix
                   WHERE dedup_hash = ? AND id_externo IS NULL
                     AND status IN ('suspeito', 'sem_valor', 'ignorado')""",
                (hash_raw,),
            ).fetchone()
            if candidata is not None:
                return candidata
        return None

    linha = db.execute(
        "SELECT id, status, recebido_em, id_externo FROM pix WHERE dedup_hash = ?",
        (hash_legado,),
    ).fetchone()
    if linha is not None:
        return linha

    if status_parse in ("ok", "sem_valor"):
        return db.execute(
            """SELECT id, status, recebido_em, id_externo FROM pix
               WHERE dedup_hash = ?
                 AND status IN ('suspeito', 'sem_valor', 'ignorado')""",
            (hash_raw,),
        ).fetchone()
    return None


def _resolver_existente(db, linha, origem, texto, status_parse, centavos,
                        pagador, quando, agora, id_externo, hash_legado):
    """Trata entrega que casou com uma linha já gravada no banco.

    Retorna uma resposta Flask `(Response, status_code)`, ou `None` no caso
    raro de outro worker ter reivindicado a linha legada com outro `id_externo`
    entre a busca e a atualização (sinal de que esta entrega é um novo Pix).
    """
    if id_externo and linha["id_externo"] is None:
        try:
            cur = db.execute(
                "UPDATE pix SET id_externo = ? WHERE id = ? AND id_externo IS NULL",
                (id_externo, linha["id"]),
            )
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback()
            outra = db.execute(
                "SELECT id, status, recebido_em, id_externo FROM pix WHERE id_externo = ?",
                (id_externo,),
            ).fetchone()
            if outra is not None:
                linha = outra
        else:
            if cur.rowcount == 0:
                return None

    # Duplicado ou reprocessamento também prova que a ponte está viva.
    registrar_ping(origem)
    anterior = linha["status"]

    # `antigo` responde como Pix já lançado: pra ponte, é caixa-enviado. O
    # status cru mandaria a conversa pra caixa-revisar.
    if anterior == "antigo":
        return jsonify(status="duplicado", antigo=True), 200

    if anterior == "ok":
        log.warning("duplicado descartado | %s | %s | %s | %s",
                    origem, centavos, pagador, quando)
        return jsonify(status="duplicado"), 200

    # Reprocessamento honesto: se o parser agora consegue ler (ou limpar saída)
    # um registro que antes ficou em suspeito / sem_valor / ignorado, atualiza
    # a própria linha no lugar sem duplicar.
    if status_parse == "ok":
        recebido_orig = datetime.fromisoformat(linha["recebido_em"])
        status_final = "antigo" if e_reenvio_antigo(quando, recebido_orig) else "ok"
        db.execute(
            """UPDATE pix
               SET valor_centavos = ?, pagador = ?, status = ?, texto_bruto = ?
               WHERE id = ?""",
            (centavos, pagador, status_final, texto[:4000], linha["id"]),
        )
        if not id_externo:
            try:
                db.execute(
                    "UPDATE pix SET dedup_hash = ? WHERE id = ?",
                    (hash_legado, linha["id"]),
                )
            except sqlite3.IntegrityError:
                pass
        db.commit()
        log.info("pix reclassificado %s -> %s | #%s | %s | %s | %s",
                 anterior, status_final, linha["id"], origem, centavos, pagador)
        if status_final == "antigo":
            return jsonify(status="duplicado", antigo=True), 200
        if ciclo_de(linha["recebido_em"]) == ciclo_atual(agora):
            avisar_n8n({
                "id": linha["id"],
                "valor_centavos": centavos,
                "valor_reais": round(centavos / 100, 2),
                "pagador": pagador,
                "recebido_em": linha["recebido_em"],
                "hora": recebido_orig.strftime("%H:%M"),
                "canal": "nubank",
                "origem": origem,
                "origem_nome": nome_origem(origem),
            })
        return jsonify(status="ok", valor=centavos, pagador=pagador), 200

    if status_parse == "sem_valor" and anterior in ("suspeito", "ignorado"):
        recebido_orig = datetime.fromisoformat(linha["recebido_em"])
        status_final = "antigo" if e_reenvio_antigo(quando, recebido_orig) else "sem_valor"
        db.execute(
            """UPDATE pix
               SET valor_centavos = NULL, pagador = NULL, status = ?, texto_bruto = ?
               WHERE id = ?""",
            (status_final, texto[:4000], linha["id"]),
        )
        db.commit()
        if status_final == "antigo":
            return jsonify(status="duplicado", antigo=True), 200
        return jsonify(status="sem_valor", valor=None, pagador=None), 200

    if anterior == "suspeito" and status_parse == "ignorado":
        db.execute(
            "UPDATE pix SET status = 'ignorado', texto_bruto = ? WHERE id = ?",
            (TEXTO_NAO_GUARDADO, linha["id"]),
        )
        db.commit()
        log.info("[%s] suspeito #%s reclassificado para ignorado no reenvio",
                 origem, linha["id"])
        return jsonify(status="ignorado", duplicado=True), 200

    log.info("[%s] reenvio de e-mail %s — continua fora do painel", origem, anterior)
    return jsonify(status=anterior, duplicado=True), 200


@app.post("/ingest/pix")
def ingest_pix():
    # `origem` sai daqui e atravessa a função inteira. Não existe outro jeito de
    # uma loja ser escolhida: nem querystring, nem corpo, nem header.
    origem = origem_do_token()
    if not origem:
        return jsonify(erro="nao autorizado"), 401

    texto = extrair_texto().strip()
    if not texto:
        return jsonify(erro="texto vazio"), 400

    centavos, pagador, status_parse, quando = parse(texto)
    agora = relogio()
    email_tipo, email_id = extrair_id_email()
    id_externo = montar_id_externo(origem, texto, status_parse, email_tipo, email_id)

    # Comprovante de ontem reenviado (ver e_reenvio_antigo). A chave de dedup
    # continua a de um Pix normal: se a linha original existir, resolve nela
    # como duplicado; se não existir, entra como `antigo` e nunca chega no painel.
    antigo = status_parse in ("ok", "sem_valor") and e_reenvio_antigo(quando, agora)

    # DEDUP — prioridade:
    #   1. E2E/ID da transação no corpo do e-mail (`tx|<origem>|<id>`)
    #   2. Identificador único do e-mail enviado pela ponte: RFC `Message-ID`
    #      (`msgid|<origem>|<id>`) ou UID do Gmail (`gmail|<origem>|<id>`)
    #   3. Fallback legado (`origem|valor|pagador|quando` ou `raw|origem|texto`)
    #      apenas quando nenhum ID único existe.
    #
    # Com (1) ou (2), dois Pix do mesmo pagador, mesmo valor, mesma loja e mesmo
    # minuto entram como duas linhas distintas. Na migração, registros já salvos
    # com `id_externo IS NULL` são reconhecidos pelo `hash_legado` e vinculados
    # ao `id_externo` na primeira entrega da ponte nova, evitando duplicatas.
    hash_legado = hash_dedup_legado(
        origem, texto, status_parse, centavos, pagador, quando, agora
    )
    hash_raw = _hash_texto(f"raw|{origem}|{texto}")
    dedup = _hash_texto(id_externo) if id_externo else hash_legado
    status = "antigo" if antigo else status_parse

    # A chave de dedup acima foi calculada com o texto INTEIRO; o que muda aqui
    # é só o que fica gravado. Guardar menos não faz o mesmo e-mail entrar duas
    # vezes.
    guardado = TEXTO_NAO_GUARDADO if status == "ignorado" else texto[:4000]

    db = get_db()
    existente = _buscar_existente(
        db, id_externo, dedup, hash_legado, hash_raw, status_parse, agora
    )
    if existente is not None:
        resp = _resolver_existente(
            db, existente, origem, texto, status_parse, centavos, pagador,
            quando, agora, id_externo, hash_legado,
        )
        if resp is not None:
            return resp

    try:
        cur = db.execute(
            """INSERT INTO pix (valor_centavos, pagador, texto_bruto, status,
                                dedup_hash, recebido_em, origem, id_externo)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (centavos, pagador, guardado, status, dedup, agora.isoformat(),
             origem, id_externo),
        )
        db.commit()
        novo_id = cur.lastrowid
    except sqlite3.IntegrityError:
        db.rollback()
        linha = db.execute(
            """SELECT id, status, recebido_em, id_externo FROM pix
               WHERE id_externo = ? OR dedup_hash = ?""",
            (id_externo, dedup),
        ).fetchone()
        if linha is not None:
            resp = _resolver_existente(
                db, linha, origem, texto, status_parse, centavos, pagador,
                quando, agora, id_externo, hash_legado,
            )
            if resp is not None:
                return resp
        registrar_ping(origem)
        return jsonify(status="duplicado"), 200

    # O relógio do painel anda a cada e-mail que chega, e só. Não existe ping
    # periódico: sem venda o relógio envelhece e a linha vira âmbar mesmo sem
    # nada quebrado. É o desenho escolhido — LIMITE_HEARTBEAT_MIN é o que separa
    # "hora parada" de "ponte morta", e precisa ser maior que a maior hora morta
    # normal da loja, senão vira alarme falso diário.
    registrar_ping(origem)
    log.info("pix %s | %s | %s | %s", origem, status, centavos, pagador)

    if status == "antigo":
        log.warning("reenvio de comprovante antigo fora do painel | %s | %s | %s | %s",
                    origem, centavos, pagador, quando)
        return jsonify(status="duplicado", antigo=True), 200

    if status == "ok":
        avisar_n8n({
            "id": novo_id,
            "valor_centavos": centavos,
            "valor_reais": round(centavos / 100, 2),
            "pagador": pagador,
            "recebido_em": agora.isoformat(),
            "hora": agora.strftime("%H:%M"),
            "canal": "nubank",
            # Quem consome precisa saber de qual loja é o dinheiro. `canal`
            # continua sendo o BANCO — se um dia entrar um segundo banco, os
            # dois campos passam a variar de forma independente.
            "origem": origem,
            "origem_nome": nome_origem(origem),
        })

    return jsonify(status=status, valor=centavos, pagador=pagador), 200


@app.post("/ingest/ping")
def ingest_ping():
    origem = origem_do_token()
    if not origem:
        return jsonify(erro="nao autorizado"), 401
    registrar_ping(origem)
    return jsonify(status="ok"), 200


# --------------------------------------------------------------------------
# Autenticação do painel
# --------------------------------------------------------------------------

def exige_login(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("ok"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return wrapper


@app.route("/login", methods=["GET", "POST"])
def login():
    erro = None
    if request.method == "POST":
        if PAINEL_SENHA and hmac.compare_digest(request.form.get("senha", ""), PAINEL_SENHA):
            session["ok"] = True
            session.permanent = True
            return redirect(url_for("painel"))
        erro = "Senha incorreta."
    return render_template("login.html", erro=erro)


@app.post("/sair")
def sair():
    session.pop("ok", None)
    return redirect(url_for("login"))


# --------------------------------------------------------------------------
# Painel
# --------------------------------------------------------------------------

@app.get("/")
@exige_login
def painel():
    return render_template("painel.html")


@app.get("/api/pix")
@exige_login
def api_pix():
    # SÓ O CICLO ATUAL, e não "últimas 24 h". É isto que faz a lista zerar às
    # 2h sem apagar nada: o Pix de ontem continua no banco (no /brutos e na API
    # dos agentes), só deixa de ser assunto do balcão.
    limite = inicio_ciclo(ciclo_atual()).isoformat()
    db = get_db()
    # LISTA DE PERMISSÃO, não lista de exclusão — e agora ela é a fronteira que
    # separa o funcionário da correspondência do banco.
    #
    # Só `ok` (Pix lido) e `sem_valor` (comprovante reconhecido cujo valor não
    # foi lido) chegam na tela. `suspeito` e `ignorado` ficam de fora: desde que
    # a ponte parou de filtrar por assunto, é por eles que entra tudo que o
    # Nubank manda e não é Pix recebido.
    #
    # Se um dia isto virar `status <> 'algo'`, fatura e proposta de empréstimo
    # aparecem no balcão. Status novo tem que ser adicionado aqui de propósito,
    # nunca herdar a vaga por descuido.
    linhas = db.execute(
        """SELECT id, valor_centavos, pagador, status, recebido_em, conferido_em,
                  origem
           FROM pix
           WHERE recebido_em >= ? AND status IN ('ok', 'sem_valor')
           ORDER BY recebido_em DESC LIMIT 80""",
        (limite,),
    ).fetchall()
    pings = db.execute("SELECT origem, ultimo_ping FROM heartbeat").fetchall()

    agora = relogio()
    pontes = []
    for p in pings:
        minutos = int((agora - datetime.fromisoformat(p["ultimo_ping"])).total_seconds() / 60)
        pontes.append({
            "origem": p["origem"],
            # O painel precisa NOMEAR a ponte atrasada: com duas lojas,
            # "última atualização há 2 horas" não diz de quem é o problema.
            "nome": nome_origem(p["origem"]),
            "minutos": minutos,
            "online": minutos < LIMITE_HEARTBEAT_MIN,
        })
    # Uma ponte que nunca bateu não tem linha no heartbeat, e ficaria invisível.
    # Aqui ela aparece como offline — que é a verdade: ninguém sabe nada dela.
    conhecidas = {p["origem"] for p in pontes}
    for codigo in ORIGENS:
        if codigo not in conhecidas:
            pontes.append({
                "origem": codigo,
                "nome": nome_origem(codigo),
                "minutos": 999,
                "online": False,
            })

    pix = [{
        "id": l["id"],
        "valor": l["valor_centavos"],
        "pagador": l["pagador"] or "Não identificado",
        "parseado": l["status"] == "ok",
        "hora": datetime.fromisoformat(l["recebido_em"]).strftime("%H:%M"),
        "conferido": bool(l["conferido_em"]),
        "origem": l["origem"] or ORIGEM_ANTIGA,
        "origem_nome": nome_origem(l["origem"] or ORIGEM_ANTIGA),
    } for l in linhas]

    # Contagem GLOBAL, das duas lojas somadas: é ela que decide se o alerta
    # toca, e a decisão de operação é que todo tablet apita por qualquer Pix.
    pendentes = sum(1 for p in pix if not p["conferido"])

    return jsonify(pontes=pontes, pix=pix, pendentes=pendentes)


@app.post("/api/conferir/<int:pix_id>")
@exige_login
def conferir(pix_id):
    db = get_db()
    # Só confere o que o painel MOSTRA: Pix do ciclo atual, com status da
    # lista de permissão. Pix de ontem, suspeito ou id inventado → 404. Desde
    # que o banco guarda meses, sem esta guarda qualquer sessão do tablet
    # poderia marcar como conferido um Pix antigo só chutando o número.
    existe = db.execute(
        """SELECT 1 FROM pix
           WHERE id = ? AND recebido_em >= ? AND status IN ('ok', 'sem_valor')""",
        (pix_id, inicio_ciclo(ciclo_atual()).isoformat()),
    ).fetchone()
    if not existe:
        return jsonify(erro="nao encontrado"), 404
    db.execute(
        "UPDATE pix SET conferido_em = ? WHERE id = ? AND conferido_em IS NULL",
        (relogio().isoformat(), pix_id),
    )
    db.commit()
    return jsonify(status="ok")


def brutos_liberado() -> bool:
    """O desbloqueio do /brutos expira sozinho.

    A sessão do painel dura 30 dias; se a segunda senha durasse o mesmo, digitar
    ela uma vez em agosto deixaria a aba aberta até setembro — camada extra
    nenhuma. Por isso vale por minutos, não pela sessão.
    """
    marca = session.get("brutos_em")
    if not marca:
        return False
    try:
        quando = datetime.fromisoformat(marca)
    except ValueError:
        return False
    return relogio() - quando < timedelta(minutes=VALIDADE_BRUTOS_MIN)


def _formata_valor(centavos):
    """125,00 / 1.250,00 — o texto que o brasileiro lê. None se não há valor."""
    if centavos is None:
        return None
    reais, cent = divmod(int(centavos), 100)
    return f"{reais:,}".replace(",", ".") + f",{cent:02d}"


def _pix_do_ciclo(db, de, ate, status=("ok", "sem_valor")):
    """Linhas de um ou mais ciclos, por ordem de chegada. NUNCA lê texto_bruto
    nem dedup_hash: o que não sai do banco não vaza por engano numa rota nova."""
    marcas = ",".join("?" for _ in status)
    return db.execute(
        f"""SELECT id, valor_centavos, pagador, status, recebido_em,
                   conferido_em, origem
            FROM pix
            WHERE recebido_em >= ? AND recebido_em < ? AND status IN ({marcas})
            ORDER BY recebido_em, id""",
        (inicio_ciclo(de).isoformat(), fim_ciclo(ate).isoformat(), *status),
    ).fetchall()


def _dia_do_parametro(texto, padrao: str) -> str:
    """Dia escolhido no /brutos. Lixo ou futuro voltam pro padrão, em vez de
    erro: é tela de gente, e a seta → no último dia não pode dar 500."""
    try:
        d = date.fromisoformat(texto or "")
    except ValueError:
        return padrao
    return min(d, date.fromisoformat(ciclo_atual())).isoformat()


# Excel trata célula que começa com = + - @ como fórmula. O pagador vem de
# e-mail — qualquer um escolhe o próprio nome no banco — então um "=HYPERLINK(…)"
# viraria link clicável na planilha do dono. O apóstrofo neutraliza.
_FORMULA = ("=", "+", "-", "@", "\t", "\r")


def _celula(v) -> str:
    v = "" if v is None else str(v)
    return "'" + v if v.startswith(_FORMULA) else v


def _resumo_dia(db, dia: str):
    linhas = _pix_do_ciclo(db, dia, dia)
    por_loja = {}
    for codigo in ORIGENS:
        por_loja[codigo] = {"nome": nome_origem(codigo), "qtd": 0, "soma": 0, "sem_valor": 0}
    pix = []
    for l in linhas:
        origem = l["origem"] or ORIGEM_ANTIGA
        t = por_loja.setdefault(
            origem, {"nome": nome_origem(origem), "qtd": 0, "soma": 0, "sem_valor": 0}
        )
        t["qtd"] += 1
        if l["valor_centavos"] is None:
            t["sem_valor"] += 1
        else:
            t["soma"] += l["valor_centavos"]
        pix.append({
            "hora": datetime.fromisoformat(l["recebido_em"]).strftime("%H:%M"),
            "data": datetime.fromisoformat(l["recebido_em"]).strftime("%d/%m"),
            "loja": nome_origem(origem),
            "origem": origem,
            "valor": _formata_valor(l["valor_centavos"]),
            "pagador": l["pagador"] or "Não identificado",
            "status": l["status"],
            "conferido": (datetime.fromisoformat(l["conferido_em"]).strftime("%d/%m %H:%M")
                          if l["conferido_em"] else None),
        })
    outros = db.execute(
        """SELECT status, COUNT(*) AS n FROM pix
           WHERE recebido_em >= ? AND recebido_em < ?
             AND status NOT IN ('ok', 'sem_valor')
           GROUP BY status""",
        (inicio_ciclo(dia).isoformat(), fim_ciclo(dia).isoformat()),
    ).fetchall()
    return {
        "pix": pix,
        "por_loja": [
            {**t, "soma_txt": _formata_valor(t["soma"])} for t in por_loja.values()
        ],
        "qtd": len(pix),
        "soma_txt": _formata_valor(sum(t["soma"] for t in por_loja.values())),
        "sem_conferir": sum(1 for p in pix if not p["conferido"]),
        "sem_valor": sum(t["sem_valor"] for t in por_loja.values()),
        "outros": {o["status"]: o["n"] for o in outros},
    }


def _texto_nao_reconhecidos(db) -> str:
    """A aba "Não reconhecidos": o mesmo conteúdo do /brutos de sempre."""
    # `ignorado` fica de fora: é a comunicação comum do banco, e o texto dela
    # nem foi gravado (veja TEXTO_NAO_GUARDADO). Listar dezenas dessas linhas
    # empurraria o `suspeito` de verdade pra fora do LIMIT 50 — e esta página
    # existe justamente pra ele ser encontrado. Sobra a contagem, que é o que
    # importa saber: se ela disparar num dia sem Pix, a triagem é que errou.
    linhas = db.execute(
        """SELECT id, status, recebido_em, texto_bruto, origem FROM pix
           WHERE status NOT IN ('ok', 'ignorado', 'antigo')
           ORDER BY id DESC LIMIT 50"""
    ).fetchall()
    # Contagem do ruído POR LOJA: são duas caixas de e-mail independentes, e
    # saber em qual delas o volume disparou é o que diz onde procurar.
    #
    # Do CICLO ATUAL, e não do banco inteiro: antes da retenção o banco só
    # tinha o dia, e "3 em Vapor Store" queria dizer "hoje". Continua querendo.
    ruido = db.execute(
        """SELECT origem, COUNT(*) AS n FROM pix
           WHERE status = 'ignorado' AND recebido_em >= ? GROUP BY origem""",
        (inicio_ciclo(ciclo_atual()).isoformat(),),
    ).fetchall()
    guardado = db.execute(
        "SELECT COUNT(*) FROM pix WHERE status = 'ignorado'"
    ).fetchone()[0]

    corpo = "\n\n".join(
        f"--- #{l['id']} | {nome_origem(l['origem'])} | {l['status']} | "
        f"ciclo {ciclo_de(l['recebido_em'])} | {l['recebido_em']} ---\n"
        f"{l['texto_bruto']}"
        for l in linhas
    ) or "Nada pendente."

    resumo = ", ".join(f"{r['n']} em {nome_origem(r['origem'])}" for r in ruido) or "nenhuma"
    dias_ign = retencao_ignorado_dias()
    janela = f"nos últimos {dias_ign} dias" if dias_ign else "no total guardado"
    corpo += (
        f"\n\n--- Comunicação comum do Nubank hoje (ciclo {ciclo_atual()}): {resumo} ---\n"
        f"{guardado} {janela}.\n"
        "Texto não guardado. Se alguma delas for um comprovante, ela está "
        "inteira no Gmail em label:caixa-ruido — remova a etiqueta e a ponte "
        "reprocessa."
    )
    return corpo


@app.route("/brutos", methods=["GET", "POST"])
@exige_login
def brutos():
    """Área do dono: Pix por dia (histórico) e notificações não reconhecidas.

    Atrás da SENHA_BRUTOS, valendo VALIDADE_BRUTOS_MIN. É a única tela que
    mostra ciclo fechado — o painel comum só vê o dia corrente."""
    erro = None
    if request.method == "POST":
        if SENHA_BRUTOS and hmac.compare_digest(request.form.get("senha", ""), SENHA_BRUTOS):
            session["brutos_em"] = relogio().isoformat()
            # POST → GET: sem isto, F5 na página reenviaria a senha.
            return redirect(url_for("brutos", **request.args.to_dict()))
        erro = "Senha incorreta."

    if not brutos_liberado():
        return render_template(
            "login.html",
            erro=erro,
            titulo="Notificações",
            subtitulo="Área restrita — informe a senha de acesso",
            botao="Desbloquear",
        )

    db = get_db()
    hoje = ciclo_atual()
    padrao = (date.fromisoformat(hoje) - timedelta(days=1)).isoformat()
    dia = _dia_do_parametro(request.args.get("dia"), padrao)
    aba = request.args.get("aba", "dia")
    if aba not in ("dia", "naorec", "api"):
        aba = "dia"
    d = date.fromisoformat(dia)

    # escape() porque o texto vem de e-mail: o corpo é escolhido por quem
    # manda, e cair cru dentro do HTML deixaria um <script> de remetente
    # qualquer rodar nesta página. Markup() só diz ao Jinja que JÁ foi escapado
    # aqui — sem ele o texto sairia escapado duas vezes.
    nao_reconhecidos = Markup(escape(_texto_nao_reconhecidos(db)))

    return render_template(
        "brutos.html",
        aba=aba,
        dia=dia,
        dia_txt=d.strftime("%d/%m/%Y"),
        anterior=(d - timedelta(days=1)).isoformat(),
        seguinte=(d + timedelta(days=1)).isoformat() if dia < hoje else None,
        aberto=dia == hoje,
        resumo=_resumo_dia(db, dia),
        nao_reconhecidos=nao_reconhecidos,
        hora_corte=f"{HORA_LIMPEZA:02d}:00",
        api_ligada=bool(_token_agente()),
    )


@app.get("/brutos/csv")
@exige_login
def brutos_csv():
    """CSV de um ciclo, pro Excel brasileiro abrir certo de primeira: BOM UTF-8
    (sem ele, "João" vira "JoÃ£o") e `;` como separador (o `,` é o decimal)."""
    if not brutos_liberado():
        return redirect(url_for("brutos"))
    hoje = ciclo_atual()
    padrao = (date.fromisoformat(hoje) - timedelta(days=1)).isoformat()
    dia = _dia_do_parametro(request.args.get("dia"), padrao)
    linhas = _pix_do_ciclo(get_db(), dia, dia)

    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    w.writerow(["ciclo", "data", "hora", "loja", "valor", "pagador", "status", "conferido_em"])
    for l in linhas:
        quando = datetime.fromisoformat(l["recebido_em"])
        conf = (datetime.fromisoformat(l["conferido_em"]).strftime("%d/%m/%Y %H:%M")
                if l["conferido_em"] else "")
        w.writerow([
            dia, quando.strftime("%d/%m/%Y"), quando.strftime("%H:%M"),
            _celula(nome_origem(l["origem"] or ORIGEM_ANTIGA)),
            _formata_valor(l["valor_centavos"]) or "",
            _celula(l["pagador"] or "Não identificado"),
            l["status"], conf,
        ])
    return Response(
        "﻿" + buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="pix-{dia}.csv"',
            "Cache-Control": "no-store",
        },
    )


# --------------------------------------------------------------------------
# API dos agentes — somente leitura
#
# Os agentes cruzam os Pix do dia com o xFood e o CRM de madrugada. Contrato
# completo em CONTRATO_PIX_AGENTE.md — mudou algo aqui, muda lá.
#
# O token é SÓ DE LEITURA e só serve aqui. Não é a mesma checagem do
# /ingest: `origem_do_token` só conhece os tokens das pontes, e esta função só
# conhece o dos agentes. Um não abre a porta do outro por construção, não por
# cuidado.
#
# Só `Authorization: Bearer`: o Traefik do EasyPanel derruba header próprio
# (veja o X-Ingest-Token em origem_do_token).
# --------------------------------------------------------------------------

def _token_agente() -> str:
    """O token configurado, ou "" (API desligada).

    Lido a cada chamada, e recusado se for igual ao de uma ponte: token
    repetido faria a chave de leitura também gravar Pix (e vice-versa). Melhor
    a API desligada e um erro no log do que essa porta aberta."""
    tok = os.environ.get("AGENTE_PIX_TOKEN", "").strip()
    if tok and any(tok == cfg["token"] for cfg in ORIGENS.values()):
        log.error("AGENTE_PIX_TOKEN igual a um token de ponte — API dos agentes desligada")
        return ""
    return tok


def _erro_api(msg, codigo):
    return jsonify(erro=msg), codigo


@app.get("/api/agente/pix")
def api_agente_pix():
    tok = _token_agente()
    if not tok:
        # 404, e não 401: API desligada é rota que não existe.
        return _erro_api("nao encontrado", 404)

    auth = request.headers.get("Authorization", "")
    enviado = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    # bytes, não str: compare_digest recusa str com acento, e um header com
    # lixo não pode virar 500.
    if not enviado or not hmac.compare_digest(enviado.encode(), tok.encode()):
        log.warning("api agente | 401 | %s", request.path)
        return _erro_api("nao autorizado", 401)

    hoje = date.fromisoformat(ciclo_atual())
    args = request.args

    # --- período --------------------------------------------------------
    try:
        if "dia" in args and ("de" in args or "ate" in args):
            return _erro_api("use dia OU de/ate, não os dois", 400)
        if "de" in args or "ate" in args:
            if not (args.get("de") and args.get("ate")):
                return _erro_api("de e ate vão juntos", 400)
            de = date.fromisoformat(args["de"])
            ate = date.fromisoformat(args["ate"])
        elif args.get("dia"):
            de = ate = date.fromisoformat(args["dia"])
        else:
            # Sem dia: o último ciclo FECHADO, que é o que conferência e
            # fechamento usam.
            de = ate = hoje - timedelta(days=1)
    except ValueError:
        return _erro_api("data inválida, use AAAA-MM-DD", 400)

    if de > ate:
        return _erro_api("de depois de ate", 400)
    if ate > hoje:
        return _erro_api("data no futuro", 400)
    n_ciclos = (ate - de).days + 1
    if n_ciclos > AGENTE_MAX_CICLOS:
        return _erro_api(f"intervalo de até {AGENTE_MAX_CICLOS} ciclos", 400)

    # --- status ---------------------------------------------------------
    if args.get("status"):
        status = tuple(dict.fromkeys(s.strip() for s in args["status"].split(",") if s.strip()))
        if not status or any(s not in AGENTE_STATUS_PERMITIDOS for s in status):
            return _erro_api(
                "status aceitos: " + ",".join(AGENTE_STATUS_PERMITIDOS), 400
            )
    else:
        status = AGENTE_STATUS_PADRAO

    linhas = _pix_do_ciclo(get_db(), de, ate, status)
    periodo = de.isoformat() if de == ate else f"{de.isoformat()}..{ate.isoformat()}"
    if len(linhas) > AGENTE_MAX_LINHAS:
        log.info("api agente | 400 grande | %s | %s linhas", periodo, len(linhas))
        return _erro_api(
            f"mais de {AGENTE_MAX_LINHAS} linhas; peça um intervalo menor", 400
        )

    def _novo_total():
        return {"quantidade": 0, "soma_centavos": 0, "sem_valor": 0}

    def _soma(t, l):
        t["quantidade"] += 1
        if l["valor_centavos"] is None:
            t["sem_valor"] += 1
        else:
            t["soma_centavos"] += l["valor_centavos"]

    geral = _novo_total()
    por_origem = {c: {"origem_nome": nome_origem(c), **_novo_total()} for c in ORIGENS}
    por_ciclo = {}
    for i in range(n_ciclos):
        c = (de + timedelta(days=i)).isoformat()
        por_ciclo[c] = {
            "ciclo": c,
            "fechado": ciclo_fechado(c),
            **_novo_total(),
            "por_origem": {o: {"origem_nome": nome_origem(o), **_novo_total()} for o in ORIGENS},
        }

    pix = []
    for l in linhas:
        origem = l["origem"] or ORIGEM_ANTIGA
        ciclo = ciclo_de(l["recebido_em"])
        _soma(geral, l)
        _soma(por_origem.setdefault(origem, {"origem_nome": nome_origem(origem), **_novo_total()}), l)
        pc = por_ciclo[ciclo]
        _soma(pc, l)
        _soma(pc["por_origem"].setdefault(origem, {"origem_nome": nome_origem(origem), **_novo_total()}), l)
        pix.append({
            "id": l["id"],
            "ciclo": ciclo,
            "recebido_em": l["recebido_em"],
            "hora": datetime.fromisoformat(l["recebido_em"]).strftime("%H:%M"),
            "valor_centavos": l["valor_centavos"],
            "valor": _formata_valor(l["valor_centavos"]),
            "pagador": l["pagador"],
            "status": l["status"],
            "origem": origem,
            "origem_nome": nome_origem(origem),
            "conferido_em": l["conferido_em"],
        })

    def _com_texto(t):
        return {**t, "soma": _formata_valor(t["soma_centavos"])}

    resposta = {}
    if de == ate:
        resposta["dia"] = de.isoformat()
    else:
        resposta["de"], resposta["ate"] = de.isoformat(), ate.isoformat()
    resposta.update(
        # true só se TODOS os ciclos pedidos já fecharam.
        fechado=all(pc["fechado"] for pc in por_ciclo.values()),
        status=list(status),
        gerado_em=relogio().isoformat(),
        pix=pix,
        totais={
            "geral": _com_texto(geral),
            "por_origem": {o: _com_texto(t) for o, t in por_origem.items()},
            "por_ciclo": [
                {**_com_texto({k: v for k, v in pc.items() if k != "por_origem"}),
                 "por_origem": {o: _com_texto(t) for o, t in pc["por_origem"].items()}}
                for pc in por_ciclo.values()
            ],
        },
    )
    log.info("api agente | 200 | %s | %s | status=%s | %s linhas",
             request.path, periodo, ",".join(status), len(pix))
    return jsonify(resposta)


@app.get("/saude")
def saude():
    """`versao` é o servidor; `pontes` é o que cada Apps Script declarou na
    última vez que mandou um e-mail. São códigos com ciclos de vida separados: o
    servidor sobe por deploy, cada ponte por copiar e colar dentro do
    script.google.com. Ver todos lado a lado é o jeito de flagrar que um ficou
    pra trás — e com duas contas isso passa a poder acontecer em cada uma
    separadamente.

    `null` numa ponte significa "nunca mandou nada" — ou ela não foi instalada,
    ou o token dela está errado e está tomando 401."""
    con = sqlite3.connect(DB_PATH, timeout=10)
    try:
        linhas = con.execute("SELECT origem, versao FROM heartbeat").fetchall()
    finally:
        con.close()

    vistas = {origem: versao for origem, versao in linhas}
    return jsonify(
        ok=True,
        hora=relogio().isoformat(),
        versao=VERSAO,
        pontes={codigo: vistas.get(codigo) for codigo in ORIGENS},
    )


# TEMPORÁRIO — diagnóstico do 401 atrás do Traefik.
# Devolve só NOMES e TAMANHOS de header; nunca o valor de nenhum deles.
# Remover junto com VERSAO quando a causa estiver identificada.
@app.get("/saude/headers")
def saude_headers():
    xit = request.headers.get("X-Ingest-Token", "")
    auth = request.headers.get("Authorization", "")
    return jsonify(
        versao=VERSAO,
        headers_recebidos=sorted(request.headers.keys()),
        x_ingest_token_chegou=bool(xit),
        x_ingest_token_len=len(xit),
        authorization_chegou=bool(auth),
        authorization_len=len(auth),
        authorization_tem_prefixo_bearer=auth.lower().startswith("bearer "),
        # Por origem, desde que passaram a ser duas: o sintoma mais provável de
        # 401 agora é uma delas ter ficado sem token configurado no EasyPanel.
        # Continua sem dizer se o token ENVIADO bate — isto informa configuração,
        # não é oráculo de senha.
        tokens={
            codigo: {
                "configurado": bool(cfg["token"]),
                "len": len(cfg["token"]),
            }
            for codigo, cfg in ORIGENS.items()
        },
    )


init_db()
# PIX_SEM_LOOP=1 só nos testes: eles chamam a retenção na mão, com relógio
# controlado, e uma thread de verdade correndo junto embaralharia o resultado.
if os.environ.get("PIX_SEM_LOOP") != "1":
    threading.Thread(target=_loop_limpeza, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
