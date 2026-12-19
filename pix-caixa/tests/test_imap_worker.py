"""Testes unitários do worker IMAP IDLE (sem rede)."""

import email
import email.policy
import logging
from datetime import date, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
import requests

import imap_worker as iw
from conftest import carimbo, contar, sp


# --- Achatamento de HTML e extração MIME ---------------------------------

def test_achatar_html_replica_fallback_de_texto_gs():
    html_nubank = (
        "<html><head><style>body { color: #820ad1; }</style></head><body>"
        "<h2>Pix recebido com sucesso.</h2>"
        "<p>Olá,&nbsp;Titular.</p>"
        "<div>Você recebeu um Pix de JOÃO &amp; MARIA e o valor já está disponível</div>"
        "<table><tr><td><strong>Valor Recebido:</strong><br/>R$&nbsp;157,99<BR />"
        "11 DEZ às 17:31</td></tr></table>"
        "<ul><li>Item&zwnj;&zwnj;&zwnj; único</li></ul>"
        "<br><br><br><br><p>Rodapé</p>"
        "</body></html>"
    )
    texto = iw.achatar_html(html_nubank)

    assert "color: #820ad1" not in texto
    assert "<" not in texto and ">" not in texto
    assert "Olá, Titular." in texto
    assert "JOÃO & MARIA" in texto
    assert "Valor Recebido:\nR$ 157,99\n11 DEZ às 17:31" in texto
    assert "&nbsp;" not in texto
    assert "&zwnj;" not in texto
    assert "\u200c" not in texto
    assert "Item único" in texto
    assert "\n\n\n" not in texto
    assert "\n\nRodapé" in texto


def test_extrair_texto_prefere_text_plain_quando_existe():
    raw = (
        b"From: Nubank <todomundo@nubank.com.br>\r\n"
        b"Message-ID: <plain1@sendgrid.net>\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/alternative; boundary="bnd"\r\n\r\n'
        b"--bnd\r\n"
        b'Content-Type: text/plain; charset="utf-8"\r\n\r\n'
        b"Texto puro preferido\r\n"
        b"--bnd\r\n"
        b'Content-Type: text/html; charset="utf-8"\r\n\r\n'
        b"<p>HTML alternativo</p>\r\n"
        b"--bnd--\r\n"
    )
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    assert iw.extrair_texto_email(msg).strip() == "Texto puro preferido"


def test_extrair_texto_cai_pro_html_quando_plain_ausente_ou_vazio():
    raw = (
        b"From: Nubank <todomundo@nubank.com.br>\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: multipart/alternative; boundary="bnd"\r\n\r\n'
        b"--bnd\r\n"
        b'Content-Type: text/plain; charset="utf-8"\r\n\r\n'
        b"   \r\n\t\r\n"
        b"--bnd\r\n"
        b'Content-Type: text/html; charset="utf-8"\r\n\r\n'
        b"<p>Valor Recebido:</p><br>R$ 25,00\r\n"
        b"--bnd--\r\n"
    )
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    texto = iw.extrair_texto_email(msg)
    assert "Valor Recebido:\n\nR$ 25,00" in texto


