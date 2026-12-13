"""Cliente mínimo de Gemini (REST, sin SDK) con function calling. Solo habla con Google;
la lógica del negocio vive en app/asistente.py."""
import logging
import requests
from config import Config

logger = logging.getLogger(__name__)


class IaError(Exception):
    pass


def _limpiar_tools(tools):
    """Gemini REST v1beta rechaza parameters={type: object, properties: {}} vacío: omite parameters si no tiene propiedades."""
    limpias = []
    for t in tools or []:
        decl = {"name": t["name"], "description": t.get("description", "")}
        params = t.get("parameters")
        if isinstance(params, dict) and params.get("properties"):
            decl["parameters"] = params
        limpias.append(decl)
    return limpias


def generar(system, contents, tools=None, temperatura=0.4):
    """Una llamada a generateContent. Devuelve (content_del_modelo, tokens_usados)."""
    gen_cfg = {"temperature": temperatura, "maxOutputTokens": 1500}
    if "2.5" in (Config.GEMINI_MODEL or ""):
        gen_cfg["thinkingConfig"] = {"thinkingBudget": 0}
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": contents,
        "generationConfig": gen_cfg,
    }
    if tools:
        body["tools"] = [{"functionDeclarations": _limpiar_tools(tools)}]
    url = f"{Config.GEMINI_BASE_URL}/models/{Config.GEMINI_MODEL}:generateContent"
    try:
        r = requests.post(url, json=body, timeout=Config.IA_TIMEOUT,
                          headers={"x-goog-api-key": Config.GEMINI_API_KEY, "Content-Type": "application/json"})
    except requests.exceptions.RequestException as e:
        raise IaError(f"Red: {e}") from e
    if r.status_code != 200:
        raise IaError(f"Gemini respondió {r.status_code}: {r.text[:300]}")
    try:
        data = r.json()
        cand = data["candidates"][0]
        content = cand.get("content") or {"role": "model", "parts": []}
        tokens = int((data.get("usageMetadata") or {}).get("totalTokenCount", 0))
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise IaError("Respuesta de Gemini inesperada") from e
    # Filtra partes de razonamiento interno si el modelo las devuelve
    partes = [p for p in (content.get("parts") or []) if not p.get("thought")]
    if not partes:
        raise IaError(f"Gemini devolvió respuesta vacía (finishReason={cand.get('finishReason')})")
    content = {"role": content.get("role", "model"), "parts": partes}
    return content, tokens


def _transcribir_groq(audio_bytes, mime_type="audio/ogg"):
    """Respaldo opcional vía Groq Whisper (rápido y con capa gratuita)."""
    if not Config.GROQ_API_KEY or not audio_bytes:
        return ""
    mime_limpio = (mime_type or "audio/ogg").split(";", 1)[0].strip().lower()
    ext = "ogg" if "ogg" in mime_limpio else ("mp3" if "mpeg" in mime_limpio else "m4a")
    try:
        r = requests.post(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {Config.GROQ_API_KEY}"},
            data={"model": Config.GROQ_WHISPER_MODEL, "language": "es"},
            files={"file": (f"nota.{ext}", audio_bytes, mime_limpio)},
            timeout=Config.IA_TIMEOUT,
        )
        if r.status_code == 200:
            return (r.json().get("text") or "").strip()
        logger.warning("Groq Whisper respondió %s: %s", r.status_code, r.text[:250])
    except Exception as e:
        logger.warning("Error transcribiendo audio con Groq Whisper: %s", e)
    return ""


def transcribir_audio(audio_bytes, mime_type="audio/ogg"):
    """Transcribe una nota de voz de WhatsApp: intenta Gemini multimodal (con modelos de respaldo)
    y si falla o falta clave, usa Groq Whisper si GROQ_API_KEY está configurada."""
    import base64
    if not audio_bytes:
        return ""
    mime_limpio = (mime_type or "audio/ogg").split(";", 1)[0].strip().lower()

    if Config.GEMINI_API_KEY:
        b64 = base64.b64encode(audio_bytes).decode("ascii")
        body = {
            "contents": [{
                "role": "user",
                "parts": [
                    {"inlineData": {"mimeType": mime_limpio, "data": b64}},
                    {"text": "Transcribe fielmente este audio en español. Devuelve únicamente el texto transcrito, sin comentarios ni comillas."},
                ],
            }],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 400},
        }
        modelos = []
        for m in (Config.GEMINI_MODEL, "gemini-3.8-flash", "gemini-2.5-flash", "gemini-2.0-flash"):
            if m and m not in modelos:
                modelos.append(m)
        for modelo in modelos:
            url = f"{Config.GEMINI_BASE_URL}/models/{modelo}:generateContent"
            try:
                r = requests.post(
                    url, json=body, timeout=Config.IA_TIMEOUT,
                    headers={"x-goog-api-key": Config.GEMINI_API_KEY, "Content-Type": "application/json"},
                )
                if r.status_code == 200:
                    data = r.json()
                    partes = (data["candidates"][0].get("content") or {}).get("parts") or []
                    txt = "".join(p.get("text", "") for p in partes if not p.get("thought")).strip()
                    if txt:
                        return txt
                else:
                    logger.warning("Gemini audio (%s) respondió %s: %s", modelo, r.status_code, r.text[:200])
                    if r.status_code not in (404, 429, 503):
                        break
            except Exception as e:
                logger.warning("Error transcribiendo audio con Gemini (%s): %s", modelo, e)

    return _transcribir_groq(audio_bytes, mime_limpio)


