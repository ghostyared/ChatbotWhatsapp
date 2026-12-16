"""
Flujo guiado de envío de comprobante de pago:
  1. DNI del estudiante -> consulta PeriodosEstudiante.php (si está activo)
  2. Selección de PERIODO
  3. Consulta ConsultarPagos.php -> filtra y muestra SOLO cuotas PENDIENTES (nunca canceladas)
  4. Imagen JPG/JPEG únicamente (NO PDF) -> analiza con IA multimodal (Número de Operación, Fecha/Hora, Banco, Monto)
  5. Si falta algún dato obligatorio, rechaza con detalle; si cumple todo, guarda en BD para contabilidad.
"""
import base64
import hashlib
import json
import logging
import os
import re
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from config import Config
from .. import endpoints_client as ep_cli, ia_gemini
from ..models import Comprobante, RespuestaBot, db
from ..services import MediaError, descargar_media, enviar_botones, enviar_documento, enviar_lista, enviar_texto, subir_media
from . import estado

logger = logging.getLogger(__name__)

# Solo imágenes JPG / JPEG (firma binaria real; NO se aceptan PDFs)
TIPOS = {
    b"\xff\xd8\xff": ("image/jpeg", ".jpg"),
}

ESTADOS_CANCELADOS = ("PAGADO", "PAGADA", "CANCELADO", "CANCELADA", "ANULADO", "ANULADA", "EXONERADO")


def _detectar(data):
    for firma, tipo in TIPOS.items():
        if data.startswith(firma):
            return tipo
    return None


def _pick_ci(d, *claves, default=None):
    if not isinstance(d, dict):
        return default
    mapa = {k.lower(): v for k, v in d.items()}
    for c in claves:
        v = mapa.get(c.lower())
        if v is not None and str(v).strip() != "":
            return v
    return default


def _parse_monto(valor):
    """Convierte 'S/ 350.00', '350,50' o float/int en float redondeado a 2 decimales."""
    if isinstance(valor, (int, float)):
        return round(float(valor), 2)
    txt = str(valor or "").strip()
    if not txt:
        return 0.0
    m = re.search(r"(\d[\d,\.]*)", txt)
    if not m:
        return 0.0
    num = m.group(1)
    if "," in num and "." in num:
        num = num.replace(",", "")
    elif "," in num:
        partes = num.split(",")
        num = num.replace(",", ".") if len(partes[-1]) in (1, 2) else num.replace(",", "")
    try:
        return round(float(num), 2)
    except ValueError:
        return 0.0


_MESES_ES = {
    "ene": "01", "enero": "01", "feb": "02", "febrero": "02", "mar": "03", "marzo": "03",
    "abr": "04", "abril": "04", "may": "05", "mayo": "05", "jun": "06", "junio": "06",
    "jul": "07", "julio": "07", "ago": "08", "agosto": "08", "sep": "09", "set": "09",
    "septiembre": "09", "setiembre": "09", "oct": "10", "octubre": "10",
    "nov": "11", "noviembre": "11", "dic": "12", "diciembre": "12",
}


def _normalizar_banco(nombre, default=""):
    """Normaliza nombres de bancos/billeteras de Perú a códigos cortos estándar para Recaudo."""
    txt = re.sub(r"\s+", " ", str(nombre or "").strip()).upper()
    if not txt:
        return default
    for patron, codigo in (
        ("YAPE", "YAPE"),
        ("PLIN", "PLIN"),
        ("CREDITO", "BCP"),
        ("CRÉDITO", "BCP"),
        ("BCP", "BCP"),
        ("BBVA", "BBVA"),
        ("CONTINENTAL", "BBVA"),
        ("INTERBANK", "INTERBANK"),
        ("SCOTIA", "SCOTIABANK"),
        ("NACION", "BN"),
        ("NACIÓN", "BN"),
        ("BIF", "BANBIF"),
        ("PICHINCHA", "PICHINCHA"),
    ):
        if patron in txt:
            return codigo
    return txt[:80]


