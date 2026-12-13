"""Tests de las 5 mejoras productivas:
1. Cola Redis del /webhook (encolar, procesar, reintentos y dead-letter con mock de Redis)
2. Recordatorio automático de citas de hoy en timers.py
3. Filtro por empresa en /dashboard y /admin/comprobantes
4. Retención/purga de datos antiguos en manage.py purge_old
"""
from datetime import datetime, timedelta

import manage
from app import callcenter, timers, webhook_queue
from app.models import AuditoriaAdmin, Cita, Comprobante, Empresa, Mensaje, Usuario, db, utcnow
from config import Config
from tests.conftest import login


class _FakeRedis:
    def __init__(self):
        self.lists = {}

    def rpush(self, key, val):
        self.lists.setdefault(key, []).append(val)
        return len(self.lists[key])

    def blpop(self, key, timeout=0):
        arr = self.lists.get(key) or []
        if not arr:
            return None
        return (key, arr.pop(0))


def test_webhook_queue_redis_encolar_reintento_y_deadletter(app, monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(Config, "WEBHOOK_QUEUE_REDIS_URL", "redis://fake:6379/0")
    monkeypatch.setattr(Config, "WEBHOOK_QUEUE_MAX_RETRIES", 1)
    monkeypatch.setattr(webhook_queue, "_get_client", lambda: fake)

    assert webhook_queue.encolar_webhook("51900112233", "hola", "", "Ana", "text") is True
    assert len(fake.lists[webhook_queue.QUEUE_KEY]) == 1

    # Procesamiento exitoso
    procesados = []
    assert webhook_queue.procesar_uno(app, lambda *a: procesados.append(a)) is True
    assert len(procesados) == 1 and procesados[0][1] == "51900112233"

    # Fallo persistente -> reintenta 1 vez y luego va a dead-letter
    webhook_queue.encolar_webhook("51900112244", "boom", "", "Luis", "text")

    def _fail(*a):
        raise RuntimeError("Error temporal Gemini 429")

    webhook_queue.procesar_uno(app, _fail)  # intento 1 -> reencola
    assert len(fake.lists.get(webhook_queue.QUEUE_KEY, [])) == 1
    assert len(fake.lists.get(webhook_queue.DEADLETTER_KEY, [])) == 0
    webhook_queue.procesar_uno(app, _fail)  # intento 2 (> max_retries=1) -> dead-letter
    assert len(fake.lists.get(webhook_queue.DEADLETTER_KEY, [])) == 1


def test_recordatorio_automatico_citas_en_timers(app, sent, monkeypatch):
    monkeypatch.setattr(Config, "CITAS_AUTO_RECORDATORIO_ENABLED", True)
    monkeypatch.setattr(callcenter, "_ahora_local", lambda a=None: datetime(2026, 12, 13, 10, 0))
    with app.app_context():
        c = Cita(
            telefono="51955443322",
            nombre="Carlos Padre",
            fecha_preferida="Hoy / Mañana",
            franja="Tarde (2pm - 6pm)",
            estado="pendiente",
            recordatorio_enviado=False,
            creado_en=utcnow() - timedelta(hours=3),
        )
        db.session.add(c)
        db.session.commit()
        cid = c.id

        sent.clear()
        stats = timers.ejecutar_ciclo_timers()
        assert stats["recordatorios_citas"] == 1
        assert any("Carlos Padre" in str(m) and "recordamos tu llamada/cita" in str(m) for m in sent)
        c_ok = db.session.get(Cita, cid)
        assert c_ok.recordatorio_enviado is True and c_ok.estado == "confirmada"


def test_filtro_por_empresa_dashboard_y_comprobantes(app, client):
    with app.app_context():
        e1 = Empresa(clave="emp_a", nombre_comercial="Colegio Comas", activo=True)
        e2 = Empresa(clave="emp_b", nombre_comercial="Instituto Sur", activo=True)
        db.session.add_all([e1, e2])
        db.session.commit()
        db.session.add(Comprobante(
            telefono="51911111111", dni_estudiante="11111111", estudiante_nombre="Alumno Comas",
            periodo_nombre="2026-I - Colegio Comas", cuota_nombre="Marzo", monto="S/ 300",
            archivo="a.jpg", mime="image/jpeg", tamano=100, sha256="s1",
        ))
        db.session.add(Comprobante(
            telefono="51922222222", dni_estudiante="22222222", estudiante_nombre="Alumno Sur",
            periodo_nombre="2026-I - Instituto Sur", cuota_nombre="Marzo", monto="S/ 400",
            archivo="b.jpg", mime="image/jpeg", tamano=100, sha256="s2",
        ))
        db.session.commit()
        e1_id = e1.id

    login(client)
    assert client.get(f"/dashboard?empresa_id={e1_id}").status_code == 200
    html_comp = client.get(f"/admin/comprobantes?empresa_id={e1_id}").get_data(as_text=True)
    assert "Alumno Comas" in html_comp
    assert "Alumno Sur" not in html_comp


def test_purge_old_retencion_bd(app):
    with app.app_context():
        viejo = utcnow() - timedelta(days=220)
        reciente = utcnow() - timedelta(days=5)
        db.session.add_all([
            Mensaje(telefono="51900000001", nombre="Viejo", contenido="old", direccion="ENTRADA", fecha=viejo),
            Mensaje(telefono="51900000001", nombre="Nuevo", contenido="new", direccion="ENTRADA", fecha=reciente),
            AuditoriaAdmin(usuario="admin", accion="test", detalle="old", creado_en=viejo),
        ])
        db.session.commit()

        res = manage.purge_old(days=180)
        assert res["mensajes"] == 1
        assert res["auditoria_admin"] == 1
        assert Mensaje.query.count() == 1
