"""Tests del flujo inteligente de Comprobantes: PeriodosEstudiante -> Cuotas Pendientes -> Solo JPG -> Análisis IA -> /admin/comprobantes."""
import app.flujos.comprobante as comp_mod
from app import bot_logic, endpoints_client as ep_cli, ia_gemini
from app.models import ApiEndpoint, Comprobante, db
from config import Config
from tests.conftest import login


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