def _normalizar_fecha_hora(valor):
    """Normaliza fechas de vouchers peruanos (incluyendo meses en español de Yape/Plin) a 'YYYY-MM-DD HH:MM:SS'."""
    txt = re.sub(r"\s+", " ", str(valor or "").strip())
    if not txt:
        return datetime.now(ZoneInfo(Config.APP_TIMEZONE)).strftime("%Y-%m-%d %H:%M:%S")
    txt_norm = re.sub(r"\ba\.?\s*m\.?\b", "AM", txt, flags=re.I)
    txt_norm = re.sub(r"\bp\.?\s*m\.?\b", "PM", txt_norm, flags=re.I)
    # Reemplazar formatos tipo "01 dic. 2026 | 12:43 PM", "13 dic. 2026 - 02:35 PM" o "13 de diciembre de 2026 14:35"
    m_es = re.search(
        r"(\d{1,2})\s*(?:de\s+)?([a-záéíóú]+)\.?\s*(?:de\s+)?(\d{4})(?:\s*[-–,|·/]?\s*(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?))?",
        txt_norm, flags=re.I,
    )
    if m_es:
        mes = _MESES_ES.get(m_es.group(2).lower())
        if mes:
            hora = (m_es.group(4) or "00:00:00").strip()
            txt_norm = f"{int(m_es.group(1)):02d}/{mes}/{m_es.group(3)} {hora}".strip()
    formatos = (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y %H:%M",
        "%d/%m/%Y %I:%M:%S %p",
        "%d/%m/%Y %I:%M %p",
        "%d-%m-%Y %I:%M %p",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%d/%m/%Y",
        "%Y-%m-%d",
    )
    for fmt in formatos:
        try:
            dt = datetime.strptime(txt_norm, fmt)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return datetime.now(ZoneInfo(Config.APP_TIMEZONE)).strftime("%Y-%m-%d %H:%M:%S")


def _extraer_cuotas_pendientes(data):
    """Extrae SOLO cuotas pendientes/vencidas de ConsultarPagos.php (excluye canceladas/pagadas)."""
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = []
        for k in ("cuotas", "pagos", "deudas", "cronograma", "detalle", "items", "data", "resultado"):
            v = _pick_ci(data, k)
            if isinstance(v, list):
                items = v
                break
    else:
        items = []

    moneda = str(_pick_ci(data, "moneda", "simbolo", default="S/")).strip() or "S/"
    pendientes = []
    for idx, it in enumerate(items, 1):
        if not isinstance(it, dict):
            continue
        est_raw = _pick_ci(it, "estado", "situacion", "estadopago", "status")
        pag_flag = _pick_ci(it, "pagado", "cancelado")
        if est_raw is None and pag_flag is not None:
            est_txt = "CANCELADO" if str(pag_flag).lower() in ("1", "true", "si", "sí") else "PENDIENTE"
        else:
            est_txt = str(est_raw or "PENDIENTE").strip().upper()

        if est_txt in ESTADOS_CANCELADOS:
            continue

        concepto = str(_pick_ci(
            it, "nombrecuota", "concepto", "descripcion", "nombreconcepto", "cuota", "detalle", "mes", "tipopago",
            default=f"Cuota {idx}",
        )).strip()
        id_cuota_raw = _pick_ci(it, "idcuota", "id_cuota", "idcuotapago", "id")
        try:
            id_cuota = int(id_cuota_raw) if id_cuota_raw is not None and str(id_cuota_raw).strip().isdigit() else None
        except (TypeError, ValueError):
            id_cuota = None
        monto = _pick_ci(it, "deudapendiente", "montocancelar", "montopendiente", "montopagar", "saldo", "monto", "importe", "deuda", "total", default="")
        mora_raw = _pick_ci(it, "mora", "montomora", "interes", default=0)
        mora_num = _parse_monto(mora_raw)
        venc = str(_pick_ci(it, "fechafinalpago", "fechavencimiento", "fecha_vencimiento", "vencimiento", default="")).strip()[:10]
        pendientes.append({
            "id_cuota": id_cuota,
            "concepto": concepto[:120],
            "monto": f"{moneda} {monto}" if str(monto).strip() else "",
            "mora": mora_num,
            "vencimiento": venc,
            "estado": est_txt,
        })
    return pendientes