def test_extrair_texto_decodifica_quoted_printable_utf8_e_latin1_e_casa_no_parser(app_mod):
    # HTML puro com quoted-printable UTF-8 + quebra de linha suave (=)
    raw_utf8 = (
        b"From: Nubank <todomundo@nubank.com.br>\r\n"
        b"Message-ID: <qp-utf8@sendgrid.net>\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: text/html; charset="utf-8"\r\n'
        b"Content-Transfer-Encoding: quoted-printable\r\n\r\n"
        b"<p>Voc=C3=AA recebeu um Pix de JOS=C3=89 DA SILVA e o valor j=C3=A1 est=\r\n"
        b"=C3=A1 dispon=C3=ADvel na sua conta do Nubank.</p>"
        b"<div><strong>Valor Recebido:</strong><br>R$&nbsp;89,90<br>"
        b"11 DEZ =C3=A0s 14:25</div>"
    )
    msg_utf8 = email.message_from_bytes(raw_utf8, policy=email.policy.default)
    texto_utf8 = iw.extrair_texto_email(msg_utf8)
    assert app_mod.parse(texto_utf8) == (8990, "JOSÉ DA SILVA", "ok", "11 DEZ às 14:25")

    # HTML puro com quoted-printable ISO-8859-1
    raw_latin1 = (
        b"From: Nubank <todomundo@nubank.com.br>\r\n"
        b"Message-ID: <qp-latin1@sendgrid.net>\r\n"
        b"MIME-Version: 1.0\r\n"
        b'Content-Type: text/html; charset="iso-8859-1"\r\n'
        b"Content-Transfer-Encoding: quoted-printable\r\n\r\n"
        b"<p>Voc=EA recebeu uma transfer=EAncia de ANA CL=C1UDIA e o valor j=E1 t=E1 "
        b"na sua conta do Nubank.</p>"
        b"<p>Valor recebido:</p><div>R$ 1.250,50<br>11 DEZ =E0s 19:05</div>"
    )
    msg_latin1 = email.message_from_bytes(raw_latin1, policy=email.policy.default)
    texto_latin1 = iw.extrair_texto_email(msg_latin1)
    assert app_mod.parse(texto_latin1) == (125050, "ANA CLÁUDIA", "ok", "11 DEZ às 19:05")


# --- Conversão de X-GM-MSGID para hex ------------------------------------

def test_xgm_msgid_para_hex_converte_para_hex_minusculo():
    assert iw.xgm_msgid_para_hex(1672749667872724050) == "1736ccf5d7b4d452"
    assert iw.xgm_msgid_para_hex(1278455344230334865) == "11bdfc5cae0c8191"
    assert iw.xgm_msgid_para_hex(0xABCDEF0123456789) == "abcdef0123456789"
    assert iw.xgm_msgid_para_hex(" 1672749667872724050 ") == "1736ccf5d7b4d452"
    assert iw.xgm_msgid_para_hex(b"1278455344230334865") == "11bdfc5cae0c8191"
    assert iw.xgm_msgid_para_hex(255) == "ff"
    assert iw.xgm_msgid_para_hex(0) == "0"


@pytest.mark.parametrize("invalido", [None, "", "   ", "abc", b"nao-numero", -1, True, False])
def test_xgm_msgid_para_hex_rejeita_invalidos(invalido):
    assert iw.xgm_msgid_para_hex(invalido) == ""


# --- Montagem da URL e compatibilidade com o dedup do servidor -----------

def test_montar_url_formato_e_encoding():
    url = iw.montar_url(
        "https://caixa.exemplo.com/",
        message_id="<abc+1/2@geopod-ismtpd-5>",
        gmail_id="1736ccf5d7b4d452",
        versao="imap-1",
    )
    assert url == (
        "https://caixa.exemplo.com/ingest/pix"
        "?ponte=imap-1"
        "&message_id=%3Cabc%2B1%2F2%40geopod-ismtpd-5%3E"
        "&msg=1736ccf5d7b4d452"
    )
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    assert parsed.path == "/ingest/pix"
    assert qs == {
        "ponte": ["imap-1"],
        "message_id": ["<abc+1/2@geopod-ismtpd-5>"],
        "msg": ["1736ccf5d7b4d452"],
    }


def test_montar_url_omite_parametros_vazios():
    assert iw.montar_url("https://caixa.exemplo.com") == (
        f"https://caixa.exemplo.com/ingest/pix?ponte={iw.VERSAO_PONTE}"
    )
    assert iw.montar_url("https://caixa.exemplo.com", gmail_id="18ab") == (
        f"https://caixa.exemplo.com/ingest/pix?ponte={iw.VERSAO_PONTE}&msg=18ab"
    )
    assert iw.montar_url("https://caixa.exemplo.com", message_id="<m1@x>") == (
        f"https://caixa.exemplo.com/ingest/pix?ponte={iw.VERSAO_PONTE}&message_id=%3Cm1%40x%3E"
    )


