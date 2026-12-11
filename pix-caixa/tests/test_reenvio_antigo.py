"""O bug da manhã: a conversa do Gmail reenvia os comprovantes de ontem.

O Gmail agrupa os e-mails do Nubank numa conversa; o primeiro Pix do dia tira
a conversa da etiqueta e a ponte reenvia tudo, inclusive os de ontem. Eles não
podem voltar pro painel como Pix novo.
"""

from datetime import timedelta

from conftest import carimbo, comprovante, contar, ingerir, inserir, sp


def _painel(logado):
    return logado.get("/api/pix").get_json()["pix"]


def test_reenvio_de_ontem_sem_linha_original_nao_aparece(app_mod, logado, relogio):
    # O cenário do print: banco sem a linha de ontem (era apagado às 2h),
    # conversa reenviada às 09:21.
    relogio.ir(sp(2026, 12, 11, 9, 21))
    velhos = [("DANIELLE BRENA", "216,00", sp(2026, 12, 10, 18, 5)),
              ("BRUNO CASSIO", "128,00", sp(2026, 12, 10, 21, 40))]
    for nome, valor, quando in velhos:
        r = ingerir(logado, comprovante(nome, valor, carimbo(quando)))
        # A ponte precisa ouvir "duplicado" pra etiquetar como caixa-enviado.
        assert r.get_json()["status"] == "duplicado"

    novo = ingerir(logado, comprovante("MARCOS GABRIEL", "130,00"))
    assert novo.get_json()["status"] == "ok"

    pix = _painel(logado)
    assert [p["pagador"] for p in pix] == ["MARCOS GABRIEL"]
    assert contar(app_mod, "status = 'antigo'") == 2  # gravado, não apagado

    # Reenviar de novo continua "duplicado" (não vai pra caixa-revisar).
    r = ingerir(logado, comprovante(*velhos[0][:2], carimbo(velhos[0][2])))
    assert r.get_json() == {"status": "duplicado", "antigo": True}
    assert contar(app_mod) == 3


def test_reenvio_com_linha_original_continua_duplicado(app_mod, logado, relogio):
    relogio.ir(sp(2026, 12, 10, 18, 5))
    assert ingerir(logado, comprovante("ANA", "10,00")).get_json()["status"] == "ok"
    texto = comprovante("ANA", "10,00")
    relogio.ir(sp(2026, 12, 11, 9, 21))
    assert ingerir(logado, texto).get_json() == {"status": "duplicado"}
    assert contar(app_mod) == 1
    assert _painel(logado) == []


def test_pix_da_madrugada_que_chega_atrasado_aparece(app_mod, logado, relogio):
    # 01:58 é do ciclo de ontem, mas chegou às 02:03: é dinheiro não conferido.
    relogio.ir(sp(2026, 12, 11, 2, 3))
    texto = comprovante("CLIENTE TARDE", "50,00", carimbo(sp(2026, 12, 11, 1, 58)))
    assert ingerir(logado, texto).get_json()["status"] == "ok"
    assert [p["pagador"] for p in _painel(logado)] == ["CLIENTE TARDE"]


def test_mesmo_dia_com_atraso_grande_aparece(app_mod, logado, relogio):
    # Ponte parada a manhã inteira: o Pix é de hoje, então entra.
    relogio.ir(sp(2026, 12, 11, 14, 0))
    texto = comprovante("CLIENTE", "20,00", carimbo(sp(2026, 12, 11, 9, 0)))
    assert ingerir(logado, texto).get_json()["status"] == "ok"


def test_virada_de_ano(app_mod):
    chegada = sp(2027, 1, 1, 10, 0)
    assert app_mod.data_do_email("31 DEZ às 20:00", chegada) == sp(2026, 12, 31, 20, 0)
    assert app_mod.e_reenvio_antigo("31 DEZ às 20:00", chegada)
    assert app_mod.data_do_email("sem carimbo", chegada) is None
    assert not app_mod.e_reenvio_antigo(None, chegada)


def test_reenvio_antigo_fora_dos_totais_e_da_api(app_mod, dono, relogio):
    relogio.ir(sp(2026, 12, 11, 9, 21))
    ingerir(dono, comprovante("VELHO", "999,00", carimbo(sp(2026, 12, 10, 20, 0))))
    ingerir(dono, comprovante("NOVO", "1,00"))
    dono.post("/brutos", data={"senha": "senha-brutos"})  # o desbloqueio expira
    pagina = dono.get("/brutos?dia=2026-12-11").get_data(as_text=True)
    assert "VELHO" not in pagina and "999,00" not in pagina
    assert "NOVO" in pagina


def test_reclassifica_o_que_ja_entrou(app_mod, relogio):
    import sqlite3
    # Linhas gravadas pelo bug: e-mail de ontem, recebido_em hoje de manhã.
    bug = inserir(app_mod, sp(2026, 12, 11, 9, 21), pagador="BUG",
                  texto=comprovante("BUG", "216,00", carimbo(sp(2026, 12, 10, 18, 5))))
    certo = inserir(app_mod, sp(2026, 12, 10, 18, 6), pagador="CERTO",
                    texto=comprovante("CERTO", "216,00", carimbo(sp(2026, 12, 10, 18, 5))))
    madrugada = inserir(app_mod, sp(2026, 12, 11, 2, 3), pagador="MADRUGADA",
                        texto=comprovante("M", "5,00", carimbo(sp(2026, 12, 11, 1, 58))))

    con = sqlite3.connect(app_mod.DB_PATH)
    con.execute("DELETE FROM manutencao WHERE chave = 'reclassifica_antigo_1'")
    con.commit()
    assert app_mod.reclassificar_reenvios_antigos(con) == 1
    # Só uma vez por banco.
    assert app_mod.reclassificar_reenvios_antigos(con) == 0
    status = dict(con.execute("SELECT id, status FROM pix"))
    con.close()
    assert status == {bug: "antigo", certo: "ok", madrugada: "ok"}