def _pedir_cuotas_para_periodo(ctx, st, d, sel):
    """Consulta ConsultarPagos.php para el periodo elegido y muestra solo cuotas pendientes."""
    ep_pagos = ep_cli.obtener_endpoint("consultar_pagos", solo_activo=True)
    if not ep_pagos:
        estado.avanzar(st, "archivo", periodo_nombre=f"{sel.get('NombrePeriodo', '')} - {sel.get('NombreEmpresa', '')}".strip(" -"), cuota_nombre="")
        _pedir_imagen(ctx)
        return

    res = ep_cli.ejecutar(ep_pagos, {
        "IdEstudiante": sel.get("IdEstudiante") or d.get("IdEstudiante") or 0,
        "IdPeriodo": sel.get("IdPeriodo") or 0,
        "IdEmpresa": sel.get("IdEmpresa") or 0,
        "IdCarrera": sel.get("IdCarrera") or 0,
        "IdCiclo": sel.get("IdCiclo") or 0,
        "dni": d.get("dni", ""),
    })
    periodo_txt = f"{sel.get('NombrePeriodo', '')} - {sel.get('NombreEmpresa', '')}".strip(" -")
    if not res["ok"] or res["data"] is None:
        estado.avanzar(st, "archivo", periodo_nombre=periodo_txt, cuota_nombre="")
        _pedir_imagen(ctx)
        return

    pendientes = _extraer_cuotas_pendientes(res["data"])
    if not pendientes:
        estado.terminar(ctx.tel)
        enviar_botones(
            ctx.tel,
            f"✅ El estudiante *{d.get('estudiante_nombre', '')}* no registra cuotas pendientes en *{periodo_txt}*.",
            [("comp_enviar", "🔁 Otro DNI / Periodo"), ("CMD_MAIN_MENU", "🏠 Menú Principal")],
        )
        return

    estado.avanzar(st, "cuota", periodo_nombre=periodo_txt, cuotas=pendientes)
    filas = [
        (f"comp_cuota:{i}", c["concepto"][:24], f"{c['monto']} · {c['estado']} {('· Vence ' + c['vencimiento']) if c['vencimiento'] else ''}"[:72])
        for i, c in enumerate(pendientes[:10])
    ]
    enviar_lista(
        ctx.tel,
        f"📋 *Cuotas pendientes — {periodo_txt}*\n\nSelecciona la *cuota* a la que corresponde tu comprobante de pago:",
        "Elegir cuota",
        filas,
        "Cuotas pendientes",
    )


def _pedir_imagen(ctx, cuota_txt=""):
    cab = f"Cuota seleccionada: *{cuota_txt}*\n\n" if cuota_txt else ""
    enviar_texto(
        ctx.tel,
        f"{cab}📸 Envía la *imagen del comprobante de pago* únicamente en formato *JPG / JPEG* (no se aceptan PDFs, máx. {Config.COMPROBANTE_MAX_MB} MB).\n\n"
        "Asegúrate de que en la imagen se lean claramente:\n"
        "• *Número de operación*\n• *Fecha y hora*\n• *Banco*\n• *Monto*",
    )


def iniciar(ctx):
    intro = RespuestaBot.query.filter_by(clave="comp_enviar").first()
    if intro and intro.texto:
        enviar_texto(ctx.tel, intro.texto)
    estado.iniciar(ctx.tel, "comprobante", "dni")
    enviar_texto(ctx.tel, "Escribe el *DNI del estudiante* al que corresponde el pago (solo números).")


