"""Worker IMAP IDLE — entrega comprovantes do Nubank em segundos pro pix-caixa.

Complementa o gmail-apps-script.gs sem substituí-lo:
  - Escuta em tempo real via IMAP IDLE na pasta especial \\All ("Todos os
    e-mails" / "All Mail", independente do idioma da conta).
  - Opera somente leitura (select_folder readonly=True e BODY.PEEK): nunca
    marca e-mail como lido e nunca cria/altera etiquetas — as etiquetas
    continuam sendo responsabilidade do Apps Script.
  - Envia o mesmo Message-ID e X-GM-MSGID (em hex minúsculo, igual ao
    msg.getId() do Apps Script) pro /ingest/pix. Assim a deduplicação do
    servidor segura o mesmo Pix vindo do worker, do Apps Script ou das contas
    de backup (vapor/vaporreserva e royal/royalreserva).
  - Não filtra assunto nem conteúdo: manda tudo do domínio nubank.com.br pro
    servidor decidir (mesma regra do busca_() no Apps Script).

Serviço independente no EasyPanel usando o mesmo Dockerfile com comando:
    python imap_worker.py
"""

from __future__ import annotations

import email
import email.policy
import html
import logging
import os
import re
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.utils import getaddresses
from typing import Callable, Mapping
from urllib.parse import quote

import requests

try:
    from imapclient import IMAPClient
    from imapclient.exceptions import IMAPClientError
except ImportError:  # pragma: no cover - permite testes unitários sem imapclient
    IMAPClient = None  # type: ignore[assignment]
    IMAPClientError = Exception  # type: ignore[misc, assignment]

VERSAO_PONTE = "imap-1"
REMETENTE = "nubank.com.br"

IMAP_HOST_PADRAO = "imap.gmail.com"
IMAP_PORT_PADRAO = 993

DIAS_RETROATIVOS = 2
IDLE_RENOVAR_SEG = 25 * 60
IDLE_CHECK_TIMEOUT_SEG = 30
RETRY_PENDENTE_SEG = 30
IMAP_TIMEOUT_SEG = 30
HTTP_TIMEOUT_SEG = 15

BACKOFF_INICIAL_SEG = 5
BACKOFF_MAX_SEG = 60
CONEXAO_ESTAVEL_SEG = 30

LOTE_FETCH = 10
MAX_ENVIADAS_CACHE = 5000
TTL_ENVIADAS_SEG = 7 * 24 * 60 * 60

TZ = timezone(timedelta(hours=-3))

log = logging.getLogger("pix-imap")

_HTML_STYLE_SCRIPT_RE = re.compile(r"<(style|script)\b[^>]*>.*?</\1>", re.I | re.S)
_HTML_BR_RE = re.compile(r"<br\b[^>]*>", re.I)
_HTML_BLOCO_FIM_RE = re.compile(r"</(?:p|div|tr|li|h\d)>", re.I)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_NBSP_RE = re.compile(r"&nbsp;", re.I)
_HTML_ZWNJ_RE = re.compile(r"&zwnj;", re.I)
_QUEBRAS_RE = re.compile(r"\n{3,}")


class _FormatterSP(logging.Formatter):
    """Formata o horário do log em São Paulo (UTC-3), igual ao app.py."""

    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, tz=TZ)
        return dt.strftime(datefmt or "%Y-%m-%d %H:%M:%S")


def configurar_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_FormatterSP("%(asctime)s %(levelname)s %(message)s"))
    raiz = logging.getLogger()
    raiz.handlers.clear()
    raiz.addHandler(handler)
    raiz.setLevel(logging.INFO)


def carregar_env_local(caminho: str | None = None) -> int:
    """Lê um arquivo .env ao lado deste script, só para teste local.

    No EasyPanel o arquivo não existe e as variáveis vêm do serviço. Variável
    que já está no ambiente NUNCA é sobrescrita pelo arquivo. Retorna quantas
    variáveis foram carregadas (sem logar nenhum valor).
    """
    if caminho is None:
        caminho = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.isfile(caminho):
        return 0
    carregadas = 0
    with open(caminho, encoding="utf-8") as arq:
        for linha in arq:
            linha = linha.strip()
            if not linha or linha.startswith("#") or "=" not in linha:
                continue
            chave, valor = linha.split("=", 1)
            chave = chave.strip()
            valor = valor.strip()
            if len(valor) >= 2 and valor[0] == valor[-1] and valor[0] in "\"'":
                valor = valor[1:-1]
            if chave and chave not in os.environ:
                os.environ[chave] = valor
                carregadas += 1
    return carregadas