def test_url_do_worker_deduplica_com_backup_e_apps_script_no_servidor(app_mod, client, relogio):
    """Mesmo Message-ID vindo de vapor (worker), vaporreserva (outro X-GM-MSGID) e
    Apps Script (ponte-5) vira uma única linha no servidor."""
    relogio.ir(sp(2026, 12, 11, 16, 10))
    quando = carimbo(relogio.agora)
    corpo = (
        f"Você recebeu um Pix de LUCAS PEREIRA e o valor já está disponível na sua "
        f"conta do Nubank.\nValor Recebido:\nR$ 42,00\n{quando}"
    )
    mid = "<pix-unico-999@sendgrid.net>"
    headers = {
        "Authorization": "Bearer tok-vapor",
        "Content-Type": "text/plain; charset=utf-8",
    }

    # 1. Worker na conta principal (vapor)
    u1 = iw.montar_url("http://local", message_id=mid, gmail_id=iw.xgm_msgid_para_hex(1700000000000000001))
    r1 = client.post(urlparse(u1).path + "?" + urlparse(u1).query, data=corpo.encode("utf-8"), headers=headers)
    assert r1.status_code == 200
    assert r1.get_json() == {"status": "ok", "valor": 4200, "pagador": "LUCAS PEREIRA"}

    # 2. Worker na conta backup (vaporreserva): mesmo Message-ID, outro X-GM-MSGID
    u2 = iw.montar_url("http://local", message_id=mid, gmail_id=iw.xgm_msgid_para_hex(1700000000000000999))
    r2 = client.post(urlparse(u2).path + "?" + urlparse(u2).query, data=corpo.encode("utf-8"), headers=headers)
    assert r2.status_code == 200
    assert r2.get_json() == {"status": "duplicado"}

    # 3. Apps Script (ponte-5) 1 minuto depois
    u3 = iw.montar_url(
        "http://local",
        message_id=mid,
        gmail_id=iw.xgm_msgid_para_hex(1700000000000000001),
        versao="ponte-5",
    )
    r3 = client.post(urlparse(u3).path + "?" + urlparse(u3).query, data=corpo.encode("utf-8"), headers=headers)
    assert r3.status_code == 200
    assert r3.get_json() == {"status": "duplicado"}

    assert contar(app_mod, "status = 'ok'") == 1


# --- Leitura das 4 contas das variáveis de ambiente ----------------------

def test_carregar_4_contas_das_variaveis_de_ambiente():
    env = {
        "IMAP_CONTAS": "vapor,vaporreserva,royal,royalreserva",
        "IMAP_VAPOR_USER": "vapor@gmail.com",
        "IMAP_VAPOR_SENHA": "aaaa bbbb cccc dddd",
        "IMAP_VAPOR_TOKEN": "tok-vapor-store",
        "IMAP_VAPORRESERVA_USER": "vaporreserva@gmail.com",
        "IMAP_VAPORRESERVA_SENHA": "eeee ffff gggg hhhh",
        "IMAP_VAPORRESERVA_TOKEN": "tok-vapor-store",
        "IMAP_ROYAL_USER": "royal@gmail.com",
        "IMAP_ROYAL_SENHA": "iiii jjjj kkkk llll",
        "IMAP_ROYAL_TOKEN": "tok-royal-podsilha",
        "IMAP_ROYALRESERVA_USER": "royalreserva@gmail.com",
        "IMAP_ROYALRESERVA_SENHA": "mmmm nnnn oooo pppp",
        "IMAP_ROYALRESERVA_TOKEN": "tok-royal-podsilha",
    }

    contas = iw.carregar_contas(env)
    assert [c.nome for c in contas] == ["vapor", "vaporreserva", "royal", "royalreserva"]

    por_nome = {c.nome: c for c in contas}
    # vapor e vaporreserva compartilham o token da Vapor Store
    assert por_nome["vapor"].token == por_nome["vaporreserva"].token == "tok-vapor-store"
    # royal e royalreserva compartilham o token da Royal / Pods Ilha
    assert por_nome["royal"].token == por_nome["royalreserva"].token == "tok-royal-podsilha"
    # Espaços da senha de app são removidos
    assert por_nome["vapor"].senha == "aaaabbbbccccdddd"
    assert por_nome["royalreserva"].senha == "mmmmnnnnoooopppp"
    # repr nunca vaza senha nem token
    for c in contas:
        texto_repr = repr(c)
        assert c.senha not in texto_repr
        assert c.token not in texto_repr


