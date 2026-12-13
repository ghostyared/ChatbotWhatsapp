"""Tests end-to-end de la Consola Call Center:
- Presencia 4 estados (disponible/ocupado/no_molestar/desconectado) + expiración de heartbeat + logout
- Horarios Lunes-Domingo por empresa en /admin/ia + regla 'Presencia Primero' (asesores en verde fuera de horario)
- Toma exclusiva atómica (/api/chat/<tel>/tomar), bloqueo de escritura para otro asesor (403), transferencia (/transferir)
- Liberación a EVO (/liberar) con CSAT + trazabilidad de mensajes (EVO vs Asesor 1 vs Asesor 2) + reporte de rendimiento
"""
from datetime import datetime, timedelta

from app import callcenter
from app.models import Empresa, EventoAtencion, Mensaje, Usuario, UsuarioSistema, db, utcnow
from tests.conftest import csrf_de, login


def _crear_asesor(username, nombre, estado="disponible", max_chats=5, empresa_id=None):
    u = UsuarioSistema(
        username=username,
        nombre_completo=nombre,
        rol="callcenter",
        activo=True,
        en_linea=(estado == "disponible"),
        estado_presencia=estado,
        ultimo_heartbeat=utcnow(),
        max_chats=max_chats,
        empresa_id=empresa_id,
    )
    u.set_password("AsesorPass123!")
    db.session.add(u)
    db.session.commit()
    return u


def test_presencia_4_estados_heartbeat_y_horarios_lunes_domingo(app, client):
    with app.app_context():
        _crear_asesor("asesor1", "Piero Cruz", estado="disponible")
        _crear_asesor("asesor2", "María Gómez", estado="ocupado")

    # 1. Admin guarda horario L-V 08:00-18:00 en /admin/ia para una empresa
    login(client)
    tok = csrf_de(client, "/admin/ia")
    r = client.post(
        "/admin/ia/empresas/guardar",
        data={
            "csrf_token": tok,
            "nombre_comercial": "Colegio Comas",
            "clave": "comas_cc",
            "activo": "1",
            "dia_0_activo": "1", "dia_0_inicio": "08:00", "dia_0_fin": "18:00",
            "dia_1_activo": "1", "dia_1_inicio": "08:00", "dia_1_fin": "18:00",
            "dia_2_activo": "1", "dia_2_inicio": "08:00", "dia_2_fin": "18:00",
            "dia_3_activo": "1", "dia_3_inicio": "08:00", "dia_3_fin": "18:00",
            "dia_4_activo": "1", "dia_4_inicio": "08:00", "dia_4_fin": "18:00",
            "dia_5_inicio": "09:00", "dia_5_fin": "13:00",
            "dia_6_inicio": "09:00", "dia_6_fin": "13:00",
        },
        follow_redirects=True,
    )
    assert r.status_code == 200

    with app.app_context():
        emp = Empresa.query.filter_by(clave="comas_cc").first()
        assert emp is not None and emp.horario_json
        # Domingo 21:00 (fuera de horario regular), pero asesor1 está en 🟢 Disponible -> Presencia Primero!
        domingo_noche = datetime(2026, 12, 13, 21, 0)  # Domingo
        assert callcenter.en_horario_empresa(emp.id, ahora_local=domingo_noche) is False
        disp = callcenter.evaluar_disponibilidad(emp.id, ahora_local=domingo_noche)
        assert disp["modo"] == "disponible"
        assert disp["cantidad_disponibles"] >= 1
        assert "Lun a Vie: 08:00–18:00" in disp["horario_texto"]

        # Si asesor1 y admin expiran su heartbeat (> 3 min) -> pasan a desconectado -> fuera_horario
        viejo = utcnow() - timedelta(minutes=5)
        for u in UsuarioSistema.query.all():
            u.ultimo_heartbeat = viejo
        db.session.commit()
        disp2 = callcenter.evaluar_disponibilidad(emp.id, ahora_local=domingo_noche)
        assert disp2["modo"] == "fuera_horario"
        assert disp2["cantidad_disponibles"] == 0

        # Un usuario recién creado que nunca ha iniciado sesión (ultimo_heartbeat=None) DEBE verse desconectado
        fantasma = UsuarioSistema(username="nunca_entro", nombre_completo="Sin Sesión", rol="callcenter", activo=True, en_linea=True)
        fantasma.set_password("AsesorPass123!")
        db.session.add(fantasma)
        db.session.commit()
        assert callcenter.estado_presencia_efectivo(fantasma) == "desconectado"


