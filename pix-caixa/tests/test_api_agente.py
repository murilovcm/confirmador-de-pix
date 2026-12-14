"""API dos agentes: somente leitura, token próprio, por ciclo."""

import pytest

from conftest import TOKEN_AGENTE, comprovante, contar, ingerir, inserir, sp


@pytest.fixture
def api(client, monkeypatch):
    monkeypatch.setenv("AGENTE_PIX_TOKEN", TOKEN_AGENTE)

    def get(qs="", token=TOKEN_AGENTE):
        h = {"Authorization": f"Bearer {token}"} if token is not None else {}
        return client.get("/api/agente/pix" + qs, headers=h)
    return get


# --- portas --------------------------------------------------------------

def test_sem_token_configurado_da_404(client):
    r = client.get("/api/agente/pix", headers={"Authorization": f"Bearer {TOKEN_AGENTE}"})
    assert r.status_code == 404


def test_token_errado_da_401_sem_motivo(api):
    r = api(token="errado")
    assert r.status_code == 401 and r.get_json() == {"erro": "nao autorizado"}
    assert api(token=None).status_code == 401
    assert api(token="tókén-com-acento").status_code == 401  # não vira 500


def test_header_customizado_nao_serve(client, monkeypatch):
    monkeypatch.setenv("AGENTE_PIX_TOKEN", TOKEN_AGENTE)
    r = client.get("/api/agente/pix", headers={"X-Ingest-Token": TOKEN_AGENTE})
    assert r.status_code == 401


def test_token_de_ponte_na_api_da_401(api):
    assert api(token="tok-vapor").status_code == 401
    assert api(token="tok-royal").status_code == 401


def test_token_de_agente_no_ingest_da_401(app_mod, api, client):
    assert ingerir(client, comprovante(), token=TOKEN_AGENTE).status_code == 401
    r = client.post("/ingest/ping", headers={"Authorization": f"Bearer {TOKEN_AGENTE}"})
    assert r.status_code == 401
    assert contar(app_mod) == 0


def test_token_de_agente_nao_abre_painel_nem_conferir(app_mod, api, client):
    pid = inserir(app_mod, sp(2026, 12, 10, 10, 0))
    h = {"Authorization": f"Bearer {TOKEN_AGENTE}"}
    assert client.get("/api/pix", headers=h).status_code == 302
    assert client.post(f"/api/conferir/{pid}", headers=h).status_code == 302
    assert client.get("/brutos", headers=h).status_code == 302
    assert contar(app_mod, "conferido_em IS NOT NULL") == 0


def test_token_igual_ao_de_ponte_desliga_a_api(client, monkeypatch):
    monkeypatch.setenv("AGENTE_PIX_TOKEN", "tok-vapor")
    r = client.get("/api/agente/pix", headers={"Authorization": "Bearer tok-vapor"})
    assert r.status_code == 404


# --- período -------------------------------------------------------------

def test_sem_dia_e_o_ultimo_ciclo_fechado(app_mod, api):
    # relógio: 10/12 15:00 → último fechado = 09/12
    inserir(app_mod, sp(2026, 12, 9, 2, 0), pagador="PRIMEIRO")
    inserir(app_mod, sp(2026, 12, 10, 1, 59), pagador="ULTIMO")
    inserir(app_mod, sp(2026, 12, 10, 2, 0), pagador="HOJE")
    inserir(app_mod, sp(2026, 12, 9, 1, 59), pagador="ANTEONTEM")
    d = api().get_json()
    assert d["dia"] == "2026-12-09" and d["fechado"] is True
    assert [p["pagador"] for p in d["pix"]] == ["PRIMEIRO", "ULTIMO"]
    assert all(p["ciclo"] == "2026-12-09" for p in d["pix"])


def test_ciclo_aberto_vem_com_fechado_false(app_mod, api):
    inserir(app_mod, sp(2026, 12, 10, 10, 0))
    d = api("?dia=2026-12-10").get_json()
    assert d["fechado"] is False
    assert d["totais"]["por_ciclo"] == [d["totais"]["por_ciclo"][0]]
    assert d["totais"]["por_ciclo"][0]["fechado"] is False


