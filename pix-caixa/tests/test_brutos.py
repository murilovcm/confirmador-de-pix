"""/brutos: histórico do dono, atrás das duas senhas."""

from conftest import inserir, sp


def test_sem_login_redireciona(client):
    assert client.get("/brutos").status_code == 302
    assert client.get("/brutos/csv").status_code == 302


def test_logado_sem_segunda_senha_pede_senha(app_mod, logado):
    inserir(app_mod, sp(2026, 12, 9, 15, 0), pagador="SEGREDO DO DIA")
    r = logado.get("/brutos")
    html = r.get_data(as_text=True)
    assert "Desbloquear" in html and "SEGREDO DO DIA" not in html
    # CSV também fica trancado.
    r = logado.get("/brutos/csv?dia=2026-12-09")
    assert r.status_code == 302 and "SEGREDO" not in r.get_data(as_text=True)


def test_senha_errada_nao_libera(logado):
    r = logado.post("/brutos", data={"senha": "chute"})
    assert "Senha incorreta" in r.get_data(as_text=True)


def test_desbloqueio_expira_em_15_min(app_mod, dono, relogio):
    from datetime import timedelta
    relogio.ir(relogio.agora + timedelta(minutes=16))
    assert "Desbloquear" in dono.get("/brutos").get_data(as_text=True)


def test_padrao_e_o_ciclo_que_acabou_de_fechar(app_mod, dono):
    # Relógio: 10/12 15:00 → ciclo fechado mais recente é 09/12.
    inserir(app_mod, sp(2026, 12, 9, 23, 0), pagador="ONTEM")
    inserir(app_mod, sp(2026, 12, 10, 1, 30), pagador="MADRUGADA")  # ainda 09/12
    inserir(app_mod, sp(2026, 12, 10, 12, 0), pagador="HOJE")
    html = dono.get("/brutos").get_data(as_text=True)
    assert "ONTEM" in html and "MADRUGADA" in html and "HOJE" not in html
    assert 'value="2026-12-09"' in html


def test_dia_escolhido_totais_por_loja(app_mod, dono):
    inserir(app_mod, sp(2026, 12, 5, 10, 0), valor=12500, origem="murilo-vaporstore")
    inserir(app_mod, sp(2026, 12, 5, 11, 0), valor=100000, origem="murilo-vaporstore",
            conferido_em=sp(2026, 12, 5, 11, 2).isoformat())
    inserir(app_mod, sp(2026, 12, 5, 12, 0), valor=5050, origem="matheus-royal-podsilha")
    inserir(app_mod, sp(2026, 12, 5, 13, 0), valor=None, status="sem_valor",
            origem="matheus-royal-podsilha")
    inserir(app_mod, sp(2026, 12, 5, 14, 0), status="suspeito")
    inserir(app_mod, sp(2026, 12, 5, 14, 0), status="suspeito")
    inserir(app_mod, sp(2026, 12, 5, 14, 0), status="ignorado")
    inserir(app_mod, sp(2026, 12, 6, 14, 0), valor=99999)  # outro dia

    html = dono.get("/brutos?dia=2026-12-05").get_data(as_text=True)
    assert "R$ 1.175,50" in html     # geral: 125 + 1000 + 50,50
    assert "R$ 1.125,00" in html     # Vapor
    assert "R$ 50,50" in html        # Royal
    assert "1 sem valor lido" in html
    assert "2 suspeitos" in html
    assert "999,99" not in html
    # 4 Pix na lista (ok + sem_valor), 3 sem conferir
    assert html.count("não conferido") == 3
    assert "05/12 11:02" in html


def test_setas_e_ultimo_dia(app_mod, dono):
    html = dono.get("/brutos?dia=2026-12-10").get_data(as_text=True)
    assert "Ciclo em andamento" in html
    assert 'href="/brutos?aba=dia&dia=2026-12-09"' in html
    assert "2026-12-11" not in html  # não oferece o futuro
    # Data futura ou lixo não quebra
    assert dono.get("/brutos?dia=2030-01-01").status_code == 200
    assert dono.get("/brutos?dia=lixo").status_code == 200