@dataclass(frozen=True)
class ContaIMAP:
    nome: str
    user: str
    senha: str = field(repr=False)
    token: str = field(repr=False)


def _mascarar_segredos(texto: str, conta: ContaIMAP) -> str:
    """Garante que senha e token nunca apareçam em mensagens de erro/log."""
    resultado = texto
    for segredo in (conta.senha, conta.token):
        if segredo:
            resultado = resultado.replace(segredo, "***")
    return resultado


def carregar_contas(env: Mapping[str, str] | None = None) -> list[ContaIMAP]:
    """Lê IMAP_CONTAS e as variáveis IMAP_<NOME>_{USER,SENHA,TOKEN}.

    Contas com qualquer variável ausente ou vazia são puladas com aviso no log,
    sem derrubar as demais. Espaços da senha de app do Gmail são removidos.
    """
    fonte = os.environ if env is None else env
    bruto = (fonte.get("IMAP_CONTAS") or "").strip()
    if not bruto:
        log.warning("IMAP_CONTAS vazia ou não definida — nenhuma conta carregada")
        return []

    contas: list[ContaIMAP] = []
    vistos: set[str] = set()

    for pedaco in bruto.split(","):
        nome = pedaco.strip()
        if not nome:
            continue
        chave_norm = nome.lower()
        if chave_norm in vistos:
            continue
        vistos.add(chave_norm)

        prefixo = f"IMAP_{nome.upper()}_"
        var_user = f"{prefixo}USER"
        var_senha = f"{prefixo}SENHA"
        var_token = f"{prefixo}TOKEN"

        user = (fonte.get(var_user) or "").strip()
        # O Google exibe a senha de app em 4 blocos separados por espaço;
        # no login IMAP esses espaços precisam ser removidos.
        senha = "".join((fonte.get(var_senha) or "").split())
        token = (fonte.get(var_token) or "").strip()

        faltando = []
        if not user:
            faltando.append(var_user)
        if not senha:
            faltando.append(var_senha)
        if not token:
            faltando.append(var_token)

        if faltando:
            log.warning(
                "[%s] conta pulada — faltam variáveis: %s",
                nome,
                ", ".join(faltando),
            )
            continue

        contas.append(ContaIMAP(nome=nome, user=user, senha=senha, token=token))

    return contas


def xgm_msgid_para_hex(valor) -> str:
    """Converte o X-GM-MSGID decimal (64-bit) para hexadecimal minúsculo,
    compatível com msg.getId() do Google Apps Script."""
    if valor is None or isinstance(valor, bool):
        return ""
    if isinstance(valor, int):
        return f"{valor:x}" if valor >= 0 else ""
    if isinstance(valor, bytes):
        texto = valor.decode("ascii", errors="ignore").strip()
    elif isinstance(valor, str):
        texto = valor.strip()
    else:
        return ""
    if not texto or not texto.isdigit():
        return ""
    return f"{int(texto, 10):x}"


def achatar_html(html_bruto: str) -> str:
    """Achata HTML replicando o fallback de texto_() no gmail-apps-script.gs:
    <br> e </p|div|tr|li|hN> viram \\n antes de remover tags; &nbsp; -> espaço;
    &zwnj; removido; &amp; -> &; 3+ quebras -> 2.
    """
    texto = html_bruto.replace("\r\n", "\n").replace("\r", "\n")
    texto = _HTML_STYLE_SCRIPT_RE.sub("", texto)
    texto = _HTML_BR_RE.sub("\n", texto)
    texto = _HTML_BLOCO_FIM_RE.sub("\n", texto)
    texto = _HTML_TAG_RE.sub("", texto)
    texto = _HTML_NBSP_RE.sub(" ", texto)
    texto = _HTML_ZWNJ_RE.sub("", texto)
    texto = html.unescape(texto)
    texto = texto.replace("\u00a0", " ")
    texto = texto.replace("\u200c", "")
    texto = _QUEBRAS_RE.sub("\n\n", texto)
    return texto