def test_futuro_da_400(api):
    assert api("?dia=2026-12-11").status_code == 400
    assert api("?de=2026-12-01&ate=2026-12-11").status_code == 400


def test_datas_invalidas_dao_400(api):
    assert api("?dia=10/12/2026").status_code == 400
    assert api("?de=2026-12-01").status_code == 400
    assert api("?de=2026-12-05&ate=2026-12-01").status_code == 400
    assert api("?dia=2026-12-01&de=2026-12-01&ate=2026-12-02").status_code == 400


def test_intervalo_ate_31_ciclos(app_mod, api):
    assert api("?de=2026-11-10&ate=2026-12-10").status_code == 200   # 31
    assert api("?de=2026-11-09&ate=2026-12-10").status_code == 400   # 32


def test_intervalo_marca_fechado_em_cada_ciclo(app_mod, api):
    inserir(app_mod, sp(2026, 12, 8, 10, 0), valor=1000)
    inserir(app_mod, sp(2026, 12, 10, 10, 0), valor=2000)
    d = api("?de=2026-12-08&ate=2026-12-10").get_json()
    assert d["de"] == "2026-12-08" and d["ate"] == "2026-12-10"
    assert "dia" not in d
    assert d["fechado"] is False
    pc = {c["ciclo"]: c for c in d["totais"]["por_ciclo"]}
    assert list(pc) == ["2026-12-08", "2026-12-09", "2026-12-10"]
    assert [pc[c]["fechado"] for c in pc] == [True, True, False]
    assert pc["2026-12-09"]["quantidade"] == 0
    assert pc["2026-12-10"]["soma_centavos"] == 2000
    assert pc["2026-12-08"]["por_origem"]["murilo-vaporstore"]["quantidade"] == 1


# --- status --------------------------------------------------------------

def test_status_padrao_e_ok_sem_valor(app_mod, api):
    for st in ("ok", "sem_valor", "suspeito", "ignorado"):
        inserir(app_mod, sp(2026, 12, 9, 10, 0), status=st, valor=None if st != "ok" else 100)
    assert sorted(p["status"] for p in api().get_json()["pix"]) == ["ok", "sem_valor"]


def test_status_suspeito_aceito_ignorado_nao(app_mod, api):
    inserir(app_mod, sp(2026, 12, 9, 10, 0), status="suspeito", valor=None)
    inserir(app_mod, sp(2026, 12, 9, 10, 0), status="ok")
    d = api("?status=suspeito").get_json()
    assert [p["status"] for p in d["pix"]] == ["suspeito"]
    assert len(api("?status=ok,sem_valor,suspeito").get_json()["pix"]) == 2
    assert api("?status=ignorado").status_code == 400
    assert api("?status=ok,qualquer").status_code == 400


# --- conteúdo ------------------------------------------------------------

def test_campos_e_nada_de_texto_bruto(app_mod, api):
    inserir(app_mod, sp(2026, 12, 9, 15, 41), valor=125000, pagador="ANA",
            origem="matheus-royal-podsilha", texto="SEGREDO DO EMAIL",
            conferido_em=sp(2026, 12, 9, 15, 42).isoformat())
    r = api()
    assert "SEGREDO DO EMAIL" not in r.get_data(as_text=True)
    assert "dedup_hash" not in r.get_data(as_text=True)
    p = r.get_json()["pix"][0]
    assert set(p) == {"id", "ciclo", "recebido_em", "hora", "valor_centavos", "valor",
                      "pagador", "status", "origem", "origem_nome", "conferido_em"}
    assert p["recebido_em"] == "2026-12-09T15:41:00-03:00"
    assert p["hora"] == "15:41"
    assert p["valor_centavos"] == 125000 and p["valor"] == "1.250,00"
    assert p["origem"] == "matheus-royal-podsilha" and p["origem_nome"] == "Royal / Pods Ilha"
    assert p["conferido_em"] == "2026-12-09T15:42:00-03:00"


