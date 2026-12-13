"""
Motor de Call Center Omnicanal:
  - Presencia en tiempo real de asesores (disponible / ocupado / no_molestar / desconectado) con heartbeat.
  - Horarios Lunes a Domingo configurables por empresa en /admin/ia (Empresa.horario_json).
  - Regla "Presencia Primero": si hay asesores en VERDE disponibles con cupo, se atiende en vivo
    incluso fuera del horario regular (campañas fuertes de fin de semana o noche).
  - Trazabilidad de eventos en el historial (cola, toma, transferencia, cierre) y métricas por asesor.
"""
import json
import logging
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func

from config import Config
from .models import Cita, Empresa, EventoAtencion, Lead, Mensaje, Usuario, UsuarioSistema, db, utcnow

logger = logging.getLogger(__name__)

ESTADOS_PRESENCIA = ("disponible", "ocupado", "no_molestar", "desconectado")
HEARTBEAT_TTL_SECONDS = 180  # 3 min sin heartbeat => desconectado automáticamente

DIAS_SEMANA = [
    ("0", "Lunes"),
    ("1", "Martes"),
    ("2", "Miércoles"),
    ("3", "Jueves"),
    ("4", "Viernes"),
    ("5", "Sábado"),
    ("6", "Domingo"),
]


def _ahora_local(ahora_local=None):
    if ahora_local is not None:
        return ahora_local
    try:
        tz = ZoneInfo(Config.APP_TIMEZONE)
    except Exception:
        tz = None
    return datetime.now(tz)


def horario_por_defecto():
    """Devuelve la matriz Lunes-Domingo por defecto según ATENCION_DIAS/HORA_INICIO/HORA_FIN."""
    ini = f"{Config.ATENCION_HORA_INICIO:02d}:00"
    fin = f"{Config.ATENCION_HORA_FIN:02d}:00"
    return {
        str(d): {"activo": d in Config.ATENCION_DIAS, "inicio": ini, "fin": fin}
        for d in range(7)
    }


def parsear_horarios_empresa(emp):
    """Devuelve dict {'0'..'6': {'activo': bool, 'inicio': 'HH:MM', 'fin': 'HH:MM'}}."""
    base = horario_por_defecto()
    raw = (getattr(emp, "horario_json", "") or "").strip() if emp else ""
    if not raw:
        return base
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return base
    except ValueError:
        return base
    out = {}
    for d in range(7):
        k = str(d)
        item = parsed.get(k) if isinstance(parsed.get(k), dict) else base[k]
        out[k] = {
            "activo": bool(item.get("activo", False)),
            "inicio": str(item.get("inicio") or "08:00")[:5],
            "fin": str(item.get("fin") or "18:00")[:5],
        }
    return out


_DIAS_NOMBRES_NORM = ("lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo")


def es_cita_para_hoy(cita, ahora_local=None):
    """Determina si una cita pendiente/confirmada toca llamar HOY (o está atrasada y sigue abierta)."""
    if not cita or cita.estado not in ("pendiente", "confirmada"):
        return False
    dt = _ahora_local(ahora_local)
    hoy = dt.date()
    raw = f"{cita.fecha_preferida or ''} {cita.franja or ''}".strip().lower()
    raw_sin_tildes = (
        raw.replace("á", "a").replace("é", "e").replace("í", "i").replace("ó", "o").replace("ú", "u")
    )
    if not raw_sin_tildes:
        return True

    # 1) Fecha explícita YYYY-MM-DD o DD/MM/YYYY (hoy o vencida)
    m_iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", raw_sin_tildes)
    if m_iso:
        try:
            f = datetime(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))).date()
            return f <= hoy
        except ValueError:
            pass
    m_lat = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", raw_sin_tildes)
    if m_lat:
        try:
            f = datetime(int(m_lat.group(3)), int(m_lat.group(2)), int(m_lat.group(1))).date()
            return f <= hoy
        except ValueError:
            pass

    # 2) Palabras clave directas del flujo guiado
    if any(k in raw_sin_tildes for k in ("hoy", "ahora", "inmediato", "proximo dia habil")):
        return True

    # 3) "mañana": toca hoy si la cita se creó ayer o antes
    if "manana" in raw_sin_tildes and "hoy" not in raw_sin_tildes and "9am" not in raw_sin_tildes and "9-12" not in raw_sin_tildes:
        if cita.creado_en:
            creado_fecha = cita.creado_en.date()
            return creado_fecha < hoy
        return False

    # 4) Nombre del día de la semana (ej. "sabado", "lunes")
    dia_hoy = _DIAS_NOMBRES_NORM[dt.weekday()]
    if dia_hoy in raw_sin_tildes:
        return True
    if any(d in raw_sin_tildes for d in _DIAS_NOMBRES_NORM):
        return False

    # 5) Cualquier otra cita abierta creada hoy o antes (ej. solo puso "Tarde 2pm - 6pm")
    return True