def continuar(ctx, st):
    d = estado.datos(st)

    if st.paso == "dni":
        dni = (ctx.txt or "").strip() if ctx.tipo == "text" else ""
        if not (dni.isdigit() and len(dni) in Config.ID_LENGTHS):
            # Si el usuario escribió una pregunta o frase normal (cambió de tema), salir del flujo en vez de atraparlo pidiendo DNI
            palabras = [p for p in dni.split() if any(ch.isalpha() for ch in p)]
            if ctx.tipo == "text" and (len(palabras) >= 2 or "?" in dni or "¿" in dni):
                estado.terminar(ctx.tel)
                return False
            largos = " o ".join(str(n) for n in Config.ID_LENGTHS)
            enviar_texto(ctx.tel, f"El DNI debe tener {largos} dígitos y solo números. Inténtalo de nuevo o escribe *cancelar*.")
            return True

        ep_per = ep_cli.obtener_endpoint("periodos_estudiante", solo_activo=True)
        if ep_per:
            res = ep_cli.ejecutar(ep_per, {"dni": dni})
            data = res.get("data") if (res.get("ok") and isinstance(res.get("data"), dict)) else {}
            est = data.get("estudiante") if isinstance(data.get("estudiante"), dict) else {}
            periodos_raw = data.get("periodos") if isinstance(data.get("periodos"), list) else []
            if data.get("success") and est and periodos_raw:
                est_nombre = str(est.get("NombreCompleto") or "").strip()[:160]
                periodos = [
                    {
                        "IdEstudiante": p.get("IdEstudiante") or est.get("IdEstudiante"),
                        "IdEmpresa": p.get("IdEmpresa"),
                        "NombreEmpresa": str(p.get("NombreEmpresa") or "").strip(),
                        "IdPeriodo": p.get("IdPeriodo"),
                        "NombrePeriodo": str(p.get("NombrePeriodo") or "").strip(),
                        "IdCarrera": p.get("IdCarrera"),
                        "IdCiclo": p.get("IdCiclo"),
                    }
                    for p in periodos_raw[:10] if isinstance(p, dict)
                ]
                estado.avanzar(st, "periodo", dni=dni, IdEstudiante=est.get("IdEstudiante"),
                               estudiante_nombre=est_nombre, periodos=periodos)
                if len(periodos) == 1:
                    _pedir_cuotas_para_periodo(ctx, st, estado.datos(st), periodos[0])
                    return True
                filas = [
                    (f"comp_per:{i}", f"{p['NombrePeriodo']} - {p['NombreEmpresa']}"[:24], p["NombreEmpresa"][:72])
                    for i, p in enumerate(periodos[:10])
                ]
                enviar_lista(
                    ctx.tel,
                    f"👤 Estudiante: *{est_nombre}*\n\nIndica el *periodo* al que pertenece este pago:",
                    "Elegir periodo",
                    filas,
                    "Periodos matriculados",
                )
                return True

        # Respaldo si el endpoint de periodos no está activo/disponible
        estado.avanzar(st, "archivo", dni=dni)
        _pedir_imagen(ctx)
        return True

    if st.paso == "periodo":
        periodos = d.get("periodos") or []
        if ctx.btn_id.startswith("comp_per:"):
            try:
                sel = periodos[int(ctx.btn_id.split(":", 1)[1])]
            except (ValueError, IndexError):
                sel = None
            if sel:
                _pedir_cuotas_para_periodo(ctx, st, d, sel)
                return True
        enviar_texto(ctx.tel, "Selecciona un *periodo* de la lista para continuar (o escribe *cancelar*).")
        return True

    if st.paso == "cuota":
        cuotas = d.get("cuotas") or []
        if ctx.btn_id.startswith("comp_cuota:"):
            try:
                sel_c = cuotas[int(ctx.btn_id.split(":", 1)[1])]
            except (ValueError, IndexError):
                sel_c = None
            if sel_c:
                cuota_txt = f"{sel_c['concepto']} ({sel_c['monto']})".strip(" ()")
                estado.avanzar(
                    st, "archivo",
                    cuota_nombre=cuota_txt[:120],
                    id_cuota=sel_c.get("id_cuota"),
                    mora=sel_c.get("mora", 0.0),
                )
                _pedir_imagen(ctx, cuota_txt=cuota_txt)
                return True
        enviar_texto(ctx.tel, "Selecciona la *cuota pendiente* de la lista (o escribe *cancelar*).")
        return True

    if st.paso == "archivo":
        if ctx.tipo == "document":
            enviar_texto(ctx.tel, "❌ *No se aceptan archivos PDF ni documentos.*\nPor favor envía el comprobante únicamente como *imagen JPG / JPEG*.")
            return True
        if ctx.tipo == "image" and ctx.media and ctx.media.get("id"):
            return _guardar(ctx, st)
        enviar_texto(ctx.tel, "📸 Necesito la *imagen del comprobante en formato JPG / JPEG* (no PDF). Envíala como foto o escribe *cancelar*.")
        return True

    if st.paso == "nota":
        cid = d.get("comprobante_id")
        c = db.session.get(Comprobante, int(cid)) if cid else None
        if not c:
            estado.terminar(ctx.tel)
            return False
        if ctx.btn_id != "comp_sin_nota" and ctx.tipo == "text" and ctx.txt.strip():
            c.nota = ctx.txt.strip()[:300]
            db.session.commit()
        estado.terminar(ctx.tel)
        _enviar_confirmacion_final(ctx.tel, c)
        return True

    estado.terminar(ctx.tel)
    return False


def _enviar_confirmacion_final(tel, c):
    recaudo_res = None
    if Config.RECAUDO_AUTO_ENVIAR and not c.id_pago_padre and not c.id_recaudo_h and c.id_cuota:
        recaudo_res = enviar_a_recaudo(c)
        if recaudo_res.get("ok") and not recaudo_res.get("skipped"):
            if not recaudo_res.get("pendiente_aprobacion"):
                c.estado = "aprobado"
                c.revisado_por = "recaudo_auto"
            db.session.commit()
            if not recaudo_res.get("pendiente_aprobacion") and recaudo_res.get("data"):
                enviar_boleta_whatsapp(c, recaudo_res["data"])
                return

    detalles = []
    if c.estudiante_nombre:
        detalles.append(f"👤 *Estudiante:* {c.estudiante_nombre}")
    if c.periodo_nombre or c.cuota_nombre:
        detalles.append(f"📅 *Periodo / Cuota:* {c.periodo_nombre or '-'} · {c.cuota_nombre or '-'}")
    if c.banco or c.monto:
        detalles.append(f"🏦 *Banco:* {c.banco or '-'} · 💰 *Monto:* {c.monto or '-'}")
    if c.numero_operacion or c.fecha_operacion:
        detalles.append(f"🔢 *N° Operación:* {c.numero_operacion or '-'} · 🕒 *Fecha:* {c.fecha_operacion or '-'}")
    if c.nota:
        detalles.append(f"📝 *Observación:* {c.nota}")
    if c.id_pago_padre:
        detalles.append(f"🗂️ *Registro Control:* #{c.id_pago_padre} ({c.recaudo_estado or 'PENDIENTE_REVISION'})")
    bloque_det = ("\n" + "\n".join(detalles) + "\n") if detalles else "\n"
    enviar_botones(
        tel,
        f"✅ Recibimos tu comprobante *{c.codigo}* correctamente.{bloque_det}\n"
        "Tu pago está siendo *validado y procesado por el equipo interno*. Te avisaremos por este chat con tu boleta apenas sea aprobado.",
        [("comp_enviar", "📤 Enviar otro"), ("acc_deudas", "💳 Mis pagos"), ("CMD_MAIN_MENU", "🏠 Menú Principal")],
    )


