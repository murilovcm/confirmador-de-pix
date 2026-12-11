"""Regressão: ingestão, dedup e /saude continuam como eram."""

from conftest import comprovante, contar, ingerir


def test_ingestao_continua_igual(app_mod, client):
    r = ingerir(client, comprovante("TESTE DA SILVA", "12,34"))
    assert r.status_code == 200
    assert r.get_json() == {"status": "ok", "valor": 1234, "pagador": "TESTE DA SILVA"}
    assert contar(app_mod, "origem = 'murilo-vaporstore'") == 1
    # Token é a loja
    ingerir(client, comprovante("OUTRA PESSOA", "5,00"), token="tok-royal")
    assert contar(app_mod, "origem = 'matheus-royal-podsilha'") == 1
    # Sem token → 401, nada entra
    r = client.post("/ingest/pix", data="teste")
    assert r.status_code == 401
    assert contar(app_mod) == 2


def test_dedup_continua_igual(app_mod, client, relogio):
    from datetime import timedelta
    texto = comprovante()  # o MESMO e-mail, reenviado
    assert ingerir(client, texto).get_json()["status"] == "ok"
    relogio.ir(relogio.agora + timedelta(minutes=3))  # reenvio minutos depois
    assert ingerir(client, texto).get_json() == {"status": "duplicado"}
    # Mesma coisa na outra loja = outro Pix
    assert ingerir(client, texto, token="tok-royal").get_json()["status"] == "ok"
    assert contar(app_mod) == 2


def test_saude_mostra_versao_nova(client, app_mod):
    d = client.get("/saude").get_json()
    assert d["ok"] is True and d["versao"] == app_mod.VERSAO == "reenvio-antigo-1"
