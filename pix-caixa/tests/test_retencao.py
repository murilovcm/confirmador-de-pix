"""Retenção das 2h: apaga só o que passou do prazo, contando pelo ciclo."""

import threading

from conftest import contar, inserir, sp


def _virar_para(relogio, momento):
    relogio.ir(momento)


def test_nao_apaga_o_dia_anterior(app_mod, relogio):
    inserir(app_mod, sp(2026, 12, 10, 15, 0))
    inserir(app_mod, sp(2026, 12, 10, 15, 0), status="suspeito")
    _virar_para(relogio, sp(2026, 12, 11, 2, 0))
    assert app_mod.limpar_historico() is True
    assert contar(app_mod) == 2


def test_apaga_so_o_que_passou_de_retencao_dias(app_mod, relogio, monkeypatch):
    monkeypatch.setenv("RETENCAO_DIAS", "90")
    # Ciclo atual depois da virada: 2026-12-11. Fica de 2026-09-12 em diante.
    velho = inserir(app_mod, sp(2026, 9, 12, 1, 59))   # ciclo 09-11 → sai
    borda = inserir(app_mod, sp(2026, 9, 12, 2, 0))    # ciclo 09-12 → fica
    inserir(app_mod, sp(2026, 12, 10, 12, 0))          # ontem → fica
    _virar_para(relogio, sp(2026, 12, 11, 2, 0))
    assert app_mod.limpar_historico() is True
    assert contar(app_mod) == 2
    assert contar(app_mod, f"id = {velho}") == 0
    assert contar(app_mod, f"id = {borda}") == 1


def test_retencao_zero_guarda_para_sempre(app_mod, relogio, monkeypatch):
    monkeypatch.setenv("RETENCAO_DIAS", "0")
    monkeypatch.setenv("RETENCAO_IGNORADO_DIAS", "0")
    inserir(app_mod, sp(2020, 1, 1, 12, 0))
    inserir(app_mod, sp(2020, 1, 1, 12, 0), status="ignorado")
    _virar_para(relogio, sp(2026, 12, 11, 2, 0))
    app_mod.limpar_historico()
    assert contar(app_mod) == 2


def test_valor_invalido_guarda_para_sempre(app_mod, relogio, monkeypatch):
    monkeypatch.setenv("RETENCAO_DIAS", "9O")
    inserir(app_mod, sp(2020, 1, 1, 12, 0))
    _virar_para(relogio, sp(2026, 12, 11, 2, 0))
    app_mod.limpar_historico()
    assert contar(app_mod, "status = 'ok'") == 1


def test_ignorado_tem_retencao_propria(app_mod, relogio):
    # Padrão: 90 dias pra tudo, 7 pro ignorado. Ciclo atual: 2026-12-11.
    ign_velho = inserir(app_mod, sp(2026, 12, 3, 12, 0), status="ignorado")  # 8 ciclos atrás
    ign_novo = inserir(app_mod, sp(2026, 12, 4, 12, 0), status="ignorado")   # 7 ciclos atrás
    ok_velho = inserir(app_mod, sp(2026, 12, 3, 12, 0), status="ok")
    sus_velho = inserir(app_mod, sp(2026, 12, 3, 12, 0), status="suspeito")
    _virar_para(relogio, sp(2026, 12, 11, 2, 0))
    app_mod.limpar_historico()
    assert contar(app_mod, f"id = {ign_velho}") == 0
    assert contar(app_mod, f"id = {ign_novo}") == 1
    assert contar(app_mod, f"id IN ({ok_velho}, {sus_velho})") == 2


def test_nao_roda_duas_vezes_no_mesmo_ciclo(app_mod, relogio, monkeypatch):
    monkeypatch.setenv("RETENCAO_DIAS", "1")
    _virar_para(relogio, sp(2026, 12, 11, 2, 0))
    assert app_mod.limpar_historico() is True
    # Entra uma linha velha depois da primeira rodada: a segunda chamada no
    # mesmo ciclo não pode tocar nela.
    inserir(app_mod, sp(2026, 1, 1, 12, 0))
    assert app_mod.limpar_historico() is False
    assert contar(app_mod) == 1


def test_dois_workers_ao_mesmo_tempo_so_um_roda(app_mod, relogio, monkeypatch):
    monkeypatch.setenv("RETENCAO_DIAS", "1")
    for _ in range(5):
        inserir(app_mod, sp(2026, 1, 1, 12, 0))
    _virar_para(relogio, sp(2026, 12, 11, 2, 0))

    largada = threading.Barrier(2)
    resultados = []

    def worker():
        largada.wait()
        resultados.append(app_mod.limpar_historico())

    ts = [threading.Thread(target=worker) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(resultados) == [False, True]
    assert contar(app_mod) == 0


def test_deploy_no_meio_do_dia_nao_dispara_retencao(app_mod, relogio, monkeypatch):
    """init_db marca o ciclo corrente como feito; a subida não apaga nada."""
    monkeypatch.setenv("RETENCAO_DIAS", "1")
    inserir(app_mod, sp(2026, 1, 1, 12, 0))
    assert app_mod.limpar_historico() is False
    assert contar(app_mod) == 1


def test_heartbeat_sobrevive(app_mod, client, relogio, monkeypatch):
    monkeypatch.setenv("RETENCAO_DIAS", "1")
    client.post("/ingest/ping", headers={"Authorization": "Bearer tok-vapor"})
    _virar_para(relogio, sp(2027, 6, 1, 2, 0))
    app_mod.limpar_historico()
    import sqlite3
    con = sqlite3.connect(app_mod.DB_PATH)
    assert con.execute("SELECT COUNT(*) FROM heartbeat").fetchone()[0] == 1
    con.close()
