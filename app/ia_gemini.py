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
    """Normaliza la salida JSON de IA para comprobantes (5 campos + alias 'banco')."""
    banco_orig = str(parsed.get("banco_origen") or parsed.get("banco") or "").strip()[:80]
    banco_dest = str(parsed.get("banco_destino") or "").strip()[:80]
    return {
        "numero_operacion": str(parsed.get("numero_operacion") or "").strip()[:80],
        "fecha_operacion": str(parsed.get("fecha_operacion") or "").strip()[:60],
        "banco": banco_orig,
        "banco_origen": banco_orig,
        "banco_destino": banco_dest,
        "monto": str(parsed.get("monto") or "").strip()[:40],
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
            "max_tokens": 300,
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
    """Analiza una imagen JPG/JPEG de comprobante bancario con Gemini multimodal (y respaldo OpenRouter).
    Devuelve dict con keys: numero_operacion, fecha_operacion, banco, banco_origen, banco_destino, monto."""
    import base64
    import json
    import re
    if not img_bytes or (not Config.GEMINI_API_KEY and not Config.OPENROUTER_API_KEY):
        return None
    mime_limpio = (mime_type or "image/jpeg").split(";", 1)[0].strip().lower()
    prompt = (
        "Analiza esta imagen de comprobante o voucher de pago bancario/billetera en Perú "
        "(BCP, BBVA, Interbank, Scotiabank, Yape, Plin, Banco de la Nación, etc.).\n"
        "Extrae ÚNICAMENTE lo que sea claramente legible en la imagen y devuelve SOLO un objeto JSON válido "
        "con exactamente estas 5 claves (usa cadena vacía \"\" si algún dato NO aparece o es ilegible; NUNCA inventes):\n"
        '{"banco_origen": "", "banco_destino": "", "numero_operacion": "", "fecha_operacion": "", "monto": ""}\n'
        "- banco_origen: banco o billetera desde donde se realizó el pago (usa nombre corto estándar en mayúsculas: "
        "YAPE, PLIN, BCP, BBVA, INTERBANK, SCOTIABANK, BANCO DE LA NACION, etc.).\n"
        "- banco_destino: banco o billetera de la cuenta que recibe el pago (ej. BCP, BBVA, INTERBANK, YAPE, PLIN). "
        "Si es una transferencia dentro del mismo banco (ej. BCP a BCP) repite ese banco; si no aparece en la imagen deja \"\".\n"
        "- numero_operacion: número de operación, transacción, referencia o constancia.\n"
        "- fecha_operacion: fecha y hora de la operación, preferentemente en formato YYYY-MM-DD HH:MM:SS (o tal como aparece).\n"
        "- monto: monto pagado con moneda (ej. S/ 350.00)."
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
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 300},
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