def test_carregar_contas_pula_incompleta_com_aviso_sem_derrubar_outras(caplog):
    env = {
        "IMAP_CONTAS": "vapor, vaporreserva, royal, royalreserva",
        "IMAP_VAPOR_USER": "vapor@gmail.com",
        "IMAP_VAPOR_SENHA": "segredo-senha-vapor",
        "IMAP_VAPOR_TOKEN": "segredo-token-vapor",
        # vaporreserva sem senha
        "IMAP_VAPORRESERVA_USER": "vaporreserva@gmail.com",
        "IMAP_VAPORRESERVA_SENHA": "",
        "IMAP_VAPORRESERVA_TOKEN": "segredo-token-vapor",
        "IMAP_ROYAL_USER": "royal@gmail.com",
        "IMAP_ROYAL_SENHA": "segredo-senha-royal",
        "IMAP_ROYAL_TOKEN": "segredo-token-royal",
        # royalreserva sem user nem token
        "IMAP_ROYALRESERVA_SENHA": "segredo-senha-royalreserva",
    }

    with caplog.at_level(logging.WARNING, logger="pix-imap"):
        contas = iw.carregar_contas(env)

    assert [c.nome for c in contas] == ["vapor", "royal"]
    avisos = "\n".join(r.getMessage() for r in caplog.records)
    assert "[vaporreserva]" in avisos and "IMAP_VAPORRESERVA_SENHA" in avisos
    assert "[royalreserva]" in avisos and "IMAP_ROYALRESERVA_USER" in avisos and "IMAP_ROYALRESERVA_TOKEN" in avisos
    # Jamais vaza senha ou token no log
    for segredo in (
        "segredo-senha-vapor",
        "segredo-token-vapor",
        "segredo-senha-royal",
        "segredo-token-royal",
        "segredo-senha-royalreserva",
    ):
        assert segredo not in avisos


def test_carregar_contas_vazia_retorna_lista_vazia(caplog):
    with caplog.at_level(logging.WARNING, logger="pix-imap"):
        assert iw.carregar_contas({}) == []
    assert "IMAP_CONTAS" in caplog.text


# --- Pasta \All, filtro de remetente e envio HTTP (sem rede) -------------

def test_encontrar_pasta_all_por_flag_special_use(caplog):
    pastas_pt = [
        ((b"\\HasNoChildren",), b"/", "INBOX"),
        ((b"\\HasChildren", b"\\Noselect"), b"/", "[Gmail]"),
        ((b"\\HasNoChildren", b"\\All"), b"/", "[Gmail]/Todos os e-mails"),
        ((b"\\HasNoChildren", b"\\Sent"), b"/", "[Gmail]/Enviados"),
    ]
    assert iw.encontrar_pasta_all(pastas_pt, "vapor") == "[Gmail]/Todos os e-mails"

    pastas_en = [
        ((b"\\HasNoChildren",), b"/", "INBOX"),
        ((b"\\HasNoChildren", b"\\all"), b"/", "[Gmail]/All Mail"),
    ]
    assert iw.encontrar_pasta_all(pastas_en, "royal") == "[Gmail]/All Mail"

    pastas_sem_all = [((b"\\HasNoChildren",), b"/", "INBOX")]
    with caplog.at_level(logging.WARNING, logger="pix-imap"):
        assert iw.encontrar_pasta_all(pastas_sem_all, "vapor") == "INBOX"
    assert "[vapor]" in caplog.text


