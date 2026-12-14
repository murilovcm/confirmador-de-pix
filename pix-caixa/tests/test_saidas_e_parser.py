"""Parser de entrada, triagem de saídas (Valor Enviado) e reprocessamento seguro.

Amostras sanitizadas baseadas nos e-mails reais da Vapor Store de 11-13/12/2026
(#4036, #4039, #4045, #4068, #4098, #4134-#4136), onde transferências ENVIADAS
caíam como `suspeito` por também trazerem o cartão `R$ XX,XX / DD MMM às HH:MM`.
"""

import sqlite3

from conftest import TOKEN_AGENTE, contar, ingerir, inserir, sp


# --- Amostras sanitizadas ------------------------------------------------

SAIDA_CONTA_EXTERNA = """Transferência realizada com sucesso
O valor já foi enviado para a conta destino.
 \u200c \u200c \u200c \u200c
[image: Nubank]

Transferência realizada com sucesso
*Olá, Titular.*

Sua transferência para Cliente Destino Exemplo foi concluída com
sucesso.
*Valor Enviado:*
R$ 127,00
11 DEZ às 11:23
*Costuma fazer sempre essa transferência?*

Conte com o Assistente de Pagamentos: você pode agendar o Pix, definindo o
valor e recorrência e, assim, ele é feito automaticamente na data escolhida.

Simplifique sua vida com o Nubank.
awyt8iyj8it4e3egni7ji3ttfgasby
Abraços,
Equipe Nubank
Faça parte da NuCommunity
<https://url2333.nubank.com.br/ls/click?upn=u001.exemploE18236120202612111123abc12345678>
"""

SAIDA_OUTRA_CONTA_NUBANK = """Transferência realizada para outra conta do Nubank
Deu tudo certo com a sua transferência
 \u200c \u200c \u200c \u200c
[image: Nubank]

Transferência realizada para outra conta do Nubank
*Olá, Titular.*

A transferência para Destinatario Nubank Exemplo, também cliente do
Nubank, foi realizada com sucesso.
*Valor Enviado:*
R$ 675,00
11 DEZ às 13:19
*Costuma fazer sempre essa transferência?*

Conte com o Assistente de Pagamentos: você pode agendar o Pix, definindo o
valor e recorrência e, assim, ele é feito automaticamente na data escolhida.

Simplifique sua vida com o Nubank.
awyt8iyj8it4e3egni7ji3ttfgasby
Abraços,
Equipe Nubank
"""

ENTRADA_PIX_ANTIGO = """Pix recebido com sucesso.
Olá, Titular.
Você recebeu um Pix de JOAO TESTE DA SILVA e o valor já está disponível na sua conta do Nubank.
Valor Recebido:
R$ 45,50
11 DEZ às 14:10
"""

ENTRADA_PIX_NEGRITO = """Pix recebido com sucesso.
*Olá, Titular.*
Você recebeu um Pix de MARIA CLARA SANTOS e o valor já está disponível
na sua conta do Nubank.
*Valor Recebido:*
R$ 157,99
11 DEZ às 17:31
"""

ENTRADA_TRANSFERENCIA_ANTIGA = """O valor recebido já está disponível na sua conta.
Olá, Titular.
Você recebeu uma transferência de Sabrina Exemplo Silva e o valor já tá
na sua conta do Nubank.
Valor recebido:
R$ 0,17
11 DEZ às 19:28
"""

ENTRADA_TRANSFERENCIA_NEGRITO = """O valor recebido já está disponível na sua conta.
*Olá, Titular.*
Você recebeu uma transferência de Lucas Almeida Costa e o valor já tá
na sua conta do Nubank.
*Valor recebido:*
R$ 1.250,50
11 DEZ às 20:05
"""


# --- Triagem de saídas ---------------------------------------------------

def test_saidas_nubank_viram_ignorado_e_nunca_suspeito_nem_ok(app_mod):
    for amostra in (SAIDA_CONTA_EXTERNA, SAIDA_OUTRA_CONTA_NUBANK):
        assert app_mod.e_nubank(amostra) is False
        assert app_mod.e_saida_nubank(amostra) is True
        assert app_mod.parse(amostra) == (None, None, "ignorado", None)
        # Código fixo de template e URL de tracking nunca são ID de transação.
        assert app_mod.extrair_id_transacao(amostra) is None


