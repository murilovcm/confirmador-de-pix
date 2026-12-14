"""Deduplicação por ID único (E2E/transação, Message-ID, UID do Gmail) e migração segura."""

import sqlite3
from datetime import timedelta

from conftest import carimbo, comprovante, contar, ingerir, sp


# --- Sem colisão no mesmo minuto -----------------------------------------

def test_dois_pix_identicos_mesmo_minuto_com_message_id_viram_duas_linhas(app_mod, client, relogio):
    relogio.ir(sp(2026, 12, 11, 14, 32))
    texto = comprovante("ANA SOUZA", "100,00")

    r1 = ingerir(client, texto, msg="gmail-001", message_id="<msg-001@sendgrid.net>")
    r2 = ingerir(client, texto, msg="gmail-002", message_id="<msg-002@sendgrid.net>")
    assert r1.get_json() == {"status": "ok", "valor": 10000, "pagador": "ANA SOUZA"}
    assert r2.get_json() == {"status": "ok", "valor": 10000, "pagador": "ANA SOUZA"}
    assert contar(app_mod, "status = 'ok'") == 2

    # Retentativa de qualquer um dos dois deduplica corretamente.
    assert ingerir(client, texto, msg="gmail-001", message_id="<msg-001@sendgrid.net>").get_json() == {"status": "duplicado"}
    assert ingerir(client, texto, msg="gmail-002", message_id="<msg-002@sendgrid.net>").get_json() == {"status": "duplicado"}
    assert contar(app_mod, "status = 'ok'") == 2


def test_dois_pix_identicos_mesmo_minuto_so_com_uid_gmail(app_mod, client, relogio):
    relogio.ir(sp(2026, 12, 11, 14, 32))
    texto = comprovante("ANA SOUZA", "100,00")

    assert ingerir(client, texto, msg="18f4a2b30001").get_json()["status"] == "ok"
    assert ingerir(client, texto, msg="18f4a2b30002").get_json()["status"] == "ok"
    assert ingerir(client, texto, msg="18f4a2b30001").get_json() == {"status": "duplicado"}
    assert contar(app_mod, "status = 'ok'") == 2


def test_dois_pix_identicos_mesmo_minuto_por_e2e_no_corpo(app_mod, client, relogio):
    relogio.ir(sp(2026, 12, 11, 14, 32))
    base = comprovante("ANA SOUZA", "100,00")
    pix1 = base + "\nID da transação:\nE18236120202612111432abc00000001"
    pix2 = base + "\nID da transação:\nE18236120202612111432abc00000002"

    # Mesmo sem msg/message_id na URL, E2E no corpo já separa os dois Pix.
    assert ingerir(client, pix1).get_json()["status"] == "ok"
    assert ingerir(client, pix2).get_json()["status"] == "ok"
    assert contar(app_mod, "status = 'ok'") == 2

    # Se o mesmo E2E chegar em outro e-mail (outro Message-ID), ainda deduplica!
    r_dup = ingerir(client, pix1, msg="outro-gmail", message_id="<outro@sendgrid.net>")
    assert r_dup.get_json() == {"status": "duplicado"}
    assert contar(app_mod, "status = 'ok'") == 2


def test_id_transacao_uuid_rotulado_tambem_separa_e_deduplica(app_mod, client, relogio):
    relogio.ir(sp(2026, 12, 11, 14, 32))
    base = comprovante("ANA SOUZA", "50,00")
    p1 = base + "\nID da transação:\n019fd2b5-d600-7163-a294-5879de2a688d"
    p2 = base + "\nID da transação:\n019fd2b5-d600-7163-a294-5879de2a688e"
    assert ingerir(client, p1).get_json()["status"] == "ok"
    assert ingerir(client, p2).get_json()["status"] == "ok"
    assert ingerir(client, p1).get_json() == {"status": "duplicado"}
    assert contar(app_mod) == 2


def test_mesmo_message_id_em_lojas_diferentes_nao_colide(app_mod, client):
    texto = comprovante("JOAO", "80,00")
    assert ingerir(client, texto, token="tok-vapor", message_id="<igual@x>").get_json()["status"] == "ok"
    assert ingerir(client, texto, token="tok-royal", message_id="<igual@x>").get_json()["status"] == "ok"
    assert contar(app_mod) == 2