def decodificar_parte(part) -> str:
    """Decodifica quoted-printable/base64 e charset de uma parte MIME."""
    payload = part.get_payload(decode=True)
    if payload is None:
        raw = part.get_payload()
        return raw if isinstance(raw, str) else ""

    charsets: list[str] = []
    declarado = part.get_content_charset()
    if declarado:
        charsets.append(declarado)
    charsets.extend(["utf-8", "latin-1"])

    for cs in charsets:
        try:
            return payload.decode(cs)
        except (LookupError, UnicodeDecodeError):
            continue
    return payload.decode("utf-8", errors="replace")


def extrair_texto_email(msg) -> str:
    """Usa a parte text/plain se existir (e não for vazia); senão achata text/html."""
    planos: list[str] = []
    htmls: list[str] = []

    partes = msg.walk() if msg.is_multipart() else [msg]
    for parte in partes:
        if parte.is_multipart():
            continue
        if (parte.get_content_disposition() or "").lower() == "attachment":
            continue
        tipo = (parte.get_content_type() or "").lower()
        if tipo == "text/plain":
            conteudo = decodificar_parte(parte).replace("\r\n", "\n").replace("\r", "\n")
            if conteudo.strip():
                planos.append(conteudo)
        elif tipo == "text/html":
            conteudo = decodificar_parte(parte)
            if conteudo.strip():
                htmls.append(conteudo)

    if planos:
        return "\n".join(planos)
    if htmls:
        return achatar_html("\n".join(htmls))
    return ""


def extrair_message_id(msg) -> str:
    """Retorna o cabeçalho RFC Message-ID exatamente como está no e-mail (sem quebras)."""
    bruto = msg.get("Message-ID")
    if bruto is None:
        return ""
    return re.sub(r"[\r\n]+", "", str(bruto)).strip()


def remetente_e_nubank(origem_ou_msg) -> bool:
    """True se algum endereço em From pertencer ao domínio nubank.com.br."""
    if isinstance(origem_ou_msg, str):
        cabecalhos = [origem_ou_msg]
    elif hasattr(origem_ou_msg, "get_all"):
        cabecalhos = [str(v) for v in (origem_ou_msg.get_all("From") or [])]
    else:
        return False

    for _, endereco in getaddresses(cabecalhos):
        if "@" not in endereco:
            continue
        dominio = endereco.rsplit("@", 1)[1].strip().lower().rstrip(".")
        if dominio == REMETENTE or dominio.endswith("." + REMETENTE):
            return True
    return False


def montar_url(
    caixa_url: str,
    message_id: str = "",
    gmail_id: str = "",
    versao: str = VERSAO_PONTE,
) -> str:
    """Monta a URL do /ingest/pix no mesmo formato do enviar_() do Apps Script."""
    base = caixa_url.strip().rstrip("/")
    partes = [f"ponte={quote(versao, safe='')}"]
    mid = (message_id or "").strip()
    gid = (gmail_id or "").strip()
    if mid:
        partes.append(f"message_id={quote(mid, safe='')}")
    if gid:
        partes.append(f"msg={quote(gid, safe='')}")
    return f"{base}/ingest/pix?{'&'.join(partes)}"


def encontrar_pasta_all(pastas, nome_conta: str = "") -> str:
    """Localiza a pasta "Todos os e-mails" pela flag special-use \\All."""
    for flags, _delim, nome in pastas:
        norm_flags = set()
        for fl in flags or ():
            if isinstance(fl, bytes):
                norm_flags.add(fl.decode("ascii", errors="ignore").lower())
            else:
                norm_flags.add(str(fl).lower())
        if "\\noselect" in norm_flags:
            continue
        if "\\all" in norm_flags:
            return nome.decode("utf-8", errors="replace") if isinstance(nome, bytes) else str(nome)

    prefixo = f"[{nome_conta}] " if nome_conta else ""
    log.warning(
        "%spasta special-use \\All não encontrada — usando INBOX "
        "(verifique 'Mostrar em IMAP' em Todos os e-mails no Gmail)",
        prefixo,
    )
    return "INBOX"


