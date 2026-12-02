"""
Flujo guiado de envío de comprobante de pago:
  1. DNI del estudiante -> consulta PeriodosEstudiante.php (si está activo)
  2. Selección de PERIODO
  3. Consulta ConsultarPagos.php -> filtra y muestra SOLO cuotas PENDIENTES (nunca canceladas)
  4. Imagen JPG/JPEG únicamente (NO PDF) -> analiza con IA multimodal (Número de Operación, Fecha/Hora, Banco, Monto)
  5. Si falta algún dato obligatorio, rechaza con detalle; si cumple todo, guarda en BD para contabilidad.
"""
import hashlib
import logging
import os
import uuid

from config import Config
from .. import endpoints_client as ep_cli, ia_gemini
from ..models import Comprobante, RespuestaBot, db
from ..services import MediaError, descargar_media, enviar_botones, enviar_lista, enviar_texto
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
        monto = _pick_ci(it, "deudapendiente", "montocancelar", "montopendiente", "montopagar", "saldo", "monto", "importe", "deuda", "total", default="")
        venc = str(_pick_ci(it, "fechafinalpago", "fechavencimiento", "fecha_vencimiento", "vencimiento", default="")).strip()[:10]
        pendientes.append({
            "concepto": concepto[:120],
            "monto": f"{moneda} {monto}" if str(monto).strip() else "",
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
                estado.avanzar(st, "archivo", cuota_nombre=cuota_txt[:120])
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
    bloque_det = ("\n" + "\n".join(detalles) + "\n") if detalles else "\n"
    enviar_botones(
        tel,
        f"✅ Recibimos tu comprobante *{c.codigo}* correctamente.{bloque_det}\n"
        "Tu pago está siendo *validado y procesado por el equipo interno*. Te avisaremos por este chat apenas sea confirmado.",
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
    # NUNCA se acepta ni guarda un comprobante si no se logran leer los 4 campos obligatorios.
    datos_voucher = {"numero_operacion": "", "fecha_operacion": "", "banco": "", "monto": ""}
    ia_activa = bool(Config.GEMINI_API_KEY or Config.OPENROUTER_API_KEY)
    if ia_activa:
        extraido = ia_gemini.analizar_comprobante_imagen(data, mime)
        if not isinstance(extraido, dict):
            logger.warning("Analizador IA no devolvió datos para comprobante de %s", ctx.tel)
            enviar_texto(
                ctx.tel,
                "⚠️ *Tu comprobante no pudo ser leído en este momento.* No será procesado sin validar:\n"
                "• *Número de operación*\n• *Fecha y hora*\n• *Banco*\n• *Monto*\n\n"
                "Por favor intenta enviar nuevamente una imagen *JPG / JPEG* nítida del comprobante (o escribe *cancelar*).",
            )
            return True
        datos_voucher.update(extraido)
        etiquetas = {
            "numero_operacion": "Número de operación",
            "fecha_operacion": "Fecha y hora de operación",
            "banco": "Banco / billetera",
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
        monto=datos_voucher["monto"][:40],
        numero_operacion=num_op[:80],
        fecha_operacion=datos_voucher["fecha_operacion"][:60],
        banco=datos_voucher["banco"][:80],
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