def test_json_com_message_id_e_fallback_legado_sem_id(app_mod, client, relogio):
    relogio.ir(sp(2026, 12, 11, 15, 0))
    texto = comprovante("MARIA", "30,00")
    h = {"Authorization": "Bearer tok-vapor"}

    r1 = client.post("/ingest/pix", json={"texto": texto, "message_id": "<j1@x>"}, headers=h)
    r2 = client.post("/ingest/pix", json={"texto": texto, "message_id": "<j2@x>"}, headers=h)
    r3 = client.post("/ingest/pix", json={"texto": texto, "message_id": "<j1@x>"}, headers=h)
    assert r1.get_json()["status"] == "ok"
    assert r2.get_json()["status"] == "ok"
    assert r3.get_json() == {"status": "duplicado"}
    assert contar(app_mod) == 2

    # Fallback legado (sem ID nenhum) continua deduplicando como antes.
    texto2 = comprovante("PEDRO", "40,00")
    assert ingerir(client, texto2).get_json()["status"] == "ok"
    assert ingerir(client, texto2).get_json() == {"status": "duplicado"}
    assert contar(app_mod) == 3


# --- Migração sem duplicar e-mails já processados ------------------------

def test_migracao_banco_antigo_sem_coluna_id_externo(tmp_path, monkeypatch, relogio):
    """Simula /data/pix.db criado em reenvio-antigo-1 (sem coluna id_externo)
    e garante que init_db migra sem erro e sem duplicar nada no reenvio."""
    import app as pixapp

    db_file = str(tmp_path / "legado.db")
    monkeypatch.setattr(pixapp, "DB_PATH", db_file)
    relogio.ir(sp(2026, 12, 11, 14, 0))

    # Cria banco no esquema antigo (sem coluna id_externo).
    con = sqlite3.connect(db_file)
    con.executescript("""
        CREATE TABLE pix (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            valor_centavos INTEGER,
            pagador TEXT,
            texto_bruto TEXT NOT NULL,
            status TEXT NOT NULL,
            dedup_hash TEXT NOT NULL UNIQUE,
            recebido_em TEXT NOT NULL,
            conferido_em TEXT,
            conferido_por TEXT,
            origem TEXT
        );
        CREATE TABLE heartbeat (origem TEXT PRIMARY KEY, ultimo_ping TEXT NOT NULL, versao TEXT);
        CREATE TABLE manutencao (chave TEXT PRIMARY KEY, ultima_execucao TEXT NOT NULL);
    """)
    texto_ok = comprovante("ALICE LEGADA", "50,00", carimbo(sp(2026, 12, 11, 14, 0)))
    h_ok = pixapp.hash_dedup_legado(
        "murilo-vaporstore", texto_ok, "ok", 5000, "ALICE LEGADA",
        carimbo(sp(2026, 12, 11, 14, 0)), sp(2026, 12, 11, 14, 0),
    )
    con.execute(
        """INSERT INTO pix (valor_centavos, pagador, texto_bruto, status,
                            dedup_hash, recebido_em, origem)
           VALUES (5000, 'ALICE LEGADA', ?, 'ok', ?, ?, 'murilo-vaporstore')""",
        (texto_ok, h_ok, sp(2026, 12, 11, 14, 0, 5).isoformat()),
    )
    con.commit()
    con.close()

    # Roda migração do init_db.
    pixapp.init_db()
    client = pixapp.app.test_client()

    # 1) Ponte nova (ponte-5) reenvia o e-mail já processado antes da migração
    #    com msg + message_id → reconhece e vincula, SEM duplicar!
    relogio.ir(sp(2026, 12, 11, 15, 5))
    r1 = ingerir(client, texto_ok, msg="gm-alice-1", message_id="<alice-1@sendgrid.net>")
    assert r1.get_json() == {"status": "duplicado"}
    assert contar(pixapp) == 1

    # 2) Novo reenvio da mesma mensagem pela ponte-5 → ainda duplicado!
    r2 = ingerir(client, texto_ok, msg="gm-alice-1", message_id="<alice-1@sendgrid.net>")
    assert r2.get_json() == {"status": "duplicado"}
    assert contar(pixapp) == 1

    # 3) Ponte antiga (sem msg/message_id) reenvia o mesmo e-mail → ainda duplicado!
    r3 = ingerir(client, texto_ok)
    assert r3.get_json() == {"status": "duplicado"}
    assert contar(pixapp) == 1

    # 4) Se chegar OUTRO e-mail genuíno de mesmo valor/pagador/minuto com outro
    #    Message-ID depois que a linha legada já foi vinculada → entra como 2ª linha!
    r4 = ingerir(client, texto_ok, msg="gm-alice-2", message_id="<alice-2@sendgrid.net>")
    assert r4.get_json() == {"status": "ok", "valor": 5000, "pagador": "ALICE LEGADA"}
    assert contar(pixapp) == 2