def enviar_mensagem(
    caixa_url: str,
    conta: ContaIMAP,
    corpo: str,
    message_id: str = "",
    gmail_id: str = "",
    session=None,
) -> str:
    """Envia o texto do e-mail ao /ingest/pix replicando enviar_() do Apps Script.

    Retorna o status devolvido pelo servidor ('ok', 'duplicado', 'sem_valor',
    'suspeito', 'ignorado') ou 'erro' quando deve ser retentado depois.
    """
    url = montar_url(caixa_url, message_id=message_id, gmail_id=gmail_id)
    cliente_http = session if session is not None else requests

    try:
        resp = cliente_http.post(
            url,
            data=corpo.encode("utf-8"),
            headers={
                "Authorization": f"Bearer {conta.token}",
                "Content-Type": "text/plain; charset=utf-8",
            },
            allow_redirects=False,
            timeout=HTTP_TIMEOUT_SEG,
        )
    except requests.RequestException as exc:
        log.error(
            "[%s] ERRO de rede ao enviar pro servidor: %s",
            conta.nome,
            _mascarar_segredos(str(exc), conta),
        )
        return "erro"

    codigo = resp.status_code
    if codigo != 200:
        if codigo == 401:
            log.error(
                "[%s] ERRO 401 — IMAP_%s_TOKEN não bate com o do servidor.",
                conta.nome,
                conta.nome.upper(),
            )
        else:
            trecho = _mascarar_segredos((resp.text or "").strip()[:300], conta)
            log.error("[%s] ERRO HTTP %s: %s", conta.nome, codigo, trecho)
        return "erro"

    try:
        dados = resp.json()
    except ValueError as exc:
        log.error("[%s] ERRO: resposta 200 mas JSON ilegível — %s", conta.nome, exc)
        return "erro"

    status = dados.get("status") if isinstance(dados, dict) else None
    if not isinstance(status, str) or not status:
        log.error("[%s] ERRO: resposta 200 sem campo 'status' válido", conta.nome)
        return "erro"

    if status in ("suspeito", "sem_valor"):
        log.warning(
            "[%s] status=%s — e-mail com cara de comprovante não foi lido pelo servidor",
            conta.nome,
            status,
        )
    else:
        log.info("[%s] status=%s", conta.nome, status)

    return status


def _pegar_campo_fetch(dados: Mapping, chave_alvo: bytes):
    alvo = chave_alvo.lower()
    for chave, valor in dados.items():
        if isinstance(chave, bytes):
            if chave.lower() == alvo:
                return valor
        elif isinstance(chave, str):
            if chave.encode("ascii", errors="ignore").lower() == alvo:
                return valor
    return None


def _pegar_info_pasta(info: Mapping | None, chave_alvo: bytes) -> int | None:
    if not info:
        return None
    valor = _pegar_campo_fetch(info, chave_alvo)
    if isinstance(valor, int) and not isinstance(valor, bool):
        return valor
    return None


def _resposta_tem_exists(respostas) -> bool:
    for item in respostas or ():
        if not isinstance(item, (tuple, list)) or len(item) < 2:
            continue
        tipo = item[1]
        if isinstance(tipo, bytes) and tipo.upper() == b"EXISTS":
            return True
        if isinstance(tipo, str) and tipo.upper() == "EXISTS":
            return True
    return False


def _resposta_tem_bye(respostas) -> bool:
    for item in respostas or ():
        if not isinstance(item, (tuple, list)):
            continue
        for parte in item[:2]:
            if isinstance(parte, bytes) and parte.upper() == b"BYE":
                return True
            if isinstance(parte, str) and parte.upper() == "BYE":
                return True
    return False


def _podar_cache(cache: dict, agora: float) -> None:
    if len(cache) <= MAX_ENVIADAS_CACHE:
        return
    corte = agora - TTL_ENVIADAS_SEG
    antigas = [k for k, ts in cache.items() if ts < corte]
    for k in antigas:
        cache.pop(k, None)