def test_remetente_e_nubank():
    assert iw.remetente_e_nubank("Nubank <todomundo@nubank.com.br>") is True
    assert iw.remetente_e_nubank("avisos@email.NUBANK.COM.BR") is True
    assert iw.remetente_e_nubank('"nubank.com.br" <golpe@gmail.com>') is False
    assert iw.remetente_e_nubank("fake@fakenubank.com.br") is False
    assert iw.remetente_e_nubank("fake@nubank.com.br.evil.com") is False
    assert iw.remetente_e_nubank("") is False


class _RespFake:
    def __init__(self, status_code, body="", json_data=None, json_erro=False):
        self.status_code = status_code
        self.text = body
        self._json_data = json_data
        self._json_erro = json_erro

    def json(self):
        if self._json_erro:
            raise ValueError("JSON inválido")
        return self._json_data


class _SessionFake:
    def __init__(self, retorno):
        self.retorno = retorno
        self.chamadas = []

    def post(self, url, **kwargs):
        self.chamadas.append((url, kwargs))
        if isinstance(self.retorno, Exception):
            raise self.retorno
        return self.retorno


def test_enviar_mensagem_headers_status_401_e_erros(caplog):
    conta = iw.ContaIMAP("vapor", "vapor@gmail.com", "senha-super-secreta", "token-super-secreto")

    # 1) 200 ok
    sess = _SessionFake(_RespFake(200, json_data={"status": "ok", "valor": 1000}))
    with caplog.at_level(logging.INFO, logger="pix-imap"):
        st = iw.enviar_mensagem(
            "https://caixa.exemplo.com",
            conta,
            "corpo teste",
            message_id="<m1@x>",
            gmail_id="1736ccf5d7b4d452",
            session=sess,
        )
    assert st == "ok"
    url, kw = sess.chamadas[0]
    assert "ponte=imap-1" in url
    assert "message_id=%3Cm1%40x%3E" in url
    assert "msg=1736ccf5d7b4d452" in url
    assert kw["headers"]["Authorization"] == "Bearer token-super-secreto"
    assert kw["headers"]["Content-Type"] == "text/plain; charset=utf-8"
    assert kw["allow_redirects"] is False
    assert kw["data"] == b"corpo teste"
    assert "[vapor] status=ok" in caplog.text

    # 2) 401 -> erro de config (log alto) sem vazar token
    caplog.clear()
    sess_401 = _SessionFake(_RespFake(401, body='{"erro":"nao autorizado"}'))
    with caplog.at_level(logging.ERROR, logger="pix-imap"):
        assert iw.enviar_mensagem("https://caixa.exemplo.com", conta, "x", session=sess_401) == "erro"
    assert "401" in caplog.text and "[vapor]" in caplog.text
    assert "token-super-secreto" not in caplog.text

    # 3) 502 -> erro para retentar
    sess_502 = _SessionFake(_RespFake(502, body="Bad Gateway"))
    assert iw.enviar_mensagem("https://caixa.exemplo.com", conta, "x", session=sess_502) == "erro"

    # 4) 200 com JSON ilegível -> erro para retentar
    sess_bad_json = _SessionFake(_RespFake(200, body="<html>proxy</html>", json_erro=True))
    assert iw.enviar_mensagem("https://caixa.exemplo.com", conta, "x", session=sess_bad_json) == "erro"

    # 5) Falha de rede -> erro para retentar
    sess_net = _SessionFake(requests.ConnectionError("sem rede"))
    assert iw.enviar_mensagem("https://caixa.exemplo.com", conta, "x", session=sess_net) == "erro"