def _guardar(ctx, st):
    max_bytes = Config.COMPROBANTE_MAX_MB * 1024 * 1024
    try:
        data, _ = descargar_media(ctx.media["id"], max_bytes)
    except MediaError as e:
        logger.warning("No se pudo descargar el comprobante de %s: %s", ctx.tel, e)
        enviar_texto(ctx.tel, f"No pude recibir la imagen (máx. {Config.COMPROBANTE_MAX_MB} MB). Inténtalo de nuevo.")
        return True

    tipo = _detectar(data)
    if not tipo:
        enviar_texto(ctx.tel, "❌ Formato no admitido. Solo se aceptan imágenes *JPG / JPEG* (no se aceptan PDFs ni PNG).")
        return True
    mime, ext = tipo

    # Análisis obligatorio con IA multimodal cuando hay clave de IA (Gemini u OpenRouter):
    # NUNCA se acepta ni guarda un comprobante si no se logran leer los campos obligatorios.
    datos_voucher = {
        "numero_operacion": "", "fecha_operacion": "",
        "banco": "", "banco_origen": "", "banco_destino": "", "monto": "",
    }
    ia_activa = bool(Config.GEMINI_API_KEY or Config.OPENROUTER_API_KEY)
    if ia_activa:
        extraido = ia_gemini.analizar_comprobante_imagen(data, mime)
        if not isinstance(extraido, dict):
            logger.warning("Analizador IA no devolvió datos para comprobante de %s", ctx.tel)
            enviar_texto(
                ctx.tel,
                "⚠️ *Tu comprobante no pudo ser leído en este momento.* No será procesado sin validar:\n"
                "• *Banco origen / destino*\n• *Número de operación*\n• *Fecha y hora*\n• *Monto*\n\n"
                "Por favor intenta enviar nuevamente una imagen *JPG / JPEG* nítida del comprobante (o escribe *cancelar*).",
            )
            return True
        datos_voucher.update(extraido)
        if datos_voucher.get("es_comprobante_valido") is False:
            obs = (datos_voucher.get("observacion") or "La imagen enviada no parece ser un comprobante de pago.").strip()
            enviar_texto(
                ctx.tel,
                f"❌ *Imagen rechazada:* {obs}\n\n"
                "Por favor envía la foto *JPG / JPEG* de un comprobante o voucher de pago válido (o escribe *cancelar*).",
            )
            return True
        if not datos_voucher.get("banco") and datos_voucher.get("banco_origen"):
            datos_voucher["banco"] = datos_voucher["banco_origen"]
        if not datos_voucher.get("fecha_operacion") and datos_voucher.get("fecha_hora"):
            datos_voucher["fecha_operacion"] = datos_voucher["fecha_hora"]
        if datos_voucher.get("banco"):
            datos_voucher["banco"] = _normalizar_banco(datos_voucher["banco"])
            datos_voucher["banco_origen"] = datos_voucher["banco"]
        if datos_voucher.get("banco_destino"):
            datos_voucher["banco_destino"] = _normalizar_banco(datos_voucher["banco_destino"])
        etiquetas = {
            "numero_operacion": "Número de operación",
            "fecha_operacion": "Fecha y hora de operación",
            "banco": "Banco origen / billetera",
            "monto": "Monto",
        }
        faltantes = [label for clave, label in etiquetas.items() if not datos_voucher.get(clave)]
        if faltantes:
            lista_f = "\n".join(f"• {f}" for f in faltantes)
            enviar_texto(
                ctx.tel,
                "⚠️ *Tu comprobante no puede ser procesado* porque faltan o no son legibles estos datos obligatorios:\n"
                f"{lista_f}\n\n"
                "Por favor envía una imagen *JPG / JPEG* completa y nítida donde se vean todos los datos (o escribe *cancelar*).",
            )
            return True

    sha = hashlib.sha256(data).hexdigest()
    num_op = datos_voucher["numero_operacion"]
    duplicado = (
        Comprobante.query.filter_by(sha256=sha).first() is not None
        or (bool(num_op) and Comprobante.query.filter_by(numero_operacion=num_op).first() is not None)
    )
    nombre_archivo = uuid.uuid4().hex + ext
    en_bd = Config.COMPROBANTE_ALMACEN == "bd"
    if not en_bd:
        os.makedirs(Config.COMPROBANTES_DIR, exist_ok=True)
        fd = os.open(os.path.join(Config.COMPROBANTES_DIR, nombre_archivo), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)

    d = estado.datos(st)
    caption = (ctx.media.get("caption") or "").strip()[:300]
    c = Comprobante(
        telefono=ctx.tel,
        nombre_wa=ctx.nombre,
        dni_estudiante=d.get("dni", ""),
        estudiante_nombre=(d.get("estudiante_nombre") or "")[:160],
        periodo_nombre=(d.get("periodo_nombre") or "")[:120],
        cuota_nombre=(d.get("cuota_nombre") or "")[:120],
        id_cuota=d.get("id_cuota"),
        mora=float(d.get("mora") or 0.0),
        monto=datos_voucher["monto"][:40],
        numero_operacion=num_op[:80],
        fecha_operacion=datos_voucher["fecha_operacion"][:60],
        banco=datos_voucher["banco"][:80],
        banco_destino=(datos_voucher.get("banco_destino") or Config.RECAUDO_BANCO_DESTINO_DEFAULT or "BCP")[:80],
        tipo_operacion=datos_voucher.get("tipo_operacion"),
        confianza_ia=(datos_voucher.get("confianza") or "")[:20],
        archivo=nombre_archivo,
        mime=mime,
        tamano=len(data),
        sha256=sha,
        duplicado=duplicado,
        nota=caption,
        contenido=data if en_bd else None,
    )
    db.session.add(c)
    db.session.commit()
    logger.info("comprobante %s recibido de %s (dup=%s, op=%s)", c.codigo, ctx.tel, duplicado, num_op)

    # Si el padre ya envió una observación junto a la foto (caption) o no está activo el lector IA, cerramos directo;
    # si no escribió nota, le ofrecemos agregar una observación antes de confirmar.
    if caption or not ia_activa:
        estado.terminar(ctx.tel)
        _enviar_confirmacion_final(ctx.tel, c)
        return True

    estado.avanzar(st, "nota", comprobante_id=c.id)
    enviar_botones(
        ctx.tel,
        f"👍 ¡Imagen validada correctamente!\n"
        f"🏦 *{c.banco}* · 💰 *{c.monto}*\n"
        f"🔢 *N° Op:* {c.numero_operacion} · 🕒 *{c.fecha_operacion}*\n\n"
        "📝 ¿Deseas agregar alguna *nota u observación* para el área contable? Escríbela ahora o pulsa *Enviar sin nota*:",
        [("comp_sin_nota", "✅ Enviar sin nota")],
    )
    return True