def processar_uids(
    client,
    conta: ContaIMAP,
    caixa_url: str,
    uids: list[int],
    uidvalidity: int | None,
    enviadas_uids: dict[tuple[int | None, int], float],
    ids_enviados: dict[str, float],
    uids_para_retry: set[int],
    http_session=None,
) -> int:
    """Busca mensagens via BODY.PEEK[], valida remetente e envia ao /ingest/pix.

    Retorna quantas mensagens foram enviadas com sucesso (não erro) nesta chamada.
    """
    pendentes = sorted({u for u in uids if (uidvalidity, u) not in enviadas_uids})
    if not pendentes:
        return 0

    processadas = 0
    agora = time.monotonic()

    for i in range(0, len(pendentes), LOTE_FETCH):
        lote = pendentes[i : i + LOTE_FETCH]
        respostas = client.fetch(lote, ["X-GM-MSGID", "BODY.PEEK[]"])

        for uid in lote:
            dados = respostas.get(uid)
            if not dados:
                continue

            raw_bytes = _pegar_campo_fetch(dados, b"BODY[]")
            if not raw_bytes:
                log.warning("[%s] uid=%s sem corpo RFC822 — pulando", conta.nome, uid)
                enviadas_uids[(uidvalidity, uid)] = agora
                uids_para_retry.discard(uid)
                continue

            if isinstance(raw_bytes, str):
                raw_bytes = raw_bytes.encode("utf-8", errors="replace")

            msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
            if not remetente_e_nubank(msg):
                enviadas_uids[(uidvalidity, uid)] = agora
                uids_para_retry.discard(uid)
                continue

            message_id = extrair_message_id(msg)
            xgm_raw = _pegar_campo_fetch(dados, b"X-GM-MSGID")
            gmail_id = xgm_msgid_para_hex(xgm_raw)
            chave_msg = message_id or gmail_id

            if chave_msg and chave_msg in ids_enviados:
                enviadas_uids[(uidvalidity, uid)] = agora
                uids_para_retry.discard(uid)
                continue

            corpo = extrair_texto_email(msg)
            if not corpo.strip():
                log.warning("[%s] uid=%s com corpo vazio — pulando", conta.nome, uid)
                enviadas_uids[(uidvalidity, uid)] = agora
                uids_para_retry.discard(uid)
                continue

            status = enviar_mensagem(
                caixa_url,
                conta,
                corpo,
                message_id=message_id,
                gmail_id=gmail_id,
                session=http_session,
            )

            if status == "erro":
                uids_para_retry.add(uid)
            else:
                enviadas_uids[(uidvalidity, uid)] = agora
                if chave_msg:
                    ids_enviados[chave_msg] = agora
                uids_para_retry.discard(uid)
                processadas += 1

    _podar_cache(enviadas_uids, agora)
    _podar_cache(ids_enviados, agora)
    return processadas


def sincronizar_recentes(
    client,
    conta: ContaIMAP,
    caixa_url: str,
    uidvalidity: int | None,
    enviadas_uids: dict[tuple[int | None, int], float],
    ids_enviados: dict[str, float],
    uids_para_retry: set[int],
    http_session=None,
    hoje: date | None = None,
) -> list[int]:
    """Busca mensagens de nubank.com.br dos últimos 2 dias e processa as pendentes."""
    ref = hoje if hoje is not None else datetime.now(TZ).date()
    desde = ref - timedelta(days=DIAS_RETROATIVOS)
    uids = list(client.search(["SINCE", desde, "FROM", REMETENTE]))
    combinados = sorted(set(uids) | uids_para_retry)
    if combinados:
        processar_uids(
            client,
            conta,
            caixa_url,
            combinados,
            uidvalidity,
            enviadas_uids,
            ids_enviados,
            uids_para_retry,
            http_session=http_session,
        )
    return uids


def buscar_novos_uids_nubank(
    client,
    ultimo_uid: int,
    enviadas_uids: dict[tuple[int | None, int], float],
    uidvalidity: int | None,
) -> tuple[list[int], int]:
    """Busca somente os UIDs acima de ultimo_uid e filtra pelo cabeçalho From."""
    encontrados = client.search(["UID", f"{ultimo_uid + 1}:*"])
    novos = sorted(u for u in encontrados if u > ultimo_uid)
    if not novos:
        return [], ultimo_uid

    novo_ultimo = max(ultimo_uid, novos[-1])
    candidatos = [u for u in novos if (uidvalidity, u) not in enviadas_uids]
    if not candidatos:
        return [], novo_ultimo

    filtrados: list[int] = []
    for i in range(0, len(candidatos), LOTE_FETCH):
        lote = candidatos[i : i + LOTE_FETCH]
        cabecalhos = client.fetch(lote, ["BODY.PEEK[HEADER.FIELDS (FROM)]"])
        for uid in lote:
            dados = cabecalhos.get(uid) or {}
            hdr_bytes = _pegar_campo_fetch(dados, b"BODY[HEADER.FIELDS (FROM)]")
            if hdr_bytes is None:
                # Sem cabeçalho retornado: deixa o fetch completo decidir.
                filtrados.append(uid)
                continue
            if isinstance(hdr_bytes, str):
                hdr_bytes = hdr_bytes.encode("utf-8", errors="replace")
            hdr_msg = email.message_from_bytes(hdr_bytes, policy=email.policy.default)
            if remetente_e_nubank(hdr_msg):
                filtrados.append(uid)

    return filtrados, novo_ultimo