def test_totais_por_origem_e_geral(app_mod, api):
    inserir(app_mod, sp(2026, 12, 9, 10, 0), valor=12500, origem="murilo-vaporstore")
    inserir(app_mod, sp(2026, 12, 9, 11, 0), valor=5050, origem="matheus-royal-podsilha")
    inserir(app_mod, sp(2026, 12, 9, 12, 0), valor=None, status="sem_valor",
            origem="matheus-royal-podsilha")
    d = api().get_json()
    t = d["totais"]
    assert t["geral"] == {"quantidade": 3, "soma_centavos": 17550, "sem_valor": 1, "soma": "175,50"}
    assert t["por_origem"]["murilo-vaporstore"]["soma_centavos"] == 12500
    assert t["por_origem"]["matheus-royal-podsilha"]["quantidade"] == 2
    assert t["por_origem"]["matheus-royal-podsilha"]["sem_valor"] == 1
    assert d["gerado_em"].endswith("-03:00")


def test_ordem_por_recebido_em(app_mod, api):
    inserir(app_mod, sp(2026, 12, 9, 18, 0), pagador="C")
    inserir(app_mod, sp(2026, 12, 9, 3, 0), pagador="A")
    inserir(app_mod, sp(2026, 12, 9, 12, 0), pagador="B")
    assert [p["pagador"] for p in api().get_json()["pix"]] == ["A", "B", "C"]


def test_mais_de_2000_linhas_da_400(app_mod, api, monkeypatch):
    monkeypatch.setattr(app_mod, "AGENTE_MAX_LINHAS", 2)
    for _ in range(3):
        inserir(app_mod, sp(2026, 12, 9, 10, 0))
    r = api()
    assert r.status_code == 400 and "intervalo menor" in r.get_json()["erro"]


def test_log_nao_tem_token(app_mod, api, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="pix-caixa")
    inserir(app_mod, sp(2026, 12, 9, 10, 0))
    api()
    api(token="errado-xyz")
    texto = caplog.text
    assert "api agente | 200 | /api/agente/pix | 2026-12-09" in texto
    assert "1 linhas" in texto
    assert TOKEN_AGENTE not in texto and "errado-xyz" not in texto


def test_contrato_inalterado_com_id_externo_e_dois_pix_mesmo_minuto(app_mod, api, client, relogio):
    """Compatibilidade 100% com o contrato ocultar-2h-1: id_externo nunca vaza,
    campos permanecem idênticos e dois Pix iguais no mesmo minuto vêm como 2 linhas."""
    relogio.ir(sp(2026, 12, 9, 14, 30))
    texto = comprovante("CARLOS PEREIRA", "50,00")
    assert ingerir(client, texto, msg="gm-1", message_id="<m1@sendgrid.net>").get_json()["status"] == "ok"
    assert ingerir(client, texto, msg="gm-2", message_id="<m2@sendgrid.net>").get_json()["status"] == "ok"

    relogio.ir(sp(2026, 12, 10, 15, 0))
    r = api()
    assert r.status_code == 200
    bruto_json = r.get_data(as_text=True)
    assert "id_externo" not in bruto_json
    assert "m1@sendgrid.net" not in bruto_json
    assert "gm-1" not in bruto_json

    d = r.get_json()
    assert set(d) == {"dia", "fechado", "status", "gerado_em", "pix", "totais"}
    assert len(d["pix"]) == 2
    assert d["pix"][0]["id"] != d["pix"][1]["id"]
    for p in d["pix"]:
        assert set(p) == {
            "id", "ciclo", "recebido_em", "hora", "valor_centavos", "valor",
            "pagador", "status", "origem", "origem_nome", "conferido_em",
        }
        assert p["valor_centavos"] == 5000 and p["valor"] == "50,00"
        assert p["pagador"] == "CARLOS PEREIRA"
    assert d["totais"]["geral"] == {
        "quantidade": 2, "soma_centavos": 10000, "sem_valor": 0, "soma": "100,00",
    }
