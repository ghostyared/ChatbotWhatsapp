# Guía de Despliegue a Producción — EVO CRM WhatsApp

## 1. Requisitos Previos en el Servidor de Producción

- Docker Engine + Docker Compose v2.
- Contenedor PostgreSQL accesible en la red externa `proxy-net` (recomendado `max_connections >= 150`).
- Proxy inverso Nginx con certificado TLS/HTTPS apuntando a `http://qa_chatbot:5005` (ver plantilla en `docs/QA_ChatBot.conf`).
- Cuenta de Meta WhatsApp Business API con Webhook apuntando a `https://<tu-dominio>/webhook`.

---

## 2. Despliegue Inicial / Actualización desde Git

```bash
# En tu servidor de Producción:
cp .env .env.backup.$(date +%Y%m%d_%H%M)
git pull origin main
sudo docker compose build && sudo docker compose up -d
```

Al iniciar, `docker-entrypoint.sh` ejecuta automáticamente `python manage.py init-db`, que crea tablas, agrega columnas nuevas faltantes e índices compuestos de forma 100% idempotente (sin borrar datos).

---

## 3. Variables Clave de `.env` para Producción

| Sección | Variables recomendadas | Notas |
|---|---|---|
| **Seguridad** | `SECRET_KEY` (>=32 chars), `ADMIN_PASS` (>=10 chars), `SESSION_COOKIE_SECURE=true` | Usa `scripts/generate-secrets.sh` para generar claves seguras. |
| **Meta WhatsApp** | `TOKEN_PERMANENTE`, `PHONE_ID`, `WEBHOOK_TOKEN`, `APP_SECRET`, `GRAPH_API_VERSION=v22.0` | `APP_SECRET` valida la firma `X-Hub-Signature-256`. |
| **Identidad y Tiempos** | `BOT_NAME=EVO`, `APP_TIMEZONE=America/Lima`, `HANDOFF_SLA_SECONDS=180`, `USER_INACTIVITY_WARNING_MIN=3`, `USER_INACTIVITY_CLOSE_MIN=2`, `USER_INACTIVITY_FINAL_MIN=1` | Ajusta tiempos según tu operación. |
| **IA Multimodal** | `IA_ENABLED=true`, `IA_PROVIDER=gemini`, `GEMINI_API_KEY`, `GEMINI_MODEL=gemini-3.8-flash`, `IA_PROVIDER_RESPALDO=openrouter`, `OPENROUTER_API_KEY`, `GROQ_API_KEY` | Para 100+ chats/min usa Gemini Tier 1 y sube `IA_MAX_LLAMADAS_DIA=10000`. |
| **APIs Externas** | `ACAD_API_URL=https://api.mariategui.edu.pe`, `ACAD_API_TOKEN`, `ACAD_TOKEN_HOSTS=api.mariategui.edu.pe`, `DNI_API_URL`, `DNI_API_TOKEN`, `INTRANET_URL=https://intranet.mariategui.edu.pe`, `RECAUDO_BANCO_DESTINO_DEFAULT=BCP` | Desactiva mocks: `ACAD_API_MOCK=false`, `CAT_API_MOCK=false`. |
| **Escalamiento (100+ chats/min)** | `GUNICORN_WORKERS=4`, `WEBHOOK_WORKERS=10`, `DB_POOL_SIZE=12`, `DB_MAX_OVERFLOW=12`, `WEBHOOK_QUEUE_REDIS_URL=redis://qa_chatbot_redis:6379/0` | Con Redis activo, `/webhook` responde en <5ms y `worker` procesa con reintentos. |
| **Automatizaciones** | `CITAS_AUTO_RECORDATORIO_ENABLED=true`, `DRIP_20H_ENABLED=false`, `DATA_RETENTION_DAYS=180` | Recordatorios de citas se envían entre 08:00 y 20:00 hora Lima. |

---

## 4. Respaldos Automáticos (Cron) y Retención de Datos

Configura un cron diario en el host (`sudo crontab -e`):

```cron
# Respaldo diario de PostgreSQL + comprobantes a las 02:30 AM (conserva 30 días, valida con gzip -t)
30 2 * * * /Proyectos_Dockers/deployments/QA_CHATBOT/scripts/backup.sh >> /var/log/chatbot_backup.log 2>&1

# Limpieza mensual de mensajes y logs > 180 días (primer domingo de cada mes a las 03:30 AM)
30 3 1-7 * 0 cd /Proyectos_Dockers/deployments/QA_CHATBOT && docker compose exec -T app python manage.py purge-old 180 >> /var/log/chatbot_purge.log 2>&1
```

---

## 5. Verificación Post-Despliegue

```bash
# 1. Estado de los 3 contenedores (app, worker, redis)
sudo docker compose ps

# 2. Healthcheck HTTP interno
sudo docker compose exec app python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:5005/health').read().decode())"

# 3. Logs recientes
sudo docker compose logs --tail=30 app
sudo docker compose logs --tail=20 worker
```