def test_migracao_reenvio_de_ontem_com_ponte_nova_nao_cria_antigo_extra(app_mod, client, relogio):
    """Linha de ontem gravada pela ponte-4 (sem ID) e reenviada hoje de manhã
    pela ponte-5 (com ID) vincula na linha de ontem e não duplica."""
    relogio.ir(sp(2026, 12, 11, 18, 5))
    texto = comprovante("BRUNO", "128,00")
    assert ingerir(client, texto).get_json()["status"] == "ok"  # ponte-4, sem ID

    relogio.ir(sp(2026, 12, 12, 9, 21))
    r = ingerir(client, texto, msg="gm-bruno", message_id="<bruno@sendgrid.net>")
    assert r.get_json() == {"status": "duplicado"}
    assert contar(app_mod) == 1
    assert contar(app_mod, "status = 'antigo'") == 0


def test_migracao_ignorado_e_saida_reclassificada_nao_duplicam_no_reenvio(app_mod, client, relogio):
    """E-mail ignorado antes da migração (texto não guardado) reenviado pela
    ponte-5 bate pelo dedup_hash legado e não cria linha duplicada."""
    relogio.ir(sp(2026, 12, 11, 10, 0))
    promo = "Novidades do Nubank: organize suas finanças no app!"
    assert ingerir(client, promo).get_json()["status"] == "ignorado"  # ponte-4

    r = ingerir(client, promo, msg="gm-promo", message_id="<promo@sendgrid.net>")
    assert r.get_json() == {"status": "ignorado", "duplicado": True}
    assert contar(app_mod) == 1


def test_reprocessamento_com_mesmo_id_atualiza_suspeito_no_lugar(app_mod, client, relogio):
    """Com id_externo único, reprocessar um e-mail que antes caiu como suspeito
    e agora passa no parser promove a própria linha sem duplicar."""
    relogio.ir(sp(2026, 12, 11, 12, 0))
    # Simula e-mail salvo inicialmente como suspeito com id_externo preenchido.
    sus_texto = "Formato ainda não reconhecido\nR$ 75,00\n11 DEZ às 12:00"
    r1 = ingerir(client, sus_texto, msg="gm-fix", message_id="<fix@sendgrid.net>")
    assert r1.get_json()["status"] == "suspeito"

    # Reenvio sem corrigir continua devolvendo suspeito (reprocessamento honesto).
    r2 = ingerir(client, sus_texto, msg="gm-fix", message_id="<fix@sendgrid.net>")
    assert r2.get_json() == {"status": "suspeito", "duplicado": True}
    assert contar(app_mod) == 1

    # Agora simula reenvio do mesmo e-mail (mesmo Message-ID) após parser reconhecer.
    relogio.ir(sp(2026, 12, 11, 12, 30))
    ok_texto = comprovante("CLIENTE RECUPERADO", "75,00", carimbo(sp(2026, 12, 11, 12, 0)))
    r3 = ingerir(client, ok_texto, msg="gm-fix", message_id="<fix@sendgrid.net>")
    assert r3.get_json() == {"status": "ok", "valor": 7500, "pagador": "CLIENTE RECUPERADO"}
    assert contar(app_mod) == 1

    con = sqlite3.connect(app_mod.DB_PATH)
    row = con.execute("SELECT status, valor_centavos, pagador, recebido_em FROM pix").fetchone()
    con.close()
    assert row == ("ok", 7500, "CLIENTE RECUPERADO", sp(2026, 12, 11, 12, 0).isoformat())