def citas_para_hoy(usuario_sistema=None, ahora_local=None):
    """Devuelve las citas pendientes/confirmadas que toca llamar HOY, filtradas por rol/empresa."""
    q = Cita.query.filter(Cita.estado.in_(("pendiente", "confirmada")))
    if usuario_sistema and usuario_sistema.rol == "callcenter":
        if getattr(usuario_sistema, "empresa_id", None):
            q = q.filter((Cita.empresa_id == usuario_sistema.empresa_id) | (Cita.empresa_id.is_(None)))
        q = q.filter((Cita.asignado_a == usuario_sistema.username) | (Cita.asignado_a.is_(None)) | (Cita.asignado_a == ""))
    abiertas = q.order_by(Cita.creado_en.asc()).limit(200).all()
    return [c for c in abiertas if es_cita_para_hoy(c, ahora_local=ahora_local)]



def _hora_a_minutos(hhmm, default_min):
    try:
        h, m = str(hhmm or "").split(":", 1)
        return int(h) * 60 + int(m)
    except Exception:
        return default_min


def en_horario_empresa(empresa_id=None, ahora_local=None):
    """Evalúa si ahora_local está dentro del horario L-D configurado para la empresa (o global)."""
    dt = _ahora_local(ahora_local)
    emp = db.session.get(Empresa, empresa_id) if empresa_id else None
    horarios = parsear_horarios_empresa(emp)
    dia_cfg = horarios.get(str(dt.weekday()))
    if not dia_cfg or not dia_cfg.get("activo"):
        return False
    ahora_min = dt.hour * 60 + dt.minute
    ini_min = _hora_a_minutos(dia_cfg.get("inicio"), Config.ATENCION_HORA_INICIO * 60)
    fin_min = _hora_a_minutos(dia_cfg.get("fin"), Config.ATENCION_HORA_FIN * 60)
    return ini_min <= ahora_min < fin_min


def formatear_horario_empresa(empresa_id=None):
    """Genera texto legible del horario L-D para mostrarlo al usuario cuando no hay asesores en línea."""
    emp = db.session.get(Empresa, empresa_id) if empresa_id else None
    if emp and not (emp.horario_json or "").strip() and (emp.horario_atencion or "").strip():
        return emp.horario_atencion.strip()
    horarios = parsear_horarios_empresa(emp)
    activos = []
    for clave, nombre in DIAS_SEMANA:
        cfg = horarios.get(clave, {})
        if cfg.get("activo"):
            activos.append((nombre[:3], f"{cfg.get('inicio', '08:00')}–{cfg.get('fin', '18:00')}"))
    if not activos:
        return (emp.horario_atencion if emp and emp.horario_atencion else "Lunes a Viernes 08:00–18:00")
    # Agrupar días consecutivos con el mismo horario
    grupos = []
    for dia, rango in activos:
        if grupos and grupos[-1][2] == rango:
            grupos[-1][1] = dia
        else:
            grupos.append([dia, dia, rango])
    partes = [f"{a} a {b}: {r}" if a != b else f"{a}: {r}" for a, b, r in grupos]
    return " · ".join(partes)


def estado_presencia_efectivo(u, ahora_utc=None):
    """Devuelve el estado real del asesor: solo está en línea si tiene sesión activa (heartbeat reciente)."""
    if not u or not u.activo:
        return "desconectado"
    est = (getattr(u, "estado_presencia", None) or "").strip().lower()
    if est not in ESTADOS_PRESENCIA or est == "desconectado":
        return "desconectado"
    hb = getattr(u, "ultimo_heartbeat", None)
    if hb is None:
        return "desconectado"
    now = ahora_utc or utcnow()
    if (now - hb).total_seconds() > HEARTBEAT_TTL_SECONDS:
        return "desconectado"
    if not getattr(u, "en_linea", True) and est == "disponible":
        return "no_molestar"
    return est


