"""Base dos testes: banco temporário por teste e relógio que a gente manda.

O app.py lê o ambiente e chama init_db() na importação, então o ambiente é
montado ANTES do import. PIX_SEM_LOOP=1 impede a thread das 2h de nascer —
os testes chamam a retenção na mão, com o relógio parado onde querem.
"""

import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

import pytest

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)

_BANCO_IMPORT = os.path.join(tempfile.mkdtemp(prefix="pix-import-"), "import.db")
os.environ.update({
    "DB_PATH": _BANCO_IMPORT,
    "PIX_SEM_LOOP": "1",
    "SECRET_KEY": "segredo-de-teste",
    "PAINEL_SENHA": "senha-painel",
    "SENHA_BRUTOS": "senha-brutos",
    "INGEST_TOKEN": "tok-vapor",
    "INGEST_TOKEN_ROYAL": "tok-royal",
    "N8N_WEBHOOK_URL": "",
    "HORA_LIMPEZA": "2",
})
for _v in ("AGENTE_PIX_TOKEN", "RETENCAO_DIAS", "RETENCAO_IGNORADO_DIAS"):
    os.environ.pop(_v, None)

import app as pixapp  # noqa: E402

TZ = timezone(timedelta(hours=-3))
TOKEN_AGENTE = "tok-agente-de-teste"


def sp(ano, mes, dia, h=0, m=0, s=0, us=0):
    """Um instante no horário de São Paulo."""
    return datetime(ano, mes, dia, h, m, s, us, tzinfo=TZ)


class Relogio:
    def __init__(self, momento):
        self.agora = momento

    def __call__(self):
        return self.agora

    def ir(self, momento):
        self.agora = momento


@pytest.fixture
def relogio(monkeypatch):
    r = Relogio(sp(2026, 12, 10, 15, 0))
    monkeypatch.setattr(pixapp, "relogio", r)
    return r


@pytest.fixture
def app_mod(tmp_path, monkeypatch, relogio):
    monkeypatch.setattr(pixapp, "DB_PATH", str(tmp_path / "pix.db"))
    for v in ("AGENTE_PIX_TOKEN", "RETENCAO_DIAS", "RETENCAO_IGNORADO_DIAS"):
        monkeypatch.delenv(v, raising=False)
    pixapp.app.config["TESTING"] = True
    pixapp.init_db()
    return pixapp


@pytest.fixture
def client(app_mod):
    return app_mod.app.test_client()


@pytest.fixture
def logado(client):
    r = client.post("/login", data={"senha": "senha-painel"})
    assert r.status_code == 302
    return client


@pytest.fixture
def dono(logado):
    """Sessão do painel com o /brutos destravado."""
    r = logado.post("/brutos", data={"senha": "senha-brutos"})
    assert r.status_code == 302
    return logado


_MES = ["JAN", "FEV", "MAR", "ABR", "MAI", "JUN", "JUL", "AGO", "SET", "OUT", "NOV", "DEZ"]


def carimbo(momento):
    """O carimbo que o Nubank põe no e-mail ("05 AGO às 18:51")."""
    return f"{momento.day:02d} {_MES[momento.month - 1]} às {momento:%H:%M}"


def comprovante(nome="ANA SOUZA", valor="12,34", quando=None):
    # Sem `quando`, o e-mail é de AGORA (no relógio do teste): um carimbo fixo
    # viraria comprovante velho assim que o relógio andasse — ver e_reenvio_antigo.
    if quando is None:
        quando = carimbo(pixapp.relogio())
    return (
        f"Você recebeu um Pix de {nome} e o valor já está disponível na sua "
        f"conta do Nubank.\nValor Recebido:\nR$ {valor}\n{quando}"
    )


def ingerir(client, texto, token="tok-vapor", **params):
    return client.post(
        "/ingest/pix",
        query_string=params or None,
        data=texto.encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "text/plain"},
    )


def inserir(app_mod, recebido_em, status="ok", valor=1000, pagador="FULANO",
            origem="murilo-vaporstore", texto="texto", conferido_em=None):
    """Grava uma linha direto no banco, com o recebido_em que o teste quiser."""
    import sqlite3
    con = sqlite3.connect(app_mod.DB_PATH)
    cur = con.execute(
        """INSERT INTO pix (valor_centavos, pagador, texto_bruto, status,
                            dedup_hash, recebido_em, origem, conferido_em)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (valor, pagador, texto, status, os.urandom(16).hex(),
         recebido_em.isoformat() if hasattr(recebido_em, "isoformat") else recebido_em,
         origem, conferido_em),
    )
    con.commit()
    novo = cur.lastrowid
    con.close()
    return novo


def contar(app_mod, where="1=1"):
    import sqlite3
    con = sqlite3.connect(app_mod.DB_PATH)
    n = con.execute(f"SELECT COUNT(*) FROM pix WHERE {where}").fetchone()[0]
    con.close()
    return n