def _leer_bytes_comprobante(c):
    """Devuelve los bytes de la imagen del comprobante (desde BD o desde disco)."""
    if c.contenido:
        return bytes(c.contenido)
    ruta = os.path.join(Config.COMPROBANTES_DIR, os.path.basename(c.archivo or ""))
    if os.path.isfile(ruta):
        with open(ruta, "rb") as f:
            return f.read()
    return None


def enviar_a_recaudo(
    c,
    id_cuota_override=None,
    banco_origen_override=None,
    banco_destino_override=None,
    numero_operacion_override=None,
    fecha_operacion_override=None,
    monto_override=None,
):
    """Envía el comprobante aprobado al endpoint SubirComprobante.php (clave 'registrar_comprobante').
    Si el endpoint no está activo, devuelve {'skipped': True, 'ok': True} para no bloquear aprobaciones locales."""
    ep = ep_cli.obtener_endpoint("registrar_comprobante", solo_activo=True)
    if not ep or not (ep.url or "").strip():
        return {"skipped": True, "ok": True, "data": None, "error": ""}

    img_bytes = _leer_bytes_comprobante(c)
    if not img_bytes:
        return {"skipped": False, "ok": False, "data": None, "error": "No se encontró el archivo de imagen del comprobante."}

    if numero_operacion_override:
        c.numero_operacion = str(numero_operacion_override).strip()[:80]
    if fecha_operacion_override:
        c.fecha_operacion = str(fecha_operacion_override).strip()[:60]
    if monto_override:
        c.monto = str(monto_override).strip()[:40]

    id_cuota = id_cuota_override if id_cuota_override is not None else c.id_cuota
    try:
        id_cuota_int = int(id_cuota) if id_cuota not in (None, "") else 0
    except (TypeError, ValueError):
        id_cuota_int = 0
    if id_cuota_int <= 0:
        return {"skipped": False, "ok": False, "data": None, "error": "Falta el IdCuota de la cuota a pagar. Indícalo antes de aprobar."}

    monto_num = _parse_monto(c.monto)
    if monto_num <= 0:
        return {"skipped": False, "ok": False, "data": None, "error": "El monto del comprobante es inválido o está vacío."}

    banco_origen = _normalizar_banco(banco_origen_override or c.banco)
    if not banco_origen:
        return {"skipped": False, "ok": False, "data": None, "error": "Falta el banco origen (ej. YAPE, BCP, BBVA). Indícalo antes de aprobar."}
    banco_destino = _normalizar_banco(banco_destino_override or c.banco_destino, default=(Config.RECAUDO_BANCO_DESTINO_DEFAULT or "BCP").upper())
    num_op = (c.numero_operacion or "").strip()
    if not num_op:
        return {"skipped": False, "ok": False, "data": None, "error": "Falta el número de operación. Indícalo antes de aprobar."}

    fecha_hora_op = _normalizar_fecha_hora(c.fecha_operacion)
    mora_val = round(float(c.mora or 0.0), 2)
    mora_payload = 0 if mora_val == 0 else mora_val
    mime = (c.mime or "image/jpeg").strip()
    img_b64 = base64.b64encode(img_bytes).decode("ascii")

    payload = {
        "Dni": (c.dni_estudiante or "").strip(),
        "imagen_base64": f"data:{mime};base64,{img_b64}",
        "numero_operacion": num_op,
        "fecha_hora_op": fecha_hora_op,
        "banco_origen": banco_origen,
        "banco_destino": banco_destino,
        "tipo_banco": banco_origen,
        "telefono_whatsapp": (c.telefono or "").strip(),
        "incluir_pdf_base64": True,
        "items": [
            {
                "IdCuota": id_cuota_int,
                "Monto": monto_num,
                "Mora": mora_payload,
                "Detalle": (c.nota or "Enviado por WhatsApp").strip()[:200],
            }
        ],
    }
    resumen_envio = (
        f"Dni={payload['Dni']} IdCuota={id_cuota_int} Monto={monto_num} "
        f"Op={num_op} Fecha='{fecha_hora_op}' {banco_origen}->{banco_destino} img_b64_len={len(img_b64)}"
    )
    logger.info("Enviando comprobante %s a recaudo (%s): %s", c.codigo, ep.url, resumen_envio)

    url = (ep.url or "").strip()
    metodo = (ep.metodo or "POST").strip().upper()
    timeout = int(ep.timeout or 20)
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if ep.headers_json:
        try:
            extra = json.loads(ep.headers_json)
            if isinstance(extra, dict):
                for k, v in extra.items():
                    headers[str(k)] = str(v)
        except ValueError:
            pass
    from ..crypto import descifrar_token
    token = descifrar_token(ep.token or "") or ep_cli._token_env_para(url)
    auth_header = (ep.auth_header or "Authorization").strip()
    auth_scheme = (ep.auth_scheme or "").strip()
    if token and auth_header:
        headers[auth_header] = f"{auth_scheme} {token}".strip() if auth_scheme else token

    try:
        r = ep_cli.requests.request(metodo, url, json=payload, headers=headers, timeout=timeout)
    except Exception as e:
        logger.error("Error de red enviando comprobante %s a recaudo: %s", c.codigo, e)
        return {"skipped": False, "ok": False, "data": None, "error": f"Error de conexión con recaudo: {e}"}

    try:
        data = r.json()
    except ValueError:
        data = None

    if r.status_code != 200 or not isinstance(data, dict) or not data.get("success"):
        msg_err = ""
        if isinstance(data, dict):
            msg_err = str(data.get("error") or data.get("message") or data.get("mensaje") or "").strip()
        if not msg_err:
            cuerpo = (r.text or "").strip()[:250]
            msg_err = f"Recaudo respondió HTTP {r.status_code}" + (f": {cuerpo}" if cuerpo else f" (sin cuerpo) · Enviado: {resumen_envio}")
        logger.warning("Recaudo rechazó comprobante %s (%s): %s", c.codigo, resumen_envio, msg_err)
        return {"skipped": False, "ok": False, "data": data, "error": msg_err}

    c.id_cuota = id_cuota_int
    c.banco = banco_origen[:80]
    c.banco_destino = banco_destino[:80]
    if data.get("id_pago_padre") is not None:
        c.id_pago_padre = data.get("id_pago_padre")
    if data.get("id_recaudo_h") is not None:
        c.id_recaudo_h = data.get("id_recaudo_h")
    if data.get("boleta_numero"):
        c.boleta_numero = str(data.get("boleta_numero") or "")[:40]
    if data.get("hash"):
        c.recaudo_hash = str(data.get("hash") or "")[:80]
    if data.get("pdf_url"):
        c.pdf_url = str(data.get("pdf_url") or "")[:500]
    if data.get("voucher_url"):
        c.voucher_url = str(data.get("voucher_url") or "")[:500]
    c.recaudo_estado = str(data.get("estado_texto") or ("PENDIENTE_REVISION" if data.get("pendiente_aprobacion") else ""))[:40]
    if data.get("estudiante") and not c.estudiante_nombre:
        c.estudiante_nombre = str(data["estudiante"])[:160]
    pend_aprob = bool(data.get("pendiente_aprobacion"))
    logger.info(
        "Comprobante %s enviado a recaudo: pendiente_aprobacion=%s id_pago_padre=%s boleta=%s id_recaudo_h=%s",
        c.codigo, pend_aprob, c.id_pago_padre, c.boleta_numero, c.id_recaudo_h,
    )
    return {"skipped": False, "ok": True, "pendiente_aprobacion": pend_aprob, "data": data, "error": ""}