def test_sincronizar_recentes_usa_body_peek_pula_ja_enviadas_e_retenta_erro():
    conta = iw.ContaIMAP("royal", "royal@gmail.com", "senha", "tok-royal")
    raw_nubank_1 = (
        b"From: Nubank <todomundo@nubank.com.br>\r\n"
        b"Message-ID: <nu-1@sendgrid.net>\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b"<p>Valor Recebido:</p><br>R$ 10,00"
    )
    raw_nubank_2 = (
        b"From: Nubank <todomundo@nubank.com.br>\r\n"
        b"Message-ID: <nu-2@sendgrid.net>\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b"<p>Valor Recebido:</p><br>R$ 20,00"
    )
    raw_spoof = (
        b'From: "nubank.com.br" <atacante@gmail.com>\r\n'
        b"Message-ID: <spoof@gmail.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Texto falso"
    )

    class _ImapFake:
        def __init__(self):
            self.buscas = []
            self.fetches = []
            self.mensagens = {
                10: {b"X-GM-MSGID": 1672749667872724050, b"BODY[]": raw_nubank_1},
                11: {b"X-GM-MSGID": 1672749667872724051, b"BODY[]": raw_spoof},
                12: {b"X-GM-MSGID": 1672749667872724052, b"BODY[]": raw_nubank_2},
            }

        def search(self, criterio):
            self.buscas.append(criterio)
            return [10, 11, 12]

        def fetch(self, uids, campos):
            self.fetches.append((list(uids), list(campos)))
            return {u: self.mensagens[u] for u in uids if u in self.mensagens}

    respostas_http = [
        _RespFake(200, json_data={"status": "ok"}),   # uid 10 -> ok
        _RespFake(502, body="temporario"),            # uid 12 -> erro (deve retentar)
        _RespFake(200, json_data={"status": "ok"}),   # uid 12 na 2a tentativa -> ok
    ]

    class _SessSequencial:
        def __init__(self):
            self.chamadas = []

        def post(self, url, **kwargs):
            self.chamadas.append(url)
            return respostas_http.pop(0)

    imap_fake = _ImapFake()
    sess = _SessSequencial()
    enviadas = {}
    ids_env = {}
    retry = set()
    hoje = date(2026, 12, 19)

    iw.sincronizar_recentes(
        imap_fake, conta, "https://caixa.exemplo.com", 77, enviadas, ids_env, retry,
        http_session=sess, hoje=hoje,
    )

    # Verifica busca dos últimos 2 dias e uso de BODY.PEEK[]
    assert imap_fake.buscas[0] == ["SINCE", hoje - timedelta(days=2), "FROM", "nubank.com.br"]
    assert imap_fake.fetches[0][1] == ["X-GM-MSGID", "BODY.PEEK[]"]
    # Spoof não foi enviado; uid 10 foi marcado enviado; uid 12 ficou pendente de retry
    assert len(sess.chamadas) == 2
    assert (77, 10) in enviadas
    assert (77, 11) in enviadas
    assert (77, 12) not in enviadas
    assert retry == {12}

    # Segunda sincronização (ex.: reconexão): pula uid 10 e 11, reenvia só uid 12
    iw.sincronizar_recentes(
        imap_fake, conta, "https://caixa.exemplo.com", 77, enviadas, ids_env, retry,
        http_session=sess, hoje=hoje,
    )
    assert len(sess.chamadas) == 3
    assert imap_fake.fetches[1][0] == [12]
    assert (77, 12) in enviadas
    assert retry == set()


def test_carregar_env_local_nao_sobrescreve_ambiente(tmp_path, monkeypatch):
    import imap_worker

    arq = tmp_path / ".env"
    arq.write_text(
        "# comentario\nIMAP_TESTE_A=do_arquivo\nIMAP_TESTE_B='com aspas'\nIMAP_TESTE_C=do_arquivo\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("IMAP_TESTE_A", raising=False)
    monkeypatch.delenv("IMAP_TESTE_B", raising=False)
    monkeypatch.setenv("IMAP_TESTE_C", "do_ambiente")

    assert imap_worker.carregar_env_local(str(arq)) == 2
    assert imap_worker.os.environ["IMAP_TESTE_A"] == "do_arquivo"
    assert imap_worker.os.environ["IMAP_TESTE_B"] == "com aspas"
    assert imap_worker.os.environ["IMAP_TESTE_C"] == "do_ambiente"


def test_carregar_env_local_sem_arquivo(tmp_path):
    import imap_worker

    assert imap_worker.carregar_env_local(str(tmp_path / "nao_existe.env")) == 0