def _normalizar_comprobante_dict(parsed):
    """Normaliza la salida JSON del auditor de comprobantes bancarios de Perú."""
    banco_orig = str(parsed.get("banco_origen") or parsed.get("banco") or "").strip()[:80]
    banco_dest = str(parsed.get("banco_destino") or "").strip()[:80]
    fecha_raw = str(parsed.get("fecha_hora") or parsed.get("fecha_operacion") or "").strip()[:60]
    moneda = str(parsed.get("moneda") or "PEN").strip().upper()[:10]
    monto_raw = parsed.get("monto")
    if isinstance(monto_raw, (int, float)):
        simbolo = "US$" if moneda == "USD" else "S/"
        monto_txt = f"{simbolo} {float(monto_raw):.2f}"
    elif monto_raw is None:
        monto_txt = ""
    else:
        monto_txt = str(monto_raw).strip()[:40]
    es_valido = parsed.get("es_comprobante_valido")
    if es_valido is None:
        es_valido = True
    try:
        tipo_op = int(parsed.get("tipo_operacion")) if parsed.get("tipo_operacion") not in (None, "") else None
    except (TypeError, ValueError):
        tipo_op = None
    return {
        "es_comprobante_valido": bool(es_valido),
        "numero_operacion": str(parsed.get("numero_operacion") or "").strip()[:80],
        "fecha_operacion": fecha_raw,
        "fecha_hora": fecha_raw,
        "banco": banco_orig,
        "banco_origen": banco_orig,
        "banco_destino": banco_dest,
        "tipo_operacion": tipo_op,
        "monto": monto_txt[:40],
        "moneda": moneda,
        "cuenta_origen": str(parsed.get("cuenta_origen") or "").strip()[:60],
        "cuenta_destino": str(parsed.get("cuenta_destino") or "").strip()[:60],
        "titular_origen": str(parsed.get("titular_origen") or "").strip()[:120],
        "titular_destino": str(parsed.get("titular_destino") or "").strip()[:120],
        "confianza": str(parsed.get("confianza") or "").strip().lower()[:20],
        "observacion": str(parsed.get("observacion") or "").strip()[:250],
    }


def _analizar_comprobante_openrouter(img_bytes, mime_limpio, prompt):
    """Respaldo opcional vía OpenRouter multimodal si Gemini falla o GEMINI_API_KEY está vacía."""
    import base64
    import json
    import re
    if not Config.OPENROUTER_API_KEY or not img_bytes:
        return None
    b64 = base64.b64encode(img_bytes).decode("ascii")
    data_url = f"data:{mime_limpio};base64,{b64}"
    headers = {
        "Authorization": f"Bearer {Config.OPENROUTER_API_KEY}",
        "Content-Type": "application/json",
    }
    if Config.OPENROUTER_REFERER:
        headers["HTTP-Referer"] = Config.OPENROUTER_REFERER
    modelos = []
    for m in (*Config.OPENROUTER_MODELS, "google/gemini-2.0-flash-001", "openai/gpt-4o-mini"):
        if m and m not in modelos:
            modelos.append(m)
    for modelo in modelos:
        body = {
            "model": modelo,
            "temperature": 0.0,
            "max_tokens": 450,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }],
        }
        try:
            r = requests.post(f"{Config.OPENROUTER_BASE_URL}/chat/completions", json=body, headers=headers, timeout=Config.IA_TIMEOUT)
            if r.status_code == 200:
                txt = (r.json()["choices"][0]["message"].get("content") or "").strip()
                m_json = re.search(r"\{.*\}", txt, re.S)
                if m_json:
                    parsed = json.loads(m_json.group(0))
                    if isinstance(parsed, dict):
                        return _normalizar_comprobante_dict(parsed)
            else:
                logger.warning("OpenRouter comprobante (%s) respondió %s: %s", modelo, r.status_code, r.text[:200])
        except Exception as e:
            logger.warning("Error analizando comprobante con OpenRouter (%s): %s", modelo, e)
    return None