def test_csv_excel_brasileiro(app_mod, dono):
    inserir(app_mod, sp(2026, 12, 5, 10, 7), valor=12500, pagador="João Ação",
            origem="matheus-royal-podsilha")
    inserir(app_mod, sp(2026, 12, 5, 11, 0), status="suspeito", pagador="NAO VAI")
    r = dono.get("/brutos/csv?dia=2026-12-05")
    assert r.status_code == 200
    assert r.mimetype == "text/csv"
    assert 'filename="pix-2026-12-05.csv"' in r.headers["Content-Disposition"]
    corpo = r.data.decode("utf-8")
    assert corpo.startswith("﻿")
    linhas = corpo.lstrip("﻿").strip().split("\r\n")
    assert linhas[0] == "ciclo;data;hora;loja;valor;pagador;status;conferido_em"
    assert linhas[1] == "2026-12-05;05/12/2026;10:07;Royal / Pods Ilha;125,00;João Ação;ok;"
    assert len(linhas) == 2  # suspeito não entra


def test_csv_neutraliza_formula(app_mod, dono):
    inserir(app_mod, sp(2026, 12, 5, 10, 0), pagador='=HYPERLINK("http://x")')
    corpo = dono.get("/brutos/csv?dia=2026-12-05").data.decode("utf-8")
    assert ';"\'=HYPERLINK' in corpo      # célula começa com apóstrofo
    assert ";=HYPERLINK" not in corpo and ';"=HYPERLINK' not in corpo


def test_escape_de_texto_malicioso(app_mod, dono):
    inserir(app_mod, sp(2026, 12, 9, 10, 0), pagador="<script>alert(1)</script>")
    inserir(app_mod, sp(2026, 12, 10, 10, 0), status="suspeito",
            texto="<img src=x onerror=alert(2)>")
    html = dono.get("/brutos?dia=2026-12-09").get_data(as_text=True)
    assert "<script>alert(1)" not in html and "&lt;script&gt;alert(1)" in html
    html = dono.get("/brutos?aba=naorec").get_data(as_text=True)
    assert "<img src=x" not in html and "&lt;img src=x onerror=alert(2)&gt;" in html
    # escapado uma vez só, não duas
    assert "&amp;lt;img" not in html


def test_nao_reconhecidos_igual_a_antes(app_mod, dono):
    inserir(app_mod, sp(2026, 12, 3, 10, 0), status="suspeito", texto="TEXTO SUSPEITO VELHO")
    inserir(app_mod, sp(2026, 12, 10, 10, 0), status="sem_valor", texto="TEXTO SEM VALOR")
    inserir(app_mod, sp(2026, 12, 10, 10, 0), status="ignorado", origem="matheus-royal-podsilha")
    inserir(app_mod, sp(2026, 12, 8, 10, 0), status="ignorado")
    inserir(app_mod, sp(2026, 12, 10, 10, 0), status="ok", texto="TEXTO DE PIX OK")
    html = dono.get("/brutos?aba=naorec").get_data(as_text=True)
    assert "TEXTO SUSPEITO VELHO" in html and "TEXTO SEM VALOR" in html
    assert "TEXTO DE PIX OK" not in html
    assert "ciclo 2026-12-03" in html
    # contagem do ruído: do ciclo atual, por loja, e o total guardado
    assert "hoje (ciclo 2026-12-10): 1 em Royal / Pods Ilha" in html
    assert "2 nos últimos 7 dias" in html


def test_aba_testar_api(app_mod, dono, monkeypatch):
    html = dono.get("/brutos?aba=api").get_data(as_text=True)
    assert "A API está desligada" in html
    monkeypatch.setenv("AGENTE_PIX_TOKEN", "qualquer")
    html = dono.get("/brutos?aba=api").get_data(as_text=True)
    assert "A API está desligada" not in html
    assert "localStorage" not in html
