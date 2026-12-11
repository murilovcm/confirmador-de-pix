"""Ciclo da loja (02:00 → 01:59) e o painel comum, que só enxerga o ciclo atual."""

from conftest import comprovante, contar, ingerir, inserir, sp


# --- ciclo ---------------------------------------------------------------

def test_0159_ainda_e_o_dia_anterior(app_mod):
    assert app_mod.ciclo_atual(sp(2026, 12, 8, 1, 59, 59)) == "2026-12-07"


def test_0200_ja_e_o_dia_novo(app_mod):
    assert app_mod.ciclo_atual(sp(2026, 12, 8, 2, 0, 0)) == "2026-12-08"


def test_virada_de_mes_e_de_ano(app_mod):
    assert app_mod.ciclo_atual(sp(2026, 12, 1, 1, 30)) == "2026-11-30"
    assert app_mod.ciclo_atual(sp(2027, 1, 1, 1, 30)) == "2026-12-31"
    assert app_mod.ciclo_atual(sp(2026, 3, 1, 0, 10)) == "2026-02-28"


def test_fuso_de_sao_paulo_mesmo_vindo_em_utc(app_mod):
    from datetime import datetime, timezone
    # 04:30 UTC = 01:30 em São Paulo → ainda é o dia anterior.
    assert app_mod.ciclo_atual(datetime(2026, 12, 8, 4, 30, tzinfo=timezone.utc)) == "2026-12-07"
    # 05:00 UTC = 02:00 em São Paulo → dia novo.
    assert app_mod.ciclo_atual(datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc)) == "2026-12-08"


def test_inicio_e_fim_do_ciclo(app_mod):
    assert app_mod.inicio_ciclo("2026-12-31").isoformat() == "2026-12-31T02:00:00-03:00"
    assert app_mod.fim_ciclo("2026-12-31").isoformat() == "2027-01-01T02:00:00-03:00"


def test_comparacao_como_texto_respeita_microssegundo(app_mod):
    """O banco compara recebido_em como TEXTO. Com e sem microssegundo, a
    borda das 02:00 tem que cair do lado certo."""
    ini = app_mod.inicio_ciclo("2026-12-08").isoformat()
    assert sp(2026, 12, 8, 2, 0, 0).isoformat() >= ini
    assert sp(2026, 12, 8, 2, 0, 0, 1).isoformat() >= ini
    assert sp(2026, 12, 8, 1, 59, 59, 999999).isoformat() < ini


# --- painel --------------------------------------------------------------

def test_painel_zera_as_2h_e_o_pix_continua_no_banco(app_mod, logado, relogio):
    relogio.ir(sp(2026, 12, 8, 1, 59))
    assert ingerir(logado, comprovante()).get_json()["status"] == "ok"
    assert len(logado.get("/api/pix").get_json()["pix"]) == 1

    relogio.ir(sp(2026, 12, 8, 2, 0))
    d = logado.get("/api/pix").get_json()
    assert d["pix"] == [] and d["pendentes"] == 0
    assert contar(app_mod) == 1  # nada foi apagado


def test_painel_mostra_o_que_chegou_depois_da_meia_noite(app_mod, logado, relogio):
    """01:30 de terça ainda é segunda: o Pix das 23h de segunda continua na tela."""
    inserir(app_mod, sp(2026, 12, 7, 23, 0))
    relogio.ir(sp(2026, 12, 8, 1, 30))
    assert len(logado.get("/api/pix").get_json()["pix"]) == 1


def test_painel_mantem_lista_de_permissao(app_mod, logado, relogio):
    for st in ("ok", "sem_valor", "suspeito", "ignorado"):
        inserir(app_mod, sp(2026, 12, 10, 10, 0), status=st)
    st = sorted("ok" if p["parseado"] else "sem_valor" for p in logado.get("/api/pix").get_json()["pix"])
    assert st == ["ok", "sem_valor"]


def test_conferir_pix_do_ciclo_atual(app_mod, logado):
    pid = inserir(app_mod, sp(2026, 12, 10, 10, 0))
    assert logado.post(f"/api/conferir/{pid}").status_code == 200
    assert contar(app_mod, "conferido_em IS NOT NULL") == 1


def test_conferir_pix_de_ciclo_anterior_da_404(app_mod, logado):
    pid = inserir(app_mod, sp(2026, 12, 10, 1, 59))  # ciclo 09/12
    assert logado.post(f"/api/conferir/{pid}").status_code == 404
    assert contar(app_mod, "conferido_em IS NOT NULL") == 0


def test_conferir_suspeito_ou_inexistente_da_404(app_mod, logado):
    pid = inserir(app_mod, sp(2026, 12, 10, 10, 0), status="suspeito")
    assert logado.post(f"/api/conferir/{pid}").status_code == 404
    assert logado.post("/api/conferir/99999").status_code == 404


def test_conferir_exige_login(app_mod, client):
    pid = inserir(app_mod, sp(2026, 12, 10, 10, 0))
    assert client.post(f"/api/conferir/{pid}").status_code == 302