def test_callcenter_tomar_bloqueo_transferir_liberar_y_metricas(app, sent):
    tel = "51988776655"
    with app.app_context():
        _crear_asesor("asesor1", "Piero Cruz", estado="disponible")
        _crear_asesor("asesor2", "María Gómez", estado="disponible")
        db.session.add(Usuario(
            telefono=tel, nombre_wa="Mamá Ana", estado_chat="en_cola",
            bot_pausado=True, esperando_asesor_desde=utcnow() - timedelta(seconds=45),
        ))
        db.session.add(Mensaje(telefono=tel, nombre="Mamá Ana", contenido="Quiero hablar con un asesor", direccion="ENTRADA"))
        db.session.commit()

    # Dos sesiones simultáneas reales: Asesor 1 y Asesor 2 conectados al mismo tiempo
    c1 = app.test_client()
    c2 = app.test_client()

    # 1. Asesor 1 inicia sesión, ve alerta en /api/cola_alertas y TOMA el chat
    login(c1, "asesor1", "AsesorPass123!")
    r_alerta = c1.get("/api/cola_alertas")
    assert r_alerta.status_code == 200
    d_alerta = r_alerta.get_json()
    assert d_alerta["en_cola_count"] == 1 and d_alerta["en_cola"][0]["tel"] == tel

    tok1 = csrf_de(c1, f"/monitor/{tel}")
    r_tomar = c1.post(f"/api/chat/{tel}/tomar", headers={"X-CSRFToken": tok1})
    assert r_tomar.status_code == 200
    assert r_tomar.get_json()["asignado_a"] == "asesor1"

    # Asesor 1 envía mensaje -> se guarda etiquetado con '👤 Piero Cruz'
    r_msg1 = c1.post(
        f"/api/send_message/{tel}",
        json={"mensaje": "Hola Ana, te saluda Piero"},
        headers={"X-CSRFToken": tok1},
    )
    assert r_msg1.status_code == 200

    # 2. Asesor 2 (en su propia sesión) intenta tomar o escribir en el mismo chat -> BLOQUEADO (409 / 403)
    login(c2, "asesor2", "AsesorPass123!")
    tok2 = csrf_de(c2, f"/monitor/{tel}")
    assert c2.post(f"/api/chat/{tel}/tomar", headers={"X-CSRFToken": tok2}).status_code == 409
    assert c2.post(
        f"/api/send_message/{tel}",
        json={"mensaje": "Intento invadir chat"},
        headers={"X-CSRFToken": tok2},
    ).status_code == 403
    # Historial sí es público y puede ver que pertenece a asesor1 (puede_escribir=False)
    upd = c2.get(f"/api/chat_updates/{tel}").get_json()
    assert upd["puede_escribir"] is False
    assert any("Piero Cruz" in m["nombre"] for m in upd["mensajes"])

    # 3. Asesor 1 transfiere el chat a Asesor 2 (que está 🟢 Disponible)
    sent.clear()
    r_tr = c1.post(
        f"/api/chat/{tel}/transferir",
        json={"destino": "asesor2", "nota": "Consulta de traslado", "notificar_cliente": True},
        headers={"X-CSRFToken": tok1},
    )
    assert r_tr.status_code == 200
    assert any("María Gómez" in str(m) for m in sent)

    # 4. Ahora Asesor 2 escribe y luego FINALIZA/LIBERA devolviendo a EVO con CSAT
    assert c2.post(
        f"/api/send_message/{tel}",
        json={"mensaje": "Hola Ana, continúa María contigo"},
        headers={"X-CSRFToken": tok2},
    ).status_code == 200
    sent.clear()
    r_lib = c2.post(
        f"/api/chat/{tel}/liberar",
        json={"nota": "Caso resuelto", "enviar_csat": True},
        headers={"X-CSRFToken": tok2},
    )
    assert r_lib.status_code == 200
    assert any("csat:5" in str(m) for m in sent)

    # 5. Verificar trazabilidad en BD y métricas de rendimiento en /dashboard
    with app.app_context():
        u = Usuario.query.filter_by(telefono=tel).first()
        assert u.estado_chat == "bot" and u.bot_pausado is False and u.asignado_a is None
        eventos = [e.tipo for e in EventoAtencion.query.filter_by(telefono=tel).order_by(EventoAtencion.id.asc()).all()]
        assert eventos == ["tomado", "transferido", "liberado"]
        resumen = {r["username"]: r for r in callcenter.resumen_rendimiento_asesores(30)}
        assert resumen["asesor1"]["tomados"] == 1
        assert resumen["asesor1"]["transferidos_env"] == 1
        assert resumen["asesor2"]["transferidos_rec"] == 1
        assert resumen["asesor2"]["liberados"] == 1


def test_citas_hoy_badge_alerta_y_tomar_cita(app, client):
    from app.models import Cita
    with app.app_context():
        c_hoy = Cita(telefono="51911223344", nombre="Papá Hoy", fecha_preferida="Hoy / Mañana", franja="Tarde (2pm - 6pm)", estado="pendiente")
        c_futura = Cita(telefono="51911223355", nombre="Papá Futuro", fecha_preferida="2099-12-31", franja="Mañana", estado="pendiente")
        c_hecha = Cita(telefono="51911223366", nombre="Papá Hecho", fecha_preferida="Hoy", estado="realizada")
        db.session.add_all([c_hoy, c_futura, c_hecha])
        db.session.commit()
        cid_hoy = c_hoy.id

    login(client)
    # 1. /api/cola_alertas devuelve citas_hoy_count == 1
    d = client.get("/api/cola_alertas").get_json()
    assert d["citas_hoy_count"] == 1

    # 2. /admin/citas?estado=hoy muestra Papá Hoy y el badge en navbar
    html = client.get("/admin/citas?estado=hoy").get_data(as_text=True)
    assert "Papá Hoy" in html
    assert "Papá Futuro" not in html
    assert 'id="navCitasBadge"' in html

    # 3. Tomar cita en 1 clic la asigna al usuario actual y pasa a confirmada
    tok = csrf_de(client, "/admin/citas?estado=hoy")
    r = client.post(f"/admin/citas/{cid_hoy}/tomar", data={"csrf_token": tok, "filtro_estado": "hoy"}, follow_redirects=True)
    assert r.status_code == 200
    with app.app_context():
        c_ok = db.session.get(Cita, cid_hoy)
        assert c_ok.asignado_a == "admin" and c_ok.estado == "confirmada"