def test_saidas_nao_aparecem_no_painel_brutos_nem_api_agente(app_mod, dono, monkeypatch, relogio):
    relogio.ir(sp(2026, 12, 11, 14, 0))
    monkeypatch.setenv("AGENTE_PIX_TOKEN", TOKEN_AGENTE)

    r1 = ingerir(dono, SAIDA_CONTA_EXTERNA, msg="gm-s1", message_id="<s1@sendgrid.net>")
    r2 = ingerir(dono, SAIDA_OUTRA_CONTA_NUBANK, msg="gm-s2", message_id="<s2@sendgrid.net>")
    assert r1.get_json()["status"] == "ignorado"
    assert r2.get_json()["status"] == "ignorado"

    # Texto bruto de saída não é guardado (privacidade).
    con = sqlite3.connect(app_mod.DB_PATH)
    textos = [row[0] for row in con.execute("SELECT texto_bruto FROM pix")]
    con.close()
    assert textos == [app_mod.TEXTO_NAO_GUARDADO, app_mod.TEXTO_NAO_GUARDADO]

    # Fora do painel comum.
    assert dono.get("/api/pix").get_json()["pix"] == []

    # Fora de /brutos?aba=naorec (nada pendente).
    dono.post("/brutos", data={"senha": "senha-brutos"})  # o desbloqueio expira ao avançar o relógio
    html = dono.get("/brutos?aba=naorec").get_data(as_text=True)
    assert "Nada pendente." in html
    assert "Cliente Destino Exemplo" not in html
    assert "Destinatario Nubank Exemplo" not in html

    # Fora da API dos agentes mesmo pedindo status=ok,sem_valor,suspeito.
    resp = dono.get(
        "/api/agente/pix?dia=2026-12-11&status=ok,sem_valor,suspeito",
        headers={"Authorization": f"Bearer {TOKEN_AGENTE}"},
    )
    assert resp.status_code == 200
    assert resp.get_json()["pix"] == []


# --- Formatos antigos e novos de recebimento continuam funcionando -------

def test_formatos_recebimento_antigos_e_novos_continuam_lendo(app_mod):
    assert app_mod.parse(ENTRADA_PIX_ANTIGO) == (4550, "JOAO TESTE DA SILVA", "ok", "11 DEZ às 14:10")
    assert app_mod.parse(ENTRADA_PIX_NEGRITO) == (15799, "MARIA CLARA SANTOS", "ok", "11 DEZ às 17:31")
    assert app_mod.parse(ENTRADA_TRANSFERENCIA_ANTIGA) == (17, "Sabrina Exemplo Silva", "ok", "11 DEZ às 19:28")
    assert app_mod.parse(ENTRADA_TRANSFERENCIA_NEGRITO) == (125050, "Lucas Almeida Costa", "ok", "11 DEZ às 20:05")


def test_guarda_de_seguranca_recebimento_quebrado_continua_suspeito(app_mod):
    # Se um dia um comprovante de ENTRADA mudar o rótulo para "Valor enviado",
    # o marcador de abertura impede de ser engolido como saída.
    entrada_rotulo_trocado = (
        "Você recebeu um Pix de JOAO SILVA e o valor já está disponível.\n"
        "Transferência realizada\n*Valor enviado:*\nR$ 50,00\n11 DEZ às 15:00"
    )
    assert app_mod.e_saida_nubank(entrada_rotulo_trocado) is False
    assert app_mod.parse(entrada_rotulo_trocado) == (None, None, "suspeito", None)

    # Comprovante com rótulo "Valor recebido" sem frase de abertura → suspeito.
    entrada_sem_abertura = (
        "Transferência realizada\n*Valor recebido:*\nR$ 50,00\n11 DEZ às 15:00"
    )
    assert app_mod.e_saida_nubank(entrada_sem_abertura) is False
    assert app_mod.parse(entrada_sem_abertura) == (None, None, "suspeito", None)

    # Formato totalmente reescrito mas com cartão R$ + hora (sem Valor Enviado) → suspeito.
    formato_desconhecido = "Dinheiro novo na conta!\nQuantia:\nR$ 99,00\n11 DEZ às 16:00"
    assert app_mod.e_saida_nubank(formato_desconhecido) is False
    assert app_mod.parse(formato_desconhecido) == (None, None, "suspeito", None)


# --- Reclassificação automática e reprocessamento seguro -----------------

def test_reclassificar_saidas_suspeitas_roda_uma_vez_sem_duplicar(app_mod):
    s1 = inserir(app_mod, sp(2026, 12, 11, 11, 23, 52), status="suspeito",
                 valor=None, pagador=None, texto=SAIDA_CONTA_EXTERNA)
    s2 = inserir(app_mod, sp(2026, 12, 11, 13, 20, 54), status="suspeito",
                 valor=None, pagador=None, texto=SAIDA_OUTRA_CONTA_NUBANK)
    real_sus = inserir(app_mod, sp(2026, 12, 11, 15, 0), status="suspeito",
                       valor=None, pagador=None,
                       texto="Novo layout desconhecido\nR$ 42,00\n11 DEZ às 15:00")
    ok_id = inserir(app_mod, sp(2026, 12, 11, 16, 0), status="ok",
                    valor=1000, pagador="CLIENTE", texto=ENTRADA_PIX_NEGRITO)

    con = sqlite3.connect(app_mod.DB_PATH)
    hashes_antes = dict(con.execute("SELECT id, dedup_hash FROM pix"))
    con.execute("DELETE FROM manutencao WHERE chave = 'reclassifica_saidas_1'")
    con.commit()

    assert app_mod.reclassificar_saidas_suspeitas(con) == 2
    # Segunda chamada não faz nada (chave já marcada em manutencao).
    assert app_mod.reclassificar_saidas_suspeitas(con) == 0

    linhas = {
        r[0]: (r[1], r[2], r[3])
        for r in con.execute("SELECT id, status, texto_bruto, dedup_hash FROM pix")
    }
    con.close()

    assert len(linhas) == 4  # nenhuma duplicata criada
    assert linhas[s1] == ("ignorado", app_mod.TEXTO_NAO_GUARDADO, hashes_antes[s1])
    assert linhas[s2] == ("ignorado", app_mod.TEXTO_NAO_GUARDADO, hashes_antes[s2])
    assert linhas[real_sus][0] == "suspeito"
    assert linhas[ok_id][0] == "ok"