def listar_equipo_callcenter(empresa_id=None):
    """Lista asesores activos (callcenter/supervisor/admin) con su presencia real y carga actual de chats."""
    agentes = UsuarioSistema.query.filter(
        UsuarioSistema.activo.is_(True),
        UsuarioSistema.rol.in_(("callcenter", "supervisor", "admin")),
    ).order_by(UsuarioSistema.username.asc()).all()

    cargas_raw = db.session.query(Usuario.asignado_a, func.count(Usuario.id)).filter(
        Usuario.estado_chat == "atendido",
        Usuario.asignado_a.isnot(None),
    ).group_by(Usuario.asignado_a).all()
    cargas = {u: int(c) for u, c in cargas_raw}

    now = utcnow()
    lista = []
    for u in agentes:
        if empresa_id and u.rol == "callcenter" and u.empresa_id and u.empresa_id != empresa_id:
            continue
        est = estado_presencia_efectivo(u, ahora_utc=now)
        activos = cargas.get(u.username, 0)
        cupo = int(u.max_chats or 10)
        lista.append({
            "username": u.username,
            "nombre": u.nombre_completo or u.username,
            "rol": u.rol,
            "empresa_id": u.empresa_id,
            "estado": est,
            "chats_activos": activos,
            "max_chats": cupo,
            "puede_tomar": est == "disponible" and activos < cupo,
        })
    return lista


def evaluar_disponibilidad(empresa_id=None, ahora_local=None):
    """Regla 'Presencia Primero':
      - Si hay >= 1 asesor en VERDE (disponible) con cupo -> modo='disponible' (incluso fuera de horario).
      - Si hay 0 disponibles pero estamos en horario y hay asesores en 🟡 ocupado / llenos -> modo='ocupados'.
      - En cualquier otro caso -> modo='fuera_horario'.
    """
    equipo = listar_equipo_callcenter(empresa_id=empresa_id)
    # Priorizamos asesores callcenter; si hay admins/supervisores en verde también cuentan.
    disponibles = [a for a in equipo if a["puede_tomar"]]
    ocupados = [a for a in equipo if a["estado"] in ("disponible", "ocupado") and not a["puede_tomar"]]
    en_hor = en_horario_empresa(empresa_id=empresa_id, ahora_local=ahora_local)
    horario_txt = formatear_horario_empresa(empresa_id=empresa_id)

    if disponibles:
        modo = "disponible"
    elif en_hor and ocupados:
        modo = "ocupados"
    elif en_hor:
        modo = "sin_asesores"
    else:
        modo = "fuera_horario"

    return {
        "modo": modo,
        "en_horario": en_hor,
        "cantidad_disponibles": len(disponibles),
        "cantidad_ocupados": len(ocupados),
        "disponibles": disponibles,
        "horario_texto": horario_txt,
    }


def registrar_evento_chat(
    tel,
    texto_timeline,
    tipo_evento=None,
    asesor_origen=None,
    asesor_destino=None,
    empresa_id=None,
    espera_segundos=None,
    duracion_segundos=None,
    nota="",
):
    """Inserta un evento visible en el historial público del chat y lo registra en EventoAtencion."""
    db.session.add(Mensaje(
        telefono=str(tel),
        nombre="Sistema",
        contenido=texto_timeline,
        direccion="EVENTO",
        es_interno=True,
    ))
    if tipo_evento:
        db.session.add(EventoAtencion(
            telefono=str(tel),
            empresa_id=empresa_id,
            tipo=tipo_evento,
            asesor_origen=asesor_origen,
            asesor_destino=asesor_destino,
            espera_segundos=espera_segundos,
            duracion_segundos=duracion_segundos,
            nota=(nota or "")[:300],
        ))