def _fechar_cliente(client, em_idle: bool) -> None:
    if client is None:
        return
    if em_idle:
        try:
            client.idle_done()
        except Exception:
            pass
    try:
        client.logout()
    except Exception:
        pass


def rodar_conta(
    conta: ContaIMAP,
    caixa_url: str,
    stop_event: threading.Event,
    imap_host: str = IMAP_HOST_PADRAO,
    imap_port: int = IMAP_PORT_PADRAO,
    cliente_factory: Callable | None = None,
    http_session=None,
) -> None:
    """Loop eterno (por conta) com reconexão com backoff, sync inicial e IDLE."""
    if cliente_factory is None:
        if IMAPClient is None:
            raise RuntimeError(
                "Biblioteca imapclient não instalada — rode pip install -r requirements.txt"
            )
        cliente_factory = IMAPClient

    sessao_propria = http_session is None
    sessao = requests.Session() if sessao_propria else http_session
    enviadas_uids: dict[tuple[int | None, int], float] = {}
    ids_enviados: dict[str, float] = {}
    backoff = BACKOFF_INICIAL_SEG

    try:
        while not stop_event.is_set():
            client = None
            em_idle = False
            conectado_em: float | None = None
            uids_para_retry: set[int] = set()

            try:
                client = cliente_factory(
                    imap_host,
                    port=imap_port,
                    ssl=True,
                    use_uid=True,
                    timeout=IMAP_TIMEOUT_SEG,
                )
                client.login(conta.user, conta.senha)
                pasta = encontrar_pasta_all(client.list_folders(), conta.nome)
                info = client.select_folder(pasta, readonly=True)
                conectado_em = time.monotonic()

                uidvalidity = _pegar_info_pasta(info, b"UIDVALIDITY")
                uidnext = _pegar_info_pasta(info, b"UIDNEXT")
                log.info("[%s] conectado (pasta=%r)", conta.nome, pasta)

                uids_iniciais = sincronizar_recentes(
                    client,
                    conta,
                    caixa_url,
                    uidvalidity,
                    enviadas_uids,
                    ids_enviados,
                    uids_para_retry,
                    http_session=sessao,
                )
                ultimo_uid = max(
                    (uidnext - 1) if uidnext else 0,
                    max(uids_iniciais, default=0),
                )

                client.idle()
                em_idle = True
                idle_inicio = time.monotonic()
                ultimo_retry = time.monotonic()

                while not stop_event.is_set():
                    agora = time.monotonic()
                    if conectado_em is not None and agora - conectado_em >= CONEXAO_ESTAVEL_SEG:
                        backoff = BACKOFF_INICIAL_SEG

                    restante_idle = IDLE_RENOVAR_SEG - (agora - idle_inicio)
                    if restante_idle <= 0:
                        client.idle_done()
                        em_idle = False
                        client.noop()
                        uids_varridos = sincronizar_recentes(
                            client,
                            conta,
                            caixa_url,
                            uidvalidity,
                            enviadas_uids,
                            ids_enviados,
                            uids_para_retry,
                            http_session=sessao,
                        )
                        if uids_varridos:
                            ultimo_uid = max(ultimo_uid, max(uids_varridos))
                        log.info("[%s] IDLE renovado", conta.nome)
                        client.idle()
                        em_idle = True
                        idle_inicio = time.monotonic()
                        ultimo_retry = time.monotonic()
                        continue

                    timeout = min(float(IDLE_CHECK_TIMEOUT_SEG), max(1.0, restante_idle))
                    if uids_para_retry:
                        restante_retry = RETRY_PENDENTE_SEG - (agora - ultimo_retry)
                        if restante_retry <= 0:
                            client.idle_done()
                            em_idle = False
                            processar_uids(
                                client,
                                conta,
                                caixa_url,
                                sorted(uids_para_retry),
                                uidvalidity,
                                enviadas_uids,
                                ids_enviados,
                                uids_para_retry,
                                http_session=sessao,
                            )
                            ultimo_retry = time.monotonic()
                            client.idle()
                            em_idle = True
                            idle_inicio = time.monotonic()
                            continue
                        timeout = min(timeout, max(1.0, restante_retry))

                    respostas = client.idle_check(timeout=timeout)
                    if stop_event.is_set():
                        break

                    if _resposta_tem_bye(respostas):
                        log.warning("[%s] servidor encerrou conexão (BYE) — reconectando", conta.nome)
                        break

                    if _resposta_tem_exists(respostas):
                        client.idle_done()
                        em_idle = False

                        if ultimo_uid > 0:
                            novos_nubank, ultimo_uid = buscar_novos_uids_nubank(
                                client, ultimo_uid, enviadas_uids, uidvalidity
                            )
                            alvo = sorted(set(novos_nubank) | uids_para_retry)
                            if alvo:
                                processar_uids(
                                    client,
                                    conta,
                                    caixa_url,
                                    alvo,
                                    uidvalidity,
                                    enviadas_uids,
                                    ids_enviados,
                                    uids_para_retry,
                                    http_session=sessao,
                                )
                        else:
                            uids_varridos = sincronizar_recentes(
                                client,
                                conta,
                                caixa_url,
                                uidvalidity,
                                enviadas_uids,
                                ids_enviados,
                                uids_para_retry,
                                http_session=sessao,
                            )
                            if uids_varridos:
                                ultimo_uid = max(ultimo_uid, max(uids_varridos))

                        client.idle()
                        em_idle = True
                        idle_inicio = time.monotonic()
                        ultimo_retry = time.monotonic()

            except (OSError, EOFError, TimeoutError, IMAPClientError, Exception) as exc:
                if stop_event.is_set():
                    break
                detalhe = _mascarar_segredos(str(exc), conta)
                log.warning(
                    "[%s] conexão IMAP falhou (%s: %s) — reconectando em %ss",
                    conta.nome,
                    type(exc).__name__,
                    detalhe,
                    backoff,
                )
            finally:
                _fechar_cliente(client, em_idle)

            if stop_event.is_set():
                break

            if conectado_em is not None and time.monotonic() - conectado_em >= CONEXAO_ESTAVEL_SEG:
                backoff = BACKOFF_INICIAL_SEG

            stop_event.wait(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX_SEG)
    finally:
        if sessao_propria:
            sessao.close()
        log.info("[%s] worker encerrado", conta.nome)