def enviar_boleta_whatsapp(c, recaudo_data):
    """Envía la boleta PDF (decodificando pdf_base64 -> subir_media -> enviar_documento) por WhatsApp
    e indica al usuario que puede consultar sus comprobantes en intranet.mariategui.edu.pe."""
    intranet = (Config.INTRANET_URL or "https://intranet.mariategui.edu.pe").replace("https://", "").replace("http://", "").rstrip("/")
    boleta = str((recaudo_data or {}).get("boleta_numero") or c.boleta_numero or "").strip()
    est = str((recaudo_data or {}).get("estudiante") or c.estudiante_nombre or "").strip()
    total = (recaudo_data or {}).get("total_monto")
    pdf_nombre = str((recaudo_data or {}).get("pdf_nombre_archivo") or (f"{boleta}.pdf" if boleta else f"{c.codigo}.pdf")).strip()
    pdf_b64 = str((recaudo_data or {}).get("pdf_base64") or "").strip()
    pdf_url = str((recaudo_data or {}).get("pdf_url") or c.pdf_url or "").strip()

    lineas = [f"✅ ¡Tu comprobante (*{c.codigo}*) fue registrado correctamente!"]
    if boleta:
        lineas.append(f"🧾 *Boleta:* {boleta}")
    if est:
        lineas.append(f"👤 *Estudiante:* {est}")
    if c.periodo_nombre:
        lineas.append(f"📅 *Periodo:* {c.periodo_nombre}")
    if c.cuota_nombre:
        lineas.append(f"📌 *Cuota:* {c.cuota_nombre}")
    if total not in (None, ""):
        lineas.append(f"💰 *Monto:* S/ {total}")
    lineas.append(
        "\n🔍 *Nota importante:* Todo comprobante es validado contra el banco de procedencia "
        "(operación y movimiento bancario) como parte de la auditoría del área contable."
    )
    lineas.append(f"🌐 Puedes revisar el estado de tu comprobante y tus boletas en *{intranet}*")
    caption = "\n".join(lineas)

    # 1) Prioridad: decodificar pdf_base64 y subirlo a Meta Media API
    if pdf_b64:
        try:
            if "," in pdf_b64 and pdf_b64.lower().startswith("data:"):
                pdf_b64 = pdf_b64.split(",", 1)[1]
            pdf_bytes = base64.b64decode(pdf_b64)
            if pdf_bytes:
                media_id = subir_media(pdf_bytes, "application/pdf", pdf_nombre)
                if media_id:
                    return enviar_documento(c.telefono, media_id=media_id, filename=pdf_nombre, caption=caption)
        except Exception as e:
            logger.warning("No se pudo decodificar/subir pdf_base64 de %s: %s", c.codigo, e)

    # 2) Respaldo: enviar por URL HTTPS si el recaudo devolvió pdf_url
    if pdf_url.startswith("https://"):
        return enviar_documento(c.telefono, url=pdf_url, filename=pdf_nombre, caption=caption)

    # 3) Último respaldo: enviar confirmación de texto con link a la intranet
    return enviar_texto(c.telefono, caption)
