"""Tests del flujo inteligente de Comprobantes: PeriodosEstudiante -> Cuotas Pendientes -> Solo JPG -> Análisis IA -> /admin/comprobantes -> SubirComprobante.php + Boleta PDF."""
import base64
import app.flujos.comprobante as comp_mod
from app import bot_logic, endpoints_client as ep_cli, ia_gemini
from app.models import ApiEndpoint, Comprobante, db
from config import Config
from tests.conftest import csrf_de, login


class _FakeResp:
    def __init__(self, status_code, data):
        self.status_code = status_code
        self._data = data
        self.text = str(data)

    def json(self):
        return self._data


def test_comprobante_periodos_cuotas_pendientes_solo_jpg_y_analisis_ia(app, client, sent, monkeypatch):
    jpg_bytes = b"\xff\xd8\xff\xe0" + b"FAKE_JPEG_VOUCHER"
    monkeypatch.setattr(Config, "GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setattr(comp_mod, "descargar_media", lambda mid, mx: (jpg_bytes, "image/jpeg"))

    def fake_req(method, url, **kw):
        if "PeriodosEstudiante.php" in url:
            return _FakeResp(200, {
                "success": True,
                "estudiante": {"IdEstudiante": 901, "NombreCompleto": "Antonela Riofrio"},
                "periodos": [
                    {"IdEstudiante": 901, "IdEmpresa": 1, "NombreEmpresa": "Colegio Comas", "IdPeriodo": 153, "NombrePeriodo": "2026-I"},
                    {"IdEstudiante": 901, "IdEmpresa": 1, "NombreEmpresa": "Colegio Comas", "IdPeriodo": 154, "NombrePeriodo": "2026-II"},
                ],
            })
        if "ConsultarPagos.php" in url:
            return _FakeResp(200, {
                "moneda": "S/",
                "cuotas": [
                    {"NombreCuota": "Matrícula 2026", "MontoCancelar": 480, "Estado": "CANCELADO"},
                    {"NombreCuota": "Pensión Marzo", "DeudaPendiente": 480, "Estado": "PENDIENTE", "FechaVencimiento": "2026-03-31"},
                    {"NombreCuota": "Pensión Abril", "DeudaPendiente": 480, "Estado": "DEUDA", "FechaVencimiento": "2026-04-30"},
                ],
            })
        return _FakeResp(200, {})

    monkeypatch.setattr(ep_cli.requests, "request", fake_req)

    with app.app_context():
        ApiEndpoint.seed()
        tel = "51944112233"

        # 1. Inicia envío y escribe DNI -> muestra lista de periodos
        bot_logic.brain_gethi(tel, "Botón: Comprobante", "comp_enviar", "Padre", tipo="interactive")
        sent.clear()
        bot_logic.brain_gethi(tel, "78894860", "", "Padre", tipo="text")
        assert any("2026-I" in str(m) and "comp_per:0" in str(m) for m in sent)

        # 2. Elige periodo -> muestra SOLO cuotas pendientes (NO Matrícula CANCELADO)
        sent.clear()
        bot_logic.brain_gethi(tel, "Lista: 2026-I", "comp_per:0", "Padre", tipo="interactive")
        texto_lista = str(sent)
        assert "Pensión Marzo" in texto_lista and "Pensión Abril" in texto_lista
        assert "Matrícula 2026" not in texto_lista

        # 3. Elige cuota pendiente -> pide imagen JPG/JPEG
        sent.clear()
        bot_logic.brain_gethi(tel, "Lista: Pensión Marzo", "comp_cuota:0", "Padre", tipo="interactive")
        assert any("JPG / JPEG" in str(m) for m in sent)

        # 4. Rechaza si envía PDF
        sent.clear()
        bot_logic.brain_gethi(tel, "[document]", "", "Padre", tipo="document", media={"id": "doc1"})
        assert any("No se aceptan archivos PDF" in str(m) for m in sent)

        # 5. Si la IA detecta que falta Número de Operación -> NO guarda y avisa qué falta
        monkeypatch.setattr(
            ia_gemini, "analizar_comprobante_imagen",
            lambda data, mime: {"numero_operacion": "", "fecha_operacion": "02/12/2026 10:15", "banco": "BCP", "monto": "S/ 480.00"},
        )
        sent.clear()
        bot_logic.brain_gethi(tel, "[image]", "", "Padre", tipo="image", media={"id": "img1"})
        assert any("no puede ser procesado" in str(m).lower() and "Número de operación" in str(m) for m in sent)
        assert Comprobante.query.count() == 0

        # 5b. Si el analizador IA falla (None) -> tampoco guarda comprobante en blanco
        monkeypatch.setattr(ia_gemini, "analizar_comprobante_imagen", lambda data, mime: None)
        sent.clear()
        bot_logic.brain_gethi(tel, "[image]", "", "Padre", tipo="image", media={"id": "img1b"})
        assert any("no pudo ser leído" in str(m).lower() for m in sent)
        assert Comprobante.query.count() == 0

        # 6. Imagen nítida con los 4 campos completos -> pide nota/observación del padre y confirma procesamiento interno
        monkeypatch.setattr(
            ia_gemini, "analizar_comprobante_imagen",
            lambda data, mime: {"numero_operacion": "00458912", "fecha_operacion": "02/12/2026 10:15", "banco": "BCP", "monto": "S/ 480.00"},
        )
        sent.clear()
        bot_logic.brain_gethi(tel, "[image]", "", "Padre", tipo="image", media={"id": "img2"})
        assert any("nota u observación" in str(m).lower() for m in sent)

        sent.clear()
        bot_logic.brain_gethi(tel, "Pago realizado desde la cuenta de la mamá", "", "Padre", tipo="text")
        assert any("validado y procesado por el equipo interno" in str(m).lower() for m in sent)

        c = Comprobante.query.one()
        assert c.estudiante_nombre == "Antonela Riofrio"
        assert "2026-I" in c.periodo_nombre
        assert "Pensión Marzo" in c.cuota_nombre
        assert c.banco == "BCP"
        assert c.monto == "S/ 480.00"
        assert c.numero_operacion == "00458912"
        assert c.fecha_operacion == "02/12/2026 10:15"
        assert c.nota == "Pago realizado desde la cuenta de la mamá"

    # 7. Verificar que todos los campos (incluida la nota del padre) se ven en /admin/comprobantes
    login(client)
    html = client.get("/admin/comprobantes").get_data(as_text=True)
    for dato in ("Antonela Riofrio", "2026-I", "Pensión Marzo", "BCP", "S/ 480.00", "00458912", "02/12/2026 10:15", "cuenta de la mamá"):
        assert dato in html


def test_aprobar_comprobante_sube_a_recaudo_y_envia_boleta_pdf_whatsapp(app, client, sent, monkeypatch):
    jpg_bytes = b"\xff\xd8\xff\xe0" + b"FAKE_JPEG_VOUCHER_RECAUDO"
    fake_pdf = b"%PDF-1.4\n%Boleta B001-00004704\n%%EOF"
    fake_pdf_b64 = base64.b64encode(fake_pdf).decode("ascii")
    recaudo_calls = []
    media_uploads = []

    def fake_req(method, url, **kw):
        if "SubirComprobante.php" in url:
            recaudo_calls.append({"method": method, "url": url, "json": kw.get("json")})
            return _FakeResp(200, {
                "success": True,
                "hash": "a1b2c3d4-test",
                "id_recaudo_h": 13275,
                "boleta_numero": "B001-00004704",
                "id_estudiante": 1658,
                "estudiante": "PEREZ GOMEZ JUAN",
                "dni": "78744420",
                "id_empresa": 45693,
                "empresa": "Colegio Mariategui Inicial",
                "total_monto": 350,
                "id_banco_origen": 3,
                "id_banco_destino": 3,
                "numero_operacion": "004589123",
                "fecha_hora_op": "2026-12-13 14:35:00",
                "estado": 2,
                "estado_texto": "PENDIENTE_CONCILIACION",
                "conciliado_automatico": False,
                "voucher_archivo": "WA_20261213180000_a1b2c3d4.jpg",
                "voucher_url": "https://control.mariategui.edu.pe/documentos/compartidos/Comprobantes/WA_20261213180000_a1b2c3d4.jpg",
                "pdf_generado": True,
                "pdf_nombre_archivo": "B001-00004704.pdf",
                "pdf_url": "https://control.mariategui.edu.pe/documentos/boletas_sunat/20614062763/B001-00004704.pdf",
                "pdf_base64": fake_pdf_b64,
            })
        return _FakeResp(200, {})

    def fake_subir_media(data_bytes, mime_type, filename="archivo"):
        media_uploads.append((data_bytes, mime_type, filename))
        return "MEDIA_PDF_4704"

    monkeypatch.setattr(ep_cli.requests, "request", fake_req)
    monkeypatch.setattr(comp_mod, "subir_media", fake_subir_media)

    with app.app_context():
        ApiEndpoint.seed()
        ep = ApiEndpoint.query.filter_by(clave="registrar_comprobante").first()
        ep.url = "https://api.mariategui.edu.pe/SubirComprobante.php"
        ep.activo = True
        c = Comprobante(
            telefono="51999888777",
            nombre_wa="Juan Perez",
            dni_estudiante="78744420",
            estudiante_nombre="PEREZ GOMEZ JUAN",
            periodo_nombre="2026-I - Colegio Mariategui Inicial",
            cuota_nombre="Pensión Marzo (S/ 350.00)",
            id_cuota=1450,
            mora=0.0,
            monto="S/ 350.00",
            numero_operacion="004589123",
            fecha_operacion="13/12/2026 14:35",
            banco="YAPE",
            banco_destino="BCP",
            archivo="voucher_test.jpg",
            mime="image/jpeg",
            tamano=len(jpg_bytes),
            sha256="abc123",
            nota="Enviado por WhatsApp",
            contenido=jpg_bytes,
        )
        db.session.add(c)
        db.session.commit()
        cid = c.id

    login(client)
    token = csrf_de(client, "/admin/comprobantes")
    sent.clear()
    r = client.post(
        f"/admin/comprobantes/{cid}/revisar",
        data={"csrf_token": token, "accion": "aprobar", "banco_destino": "BCP", "next": "/admin/comprobantes"},
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert len(recaudo_calls) == 1
    body = recaudo_calls[0]["json"]
    assert body["Dni"] == "78744420"
    assert body["imagen_base64"].startswith("data:image/jpeg;base64,")
    assert body["numero_operacion"] == "004589123"
    assert body["fecha_hora_op"] == "2026-12-13 14:35:00"
    assert body["banco_origen"] == "YAPE"
    assert body["banco_destino"] == "BCP"
    assert body["tipo_banco"] == "YAPE"
    assert body["telefono_whatsapp"] == "51999888777"
    assert body["incluir_pdf_base64"] is True
    assert body["items"] == [{"IdCuota": 1450, "Monto": 350.0, "Mora": 0.0, "Detalle": "Enviado por WhatsApp"}]

    # PDF decodificado desde pdf_base64 -> subido a Meta Media -> enviado por WhatsApp con enlace a intranet
    assert len(media_uploads) == 1
    assert media_uploads[0] == (fake_pdf, "application/pdf", "B001-00004704.pdf")
    doc_msgs = [m for m in sent if m.get("type") == "document"]
    assert len(doc_msgs) == 1
    assert doc_msgs[0]["document"]["id"] == "MEDIA_PDF_4704"
    assert doc_msgs[0]["document"]["filename"] == "B001-00004704.pdf"
    caption = doc_msgs[0]["document"]["caption"]
    assert "B001-00004704" in caption
    assert "2026-I" in caption
    assert "Pensión Marzo" in caption
    assert "banco de procedencia" in caption
    assert "intranet.mariategui.edu.pe" in caption

    with app.app_context():
        c_ok = db.session.get(Comprobante, cid)
        assert c_ok.estado == "aprobado"
        assert c_ok.boleta_numero == "B001-00004704"
        assert c_ok.id_recaudo_h == 13275
        assert c_ok.recaudo_estado == "PENDIENTE_CONCILIACION"


def test_aprobar_comprobante_error_recaudo_mantiene_pendiente(app, client, sent, monkeypatch):
    jpg_bytes = b"\xff\xd8\xff\xe0" + b"FAKE_JPEG_ERR"
    monkeypatch.setattr(
        ep_cli.requests, "request",
        lambda m, u, **kw: _FakeResp(400, {"success": False, "error": "Número de operación ya registrado en recaudo"}),
    )
    with app.app_context():
        ApiEndpoint.seed()
        ep = ApiEndpoint.query.filter_by(clave="registrar_comprobante").first()
        ep.url = "https://api.mariategui.edu.pe/SubirComprobante.php"
        ep.activo = True
        c = Comprobante(
            telefono="51999888777", dni_estudiante="78744420", id_cuota=1450,
            monto="S/ 350.00", numero_operacion="DUP-999", fecha_operacion="2026-12-13 14:35:00",
            banco="BCP", archivo="err.jpg", mime="image/jpeg", tamano=len(jpg_bytes),
            sha256="err123", contenido=jpg_bytes,
        )
        db.session.add(c)
        db.session.commit()
        cid = c.id

    login(client)
    token = csrf_de(client, "/admin/comprobantes")
    r = client.post(
        f"/admin/comprobantes/{cid}/revisar",
        data={"csrf_token": token, "accion": "aprobar", "next": "/admin/comprobantes"},
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert "ya registrado en recaudo" in r.get_data(as_text=True)
    with app.app_context():
        assert db.session.get(Comprobante, cid).estado == "pendiente"


def test_normalizacion_bancos_y_fechas_espanol_yape():
    assert comp_mod._normalizar_banco("Banco de Crédito del Perú (BCP)") == "BCP"
    assert comp_mod._normalizar_banco("Yape") == "YAPE"
    assert comp_mod._normalizar_banco("BBVA Continental") == "BBVA"
    assert comp_mod._normalizar_banco("Banco de la Nación") == "BN"
    assert comp_mod._normalizar_fecha_hora("01 dic. 2026 | 12:43 p. m.") == "2026-12-01 12:43:00"
    assert comp_mod._normalizar_fecha_hora("13 dic. 2026 - 02:35 p. m.") == "2026-12-13 14:35:00"
    assert comp_mod._normalizar_fecha_hora("02/12/2026 10:15") == "2026-12-02 10:15:00"
    norm = ia_gemini._normalizar_comprobante_dict({
        "es_comprobante_valido": True,
        "fecha_hora": "2026-12-01 12:43:00",
        "numero_operacion": "16659843",
        "banco_origen": "YAPE",
        "banco_destino": "BCP",
        "tipo_operacion": 4,
        "monto": 20.0,
        "moneda": "PEN",
        "confianza": "alta",
        "observacion": "",
    })
    assert norm["banco_origen"] == "YAPE" and norm["banco_destino"] == "BCP"
    assert norm["monto"] == "S/ 20.00" and norm["tipo_operacion"] == 4 and norm["confianza"] == "alta"


def test_no_disparar_comprobante_en_preguntas_informativas_ni_atrapar_en_dni(app, sent):
    from app.asistente import _detectar_intencion_directa
    # Preguntas informativas sobre pagos NO deben disparar flujo de comprobante
    assert _detectar_intencion_directa("¿Cómo puedo registrar un pago?") is None
    assert _detectar_intencion_directa("¿Dónde puedo enviar el comprobante?") is None
    assert _detectar_intencion_directa("quiero subir mi comprobante de pago") == "comprobante"

    # Si el usuario estaba en paso 'dni' de comprobante y escribe una pregunta nueva, sale del flujo sin quedar atrapado
    with app.app_context():
        tel = "51933445566"
        bot_logic.brain_gethi(tel, "Botón: Comprobante", "comp_enviar", "Padre", tipo="interactive")
        sent.clear()
        bot_logic.brain_gethi(tel, "¿Cuánto cuesta la pensión de primaria?", "", "Padre", tipo="text")
        assert not any("El DNI debe tener" in str(m) for m in sent)


def test_flujo_pendiente_aprobacion_y_webhook_control_aprueba_y_rechaza(app, client, sent, monkeypatch):
    jpg_bytes = b"\xff\xd8\xff\xe0" + b"FAKE_JPEG_CONTROL"
    fake_pdf = b"%PDF-1.4\n%Boleta Control B001-00009999\n%%EOF"
    fake_pdf_b64 = base64.b64encode(fake_pdf).decode("ascii")
    monkeypatch.setattr(Config, "RECAUDO_WEBHOOK_TOKEN", "secret-webhook-recaudo")
    monkeypatch.setattr(comp_mod, "subir_media", lambda b, m, fn: "MEDIA_PDF_9999")
    monkeypatch.setattr(
        ep_cli.requests, "request",
        lambda m, u, **kw: _FakeResp(200, {
            "success": True,
            "pendiente_aprobacion": True,
            "id_pago_padre": 12,
            "origen": "WHATSAPP",
            "estado": 0,
            "estado_texto": "PENDIENTE_REVISION",
            "pdf_generado": False,
            "pdf_url": None,
        }),
    )

    with app.app_context():
        ApiEndpoint.seed()
        ep = ApiEndpoint.query.filter_by(clave="registrar_comprobante").first()
        ep.url = "https://api.mariategui.edu.pe/SubirComprobante.php"
        ep.activo = True
        c = Comprobante(
            telefono="51988112200", dni_estudiante="78744420", estudiante_nombre="PEREZ GOMEZ JUAN",
            periodo_nombre="2026-I - Colegio Comas", cuota_nombre="Pensión Abril (S/ 350.00)",
            id_cuota=1450, monto="S/ 350.00", numero_operacion="00998877", fecha_operacion="2026-12-16 14:35:00",
            banco="YAPE", banco_destino="BCP", archivo="ctrl.jpg", mime="image/jpeg",
            tamano=len(jpg_bytes), sha256="ctrl123", contenido=jpg_bytes,
        )
        db.session.add(c)
        db.session.commit()
        cid = c.id

        # 1. Al confirmar comprobante, se envía automáticamente a SubirComprobante.php y queda PENDIENTE_REVISION con id_pago_padre=12
        comp_mod._enviar_confirmacion_final(c.telefono, c)
        c_ref = db.session.get(Comprobante, cid)
        assert c_ref.id_pago_padre == 12
        assert c_ref.estado == "pendiente"
        assert c_ref.recaudo_estado == "PENDIENTE_REVISION"

    # 2. Webhook sin token -> 401
    assert client.post("/api/webhooks/recaudo/comprobante", json={"id_pago_padre": 12, "evento": "aprobado"}).status_code == 401

    # 3. Secretaría aprueba en control.mariategui.edu.pe -> Webhook actualiza a aprobado y envía PDF por WhatsApp
    sent.clear()
    r_ok = client.post(
        "/api/webhooks/recaudo/comprobante",
        headers={"Authorization": "Bearer secret-webhook-recaudo"},
        json={
            "evento": "aprobado",
            "id_pago_padre": 12,
            "id_recaudo_h": 13275,
            "boleta_numero": "B001-00009999",
            "estudiante": "PEREZ GOMEZ JUAN",
            "total_monto": 350,
            "pdf_nombre_archivo": "B001-00009999.pdf",
            "pdf_base64": fake_pdf_b64,
            "revisado_por": "secretaria_ana",
        },
    )
    assert r_ok.status_code == 200
    body_ok = r_ok.get_json()
    assert body_ok["success"] is True and body_ok["estado"] == "aprobado" and body_ok["boleta_numero"] == "B001-00009999"
    assert any(m.get("type") == "document" and m["document"]["id"] == "MEDIA_PDF_9999" for m in sent)

    # 4. Reintento idempotente del mismo webhook -> no reenvía mensaje duplicado
    sent.clear()
    r_dup = client.post(
        "/api/webhooks/recaudo/comprobante",
        headers={"Authorization": "Bearer secret-webhook-recaudo"},
        json={"evento": "aprobado", "id_pago_padre": 12},
    )
    assert r_dup.status_code == 200 and r_dup.get_json()["duplicado"] is True
    assert len(sent) == 0

    # 5. Caso desaprobación / rechazo por secretaría -> actualiza a rechazado y avisa al padre por WhatsApp
    with app.app_context():
        c2 = Comprobante(
            telefono="51988112201", dni_estudiante="78744421", id_pago_padre=13,
            archivo="ctrl2.jpg", mime="image/jpeg", tamano=10, sha256="ctrl124",
        )
        db.session.add(c2)
        db.session.commit()
        cid2 = c2.id

    sent.clear()
    r_rej = client.post(
        "/api/webhooks/recaudo/comprobante",
        headers={"Authorization": "Bearer secret-webhook-recaudo"},
        json={"evento": "desaprobado", "id_pago_padre": 13, "motivo": "Monto no coincide con el estado de cuenta"},
    )
    assert r_rej.status_code == 200 and r_rej.get_json()["estado"] == "rechazado"
    assert any("Monto no coincide" in str(m) for m in sent)
    with app.app_context():
        assert db.session.get(Comprobante, cid2).estado == "rechazado"