def main() -> int:
    configurar_logging()
    if carregar_env_local():
        log.info("variáveis lidas do .env local")

    caixa_url = (os.environ.get("CAIXA_URL") or "").strip().rstrip("/")
    if not caixa_url:
        log.error("CAIXA_URL não configurada — encerrando worker IMAP")
        return 1

    contas = carregar_contas()
    if not contas:
        log.error("Nenhuma conta IMAP válida configurada — encerrando")
        return 1

    imap_host = (os.environ.get("IMAP_HOST") or IMAP_HOST_PADRAO).strip() or IMAP_HOST_PADRAO
    try:
        imap_port = int((os.environ.get("IMAP_PORT") or str(IMAP_PORT_PADRAO)).strip())
    except ValueError:
        log.warning("IMAP_PORT inválido — usando %s", IMAP_PORT_PADRAO)
        imap_port = IMAP_PORT_PADRAO

    stop_event = threading.Event()

    def _parar(signum, _frame):
        log.info("sinal %s recebido — encerrando workers", signum)
        stop_event.set()

    for sig_nome in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_nome, None)
        if sig is not None:
            signal.signal(sig, _parar)

    log.info(
        "iniciando worker IMAP %s para %d conta(s): %s",
        VERSAO_PONTE,
        len(contas),
        ", ".join(c.nome for c in contas),
    )

    threads: list[threading.Thread] = []
    for conta in contas:
        t = threading.Thread(
            target=rodar_conta,
            name=f"imap-{conta.nome}",
            args=(conta, caixa_url, stop_event, imap_host, imap_port),
            daemon=True,
        )
        t.start()
        threads.append(t)

    try:
        while not stop_event.is_set():
            stop_event.wait(1.0)
    except KeyboardInterrupt:
        stop_event.set()

    for t in threads:
        t.join(timeout=5.0)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