def test_reprocessar_suspeitos_dry_run_e_aplicacao_sem_duplicar(app_mod, relogio):
    relogio.ir(sp(2026, 12, 13, 16, 0))
    # Um suspeito antes de 11/12 (não deve ser tocado com desde_ciclo='2026-12-11').
    antigo_sus = inserir(app_mod, sp(2026, 12, 10, 18, 0), status="suspeito",
                         valor=None, pagador=None, texto=SAIDA_CONTA_EXTERNA)
    # Saída em 11/12 → deve ir para ignorado.
    saida_11 = inserir(app_mod, sp(2026, 12, 11, 11, 23, 52), status="suspeito",
                       valor=None, pagador=None, texto=SAIDA_CONTA_EXTERNA)
    # Comprovante válido salvo como suspeito → deve promover para ok no lugar.
    ok_11 = inserir(app_mod, sp(2026, 12, 11, 17, 32), status="suspeito",
                    valor=None, pagador=None, texto=ENTRADA_PIX_NEGRITO)
    # Outro suspeito cujo Pix JÁ existe como ok (não pode duplicar!).
    hash_dup = app_mod.hash_dedup_legado(
        "murilo-vaporstore", ENTRADA_PIX_ANTIGO, "ok",
        4550, "JOAO TESTE DA SILVA", "11 DEZ às 14:10", sp(2026, 12, 11, 14, 11),
    )
    con = sqlite3.connect(app_mod.DB_PATH)
    con.execute(
        """INSERT INTO pix (valor_centavos, pagador, texto_bruto, status,
                            dedup_hash, recebido_em, origem)
           VALUES (?, ?, ?, 'ok', ?, ?, 'murilo-vaporstore')""",
        (4550, "JOAO TESTE DA SILVA", ENTRADA_PIX_ANTIGO, hash_dup,
         sp(2026, 12, 11, 14, 11).isoformat()),
    )
    con.commit()
    con.close()
    dup_sus = inserir(app_mod, sp(2026, 12, 11, 14, 12), status="suspeito",
                      valor=None, pagador=None, texto=ENTRADA_PIX_ANTIGO)

    # Dry-run não altera nada no banco.
    prev = app_mod.reprocessar_suspeitos(desde_ciclo="2026-12-11", aplicar=False)
    assert prev["aplicado"] is False
    assert prev["para_ignorado"] == [saida_11]
    assert prev["para_ok"] == [ok_11]
    assert prev["pulados_duplicado"] == [dup_sus]
    assert contar(app_mod, "status = 'suspeito'") == 4

    # Aplicação altera somente os elegíveis a partir de 2026-12-11.
    res = app_mod.reprocessar_suspeitos(desde_ciclo="2026-12-11", aplicar=True)
    assert res["aplicado"] is True
    assert res["para_ignorado"] == [saida_11]
    assert res["para_ok"] == [ok_11]
    assert res["pulados_duplicado"] == [dup_sus]

    con = sqlite3.connect(app_mod.DB_PATH)
    estado = {
        r[0]: (r[1], r[2], r[3], r[4])
        for r in con.execute("SELECT id, status, valor_centavos, pagador, texto_bruto FROM pix")
    }
    con.close()
    assert len(estado) == 5  # total de linhas inalterado
    assert estado[antigo_sus][0] == "suspeito"  # fora do recorte >= 2026-12-11
    assert estado[saida_11] == ("ignorado", None, None, app_mod.TEXTO_NAO_GUARDADO)
    assert estado[ok_11][:3] == ("ok", 15799, "MARIA CLARA SANTOS")
    assert estado[dup_sus][0] == "suspeito"  # pulado por já existir ok igual

    # Idempotente: rodar de novo não reprocessa os já resolvidos.
    res2 = app_mod.reprocessar_suspeitos(desde_ciclo="2026-12-11", aplicar=True)
    assert res2["para_ignorado"] == [] and res2["para_ok"] == []
    assert res2["pulados_duplicado"] == [dup_sus]