def analizar_comprobante_imagen(img_bytes, mime_type="image/jpeg"):
    """Analiza una imagen JPG/JPEG de comprobante bancario de Perú con Gemini multimodal (y respaldo OpenRouter)."""
    import base64
    import json
    import re
    if not img_bytes or (not Config.GEMINI_API_KEY and not Config.OPENROUTER_API_KEY):
        return None
    mime_limpio = (mime_type or "image/jpeg").split(";", 1)[0].strip().lower()
    prompt = (
        "Eres un especialista en auditoría de comprobantes bancarios de Perú "
        "(BCP, Yape, Plin, Interbank, BBVA, Scotiabank, Banco de la Nación, Pichincha, BanBif y agentes corresponsales). "
        "Tu tarea es extraer datos exactos de la imagen del comprobante y responder ÚNICAMENTE con un objeto JSON válido sin texto adicional.\n"
        "Analiza esta imagen de comprobante/voucher bancario de Perú y devuelve ÚNICAMENTE un objeto JSON con exactamente estas claves:\n"
        '{\n'
        '  "es_comprobante_valido": true,\n'
        '  "fecha_hora": "YYYY-MM-DD HH:MM:SS",\n'
        '  "numero_operacion": "",\n'
        '  "banco_origen": "",\n'
        '  "banco_destino": "",\n'
        '  "tipo_operacion": 2,\n'
        '  "monto": 0.00,\n'
        '  "moneda": "PEN",\n'
        '  "cuenta_origen": "",\n'
        '  "cuenta_destino": "",\n'
        '  "titular_origen": "",\n'
        '  "titular_destino": "",\n'
        '  "confianza": "alta",\n'
        '  "observacion": ""\n'
        '}\n\n'
        "Reglas estrictas:\n"
        '1. "fecha_hora": formato "YYYY-MM-DD HH:MM:SS" (hora en 24h; si dice p.m. convertir a 24h; si no hay segundos usar ":00"; si falta el año asumir el año actual; si no es legible dejar "").\n'
        '2. "numero_operacion": el código/número de operación principal sin espacios ni etiquetas (en Yape usar "Nro. de operación", NO el código de seguridad de 3 dígitos).\n'
        '3. "banco_origen": banco o billetera desde donde sale el dinero (ej: "BCP", "YAPE", "INTERBANK", "BBVA", "SCOTIABANK", "BN", "PLIN").\n'
        '4. "banco_destino": banco donde se recibe el dinero. Si la transferencia es dentro del mismo banco (ej. BCP a BCP, depósito en agente BCP, Yape a Yape BCP), coloca ese mismo banco ("BCP"). Si es interbancaria o Yape a Plin/Interbank/BBVA, coloca el banco receptor que figure en el destino. Si no se distingue el banco destino, deja "".\n'
        '5. "tipo_operacion": entero: 1 = AGENTE (agente BCP/Interbank/BBVA/KasNet o ventanilla física), 2 = BANCARIO-APP (transferencia desde app/web mismo banco), 3 = INTERBANCARIO (CCI o banco origen distinto a destino), 4 = YAPE / PLIN / BIM / TUKIN.\n'
        '6. "monto": número decimal (ej. 250.00) o null si no se ve.\n'
        '7. "confianza": "alta", "media" o "baja".\n'
        '8. Si la imagen NO es un comprobante de pago, pon "es_comprobante_valido": false y explícalo brevemente en "observacion".\n'
        "Responde SOLO el JSON."
    )
    if Config.GEMINI_API_KEY:
        b64 = base64.b64encode(img_bytes).decode("ascii")
        body = {
            "contents": [{
                "role": "user",
                "parts": [
                    {"inlineData": {"mimeType": mime_limpio, "data": b64}},
                    {"text": prompt},
                ],
            }],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 450},
        }
        modelos = []
        for m in (Config.GEMINI_MODEL, "gemini-3.8-flash", "gemini-2.5-flash", "gemini-2.0-flash"):
            if m and m not in modelos:
                modelos.append(m)
        for modelo in modelos:
            url = f"{Config.GEMINI_BASE_URL}/models/{modelo}:generateContent"
            try:
                r = requests.post(
                    url, json=body, timeout=Config.IA_TIMEOUT,
                    headers={"x-goog-api-key": Config.GEMINI_API_KEY, "Content-Type": "application/json"},
                )
                if r.status_code == 200:
                    partes = (r.json()["candidates"][0].get("content") or {}).get("parts") or []
                    txt = "".join(p.get("text", "") for p in partes if not p.get("thought")).strip()
                    m_json = re.search(r"\{.*\}", txt, re.S)
                    if m_json:
                        parsed = json.loads(m_json.group(0))
                        if isinstance(parsed, dict):
                            return _normalizar_comprobante_dict(parsed)
                else:
                    logger.warning("Gemini comprobante (%s) respondió %s: %s", modelo, r.status_code, r.text[:200])
                    if r.status_code not in (404, 429, 503):
                        break
            except Exception as e:
                logger.warning("Error analizando comprobante con Gemini (%s): %s", modelo, e)

    return _analizar_comprobante_openrouter(img_bytes, mime_limpio, prompt)
