"""
Cola persistente en Redis para mensajes entrantes del /webhook de WhatsApp.
- Si WEBHOOK_QUEUE_REDIS_URL está configurado y Redis responde, /webhook encola en <1ms
  (RPUSH) y qa_chatbot_worker consume en paralelo (BLPOP) con reintentos automáticos y dead-letter.
- Si WEBHOOK_QUEUE_REDIS_URL está vacío o Redis cae temporalmente, devuelve False para que
  /webhook haga fallback transparente al ThreadPoolExecutor local sin perder mensajes.
"""
import json
import logging
import threading
import time

from config import Config

logger = logging.getLogger(__name__)

QUEUE_KEY = "evo:webhook:queue"
DEADLETTER_KEY = "evo:webhook:deadletter"

_redis_client = None


def _get_client():
    global _redis_client
    url = (Config.WEBHOOK_QUEUE_REDIS_URL or "").strip()
    if not url:
        return None
    if _redis_client is not None:
        return _redis_client
    try:
        import redis
        _redis_client = redis.Redis.from_url(url, decode_responses=True, socket_connect_timeout=2, socket_timeout=5)
        return _redis_client
    except Exception as e:
        logger.warning("Redis no disponible para cola de webhook (%s): %s", url, e)
        return None


def reset_client():
    """Permite resetear el cliente en tests."""
    global _redis_client
    _redis_client = None


def encolar_webhook(tel, txt, btn_id, nombre, tipo, media=None, referral=None):
    """Encola un evento de webhook en Redis. Devuelve True si se encoló, False si debe usar fallback local."""
    cli = _get_client()
    if cli is None:
        return False
    job = {
        "tel": tel,
        "txt": txt,
        "btn_id": btn_id,
        "nombre": nombre,
        "tipo": tipo,
        "media": media,
        "referral": referral,
        "attempts": 0,
        "enqueued_at": int(time.time()),
    }
    try:
        cli.rpush(QUEUE_KEY, json.dumps(job, ensure_ascii=False))
        return True
    except Exception as e:
        logger.warning("Fallo al encolar en Redis (se usa fallback en memoria): %s", e)
        return False


def procesar_uno(app, processor_fn, timeout=2):
    """Consume y procesa un elemento de la cola Redis. Devuelve True si procesó algo, False si estaba vacía."""
    cli = _get_client()
    if cli is None:
        return False
    try:
        res = cli.blpop(QUEUE_KEY, timeout=timeout)
    except Exception as e:
        logger.warning("Error leyendo cola Redis: %s", e)
        return False
    if not res:
        return False
    _, raw = res
    try:
        job = json.loads(raw)
    except ValueError:
        logger.error("Payload corrupto en cola Redis: %s", str(raw)[:200])
        return True

    try:
        processor_fn(
            app,
            job.get("tel", ""),
            job.get("txt", ""),
            job.get("btn_id", ""),
            job.get("nombre", ""),
            job.get("tipo", "text"),
            job.get("media"),
            job.get("referral"),
        )
    except Exception as e:
        attempts = int(job.get("attempts") or 0) + 1
        job["attempts"] = attempts
        job["last_error"] = str(e)[:300]
        if attempts <= Config.WEBHOOK_QUEUE_MAX_RETRIES:
            logger.warning("Reintentando job webhook tel=%s (%s/%s): %s", job.get("tel"), attempts, Config.WEBHOOK_QUEUE_MAX_RETRIES, e)
            try:
                cli.rpush(QUEUE_KEY, json.dumps(job, ensure_ascii=False))
            except Exception:
                pass
        else:
            logger.error("Job webhook movido a dead-letter tras %s intentos (tel=%s): %s", attempts, job.get("tel"), e)
            try:
                cli.rpush(DEADLETTER_KEY, json.dumps(job, ensure_ascii=False))
            except Exception:
                pass
    return True


def iniciar_consumidores(app, processor_fn, num_hilos=None):
    """Lanza hilos daemon que consumen la cola Redis continuamente (usado por qa_chatbot_worker)."""
    if not (Config.WEBHOOK_QUEUE_REDIS_URL or "").strip():
        return []
    n = max(1, int(num_hilos or Config.WEBHOOK_WORKERS or 4))

    def _loop(idx):
        logger.info("Consumidor Redis #%s iniciado (%s)", idx, QUEUE_KEY)
        while True:
            try:
                procesar_uno(app, processor_fn, timeout=3)
            except Exception:
                logger.exception("Error inesperado en consumidor Redis #%s", idx)
                time.sleep(2)

    hilos = []
    for i in range(1, n + 1):
        t = threading.Thread(target=_loop, args=(i,), name=f"redis-webhook-{i}", daemon=True)
        t.start()
        hilos.append(t)
    return hilos