def resumen_rendimiento_asesores(dias=30):
    """Métricas de rendimiento Call Center por asesor para /dashboard y exportación CSV."""
    desde = utcnow() - timedelta(days=max(1, int(dias or 30)))
    equipo = listar_equipo_callcenter()
    por_user = {
        a["username"]: {
            **a,
            "tomados": 0,
            "transferidos_env": 0,
            "transferidos_rec": 0,
            "liberados": 0,
            "espera_prom_seg": 0,
            "duracion_prom_seg": 0,
            "csat_prom": None,
            "_esperas": [],
            "_duraciones": [],
        }
        for a in equipo
    }

    evs = EventoAtencion.query.filter(EventoAtencion.creado_en >= desde).all()
    for ev in evs:
        if ev.tipo == "tomado" and ev.asesor_destino in por_user:
            d = por_user[ev.asesor_destino]
            d["tomados"] += 1
            if ev.espera_segundos is not None:
                d["_esperas"].append(int(ev.espera_segundos))
        elif ev.tipo == "transferido":
            if ev.asesor_origen in por_user:
                por_user[ev.asesor_origen]["transferidos_env"] += 1
            if ev.asesor_destino in por_user:
                por_user[ev.asesor_destino]["transferidos_rec"] += 1
        elif ev.tipo == "liberado" and ev.asesor_origen in por_user:
            d = por_user[ev.asesor_origen]
            d["liberados"] += 1
            if ev.duracion_segundos is not None:
                d["_duraciones"].append(int(ev.duracion_segundos))

    csat_rows = db.session.query(Lead.asignado_a, func.avg(Lead.csat)).filter(
        Lead.asignado_a.isnot(None),
        Lead.csat.isnot(None),
        Lead.creado_en >= desde,
    ).group_by(Lead.asignado_a).all()
    for uname, avg_c in csat_rows:
        if uname in por_user and avg_c is not None:
            por_user[uname]["csat_prom"] = round(float(avg_c), 2)

    out = []
    for d in por_user.values():
        esp = d.pop("_esperas")
        dur = d.pop("_duraciones")
        d["espera_prom_seg"] = int(sum(esp) / len(esp)) if esp else 0
        d["duracion_prom_seg"] = int(sum(dur) / len(dur)) if dur else 0
        out.append(d)
    return out


_DIAS_NOMBRES_NORM = ("lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo")


def es_cita_para_hoy(cita, ahora_local=None):
    """Determina si una cita pendiente/confirmada toca llamar HOY (o está atrasada y sigue abierta)."""
    if not cita or cita.estado not in ("pendiente", "confirmada"):
        return False
    dt = _ahora_local(ahora_local)
    hoy = dt.date()
    raw = f"{cita.fecha_preferida or ''} {cita.franja or ''}".strip().lower()
    raw_sin_tildes = (
        raw.replace("á", "a").replace("é", "e").replace("í", "i").replace("ó", "o").replace("ú", "u")
    )
    if not raw_sin_tildes:
        return True

    # 1) Fecha explícita YYYY-MM-DD o DD/MM/YYYY (hoy o vencida)
    m_iso = re.search(r"(\d{4})-(\d{2})-(\d{2})", raw_sin_tildes)
    if m_iso:
        try:
            f = datetime(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))).date()
            return f <= hoy
        except ValueError:
            pass
    m_lat = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", raw_sin_tildes)
    if m_lat:
        try:
            f = datetime(int(m_lat.group(3)), int(m_lat.group(2)), int(m_lat.group(1))).date()
            return f <= hoy
        except ValueError:
            pass

    # 2) Palabras clave directas del flujo guiado
    if any(k in raw_sin_tildes for k in ("hoy", "ahora", "inmediato", "proximo dia habil")):
        return True

    # 3) "mañana": toca hoy si la cita se creó ayer o antes
    if "manana" in raw_sin_tildes and "hoy" not in raw_sin_tildes and "9am" not in raw_sin_tildes and "9-12" not in raw_sin_tildes:
        if cita.creado_en:
            creado_fecha = cita.creado_en.date()
            return creado_fecha < hoy
        return False

    # 4) Nombre del día de la semana (ej. "sabado", "lunes")
    dia_hoy = _DIAS_NOMBRES_NORM[dt.weekday()]
    if dia_hoy in raw_sin_tildes:
        return True
    if any(d in raw_sin_tildes for d in _DIAS_NOMBRES_NORM):
        return False

    # 5) Cualquier otra cita abierta creada hoy o antes (ej. solo puso "Tarde 2pm - 6pm")
    return True


def citas_para_hoy(usuario_sistema=None, ahora_local=None):
    """Devuelve las citas pendientes/confirmadas que toca llamar HOY, filtradas por rol/empresa."""
    q = Cita.query.filter(Cita.estado.in_(("pendiente", "confirmada")))
    if usuario_sistema and usuario_sistema.rol == "callcenter":
        if getattr(usuario_sistema, "empresa_id", None):
            q = q.filter((Cita.empresa_id == usuario_sistema.empresa_id) | (Cita.empresa_id.is_(None)))
        q = q.filter((Cita.asignado_a == usuario_sistema.username) | (Cita.asignado_a.is_(None)) | (Cita.asignado_a == ""))
    abiertas = q.order_by(Cita.creado_en.asc()).limit(200).all()
    return [c for c in abiertas if es_cita_para_hoy(c, ahora_local=ahora_local)]

