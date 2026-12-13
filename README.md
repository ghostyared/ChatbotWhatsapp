# EVO CRM WhatsApp — Plataforma Conversacional Híbrida (IA + Menús + Call Center)

Plataforma productiva de **CRM Conversacional para WhatsApp Cloud API (Meta v22.0)** diseñada para instituciones educativas multi-empresa (colegios, institutos, universidades). Combina **Inteligencia Artificial multimodal (Gemini / OpenRouter / Groq Whisper)** con **flujos transaccionales exactos**, **Consola Call Center en tiempo real**, **validación automática de comprobantes con emisión de boleta PDF**, **atribución de campañas Facebook/Instagram Ads** y **reportes gerenciales**.

---

## Características Principales

- **Arquitectura Multi-Empresa (`/admin/ia`)**: cada institución tiene su propio contexto IA, medios de pago, dominio web, cola de asesores y **horario Lunes–Domingo**.
- **Motor Híbrido (IA + Menús)**:
  - **IA Conversacional (EVO)**: responde preguntas abiertas con *Strict Grounding*, registra automáticamente preguntas desconocidas en la **Cola de Aprendizaje IA** (`/admin/ia`) y las integra en 1 clic.
  - **Notas de voz**: transcripción automática con Gemini y respaldo Groq Whisper.
  - **Navegación global**: palabras clave (`inicio`, `menu`, `home`, `volver`, `0`) y botones nativos (`CMD_MAIN_MENU`, `CMD_BACK`, `CMD_SWITCH_COMPANY`).
- **Flujo "Soy Estudiante" y Comprobantes Inteligentes (`/admin/comprobantes`)**:
  - Consulta en vivo de `PeriodosEstudiante.php`, `ConsultarPagos.php` (solo cuotas pendientes) y `ConsultarNotas.php`.
  - Recepción exclusiva de imágenes **JPG/JPEG** con **Auditoría IA Bancaria Perú** (extrae `banco_origen`, `banco_destino`, `numero_operacion`, `fecha_hora`, `monto`, `tipo_operacion`, `confianza`).
  - Al aprobar en `/admin/comprobantes`, envía el comprobante a **`SubirComprobante.php`**, decodifica `pdf_base64` y envía la **boleta PDF oficial por WhatsApp** indicando consulta en `intranet.mariategui.edu.pe`.
- **Consola Call Center Omnicanal (`/monitor`)**:
  - Presencia real de 4 estados (**`🟢 Disponible`**, **`🟡 Ocupado`**, **`🔴 No molestar`**, **`⚫ Desconectado`**) con *heartbeat* cada 30s.
  - Regla **"Presencia Primero"**: si hay asesores en verde disponibles (incluso fuera de horario en campañas fuertes), EVO informa cuántos asesores están disponibles y deriva a cola.
  - Alertas sonoras + notificaciones de escritorio + badge pulsante en navbar.
  - **Bloqueo exclusivo atómico (`✋ Tomar chat`)**, **transferencia entre asesores (`🔁 Transferir`)**, **liberación a EVO con CSAT (`✅ Finalizar`)**, **Modo Susurro** y trazabilidad clara en el historial público (`🤖 EVO` vs `👤 Asesor 1` vs `👤 Asesor 2`).
- **Agenda de Citas con Alertas (`/admin/citas`)**:
  - Badge en vivo en el menú con las citas que **tocan llamar HOY**, validación de identidad por DNI externo (`dsgperutech.com`), botón de toma rápida y recordatorio WhatsApp (manual o automático en `worker`).
- **CRM Leads & Marketing (`/admin/leads`)**:
  - Vista Lista y Kanban, Lead Scoring (`frío` / `tibio` / `caliente`), atribución automática de **Facebook/Instagram Click-to-WhatsApp Ads (`referral`)**, envíos HSM masivos respetando `opt_out` (`BAJA`/`STOP`) y exportación CSV.
- **Resiliencia y Escalamiento**:
  - Lock por teléfono (`pg_advisory_lock`), cola persistente opcional en **Redis** (`WEBHOOK_QUEUE_REDIS_URL`), worker dedicado (`qa_chatbot_worker`) para timers de inactividad en 3 etapas, SLA, Drip 20h y recordatorios, además de respaldos automáticos con verificación `gzip -t` y purga por retención (`manage.py purge-old`).

---

## Documentación Detallada

| Documento | Contenido |
|---|---|
| **[docs/ARQUITECTURA.md](docs/ARQUITECTURA.md)** | Diagrama de servicios, flujos de datos, modelo de BD, concurrencia y seguridad. |
| **[docs/DESPLIEGUE_PRODUCCION.md](docs/DESPLIEGUE_PRODUCCION.md)** | Guía paso a paso para pasar a Producción, `.env`, Redis, Nginx, backups cron y troubleshooting. |
| **[docs/MANUAL_OPERACION.md](docs/MANUAL_OPERACION.md)** | Manual práctico por rol: **Administrador**, **Supervisor**, **Asesor Call Center** y **Contabilidad**. |
| **[docs/API_ACADEMICA.md](docs/API_ACADEMICA.md)** | Contratos JSON de endpoints académicos, DNI externo y `SubirComprobante.php`. |
| **[docs/API_CATALOGO.md](docs/API_CATALOGO.md)** | Contrato del catálogo de sedes/ofertas en vivo (opcional). |

---

## Arranque Rápido (Docker Compose)

```bash
cp .env.example .env
nano .env                           # completa tus credenciales reales
sudo docker compose build && sudo docker compose up -d
sudo docker compose ps              # app, worker y redis en estado Up/healthy
```

## Ejecutar Pruebas Automatizadas

```bash
sudo docker run --rm --entrypoint sh -v "$PWD":/src -w /src qa-chatbot:latest \
  -c "pip install -q --target /tmp/pydeps pytest && PYTHONPATH=/tmp/pydeps python -m pytest -q -p no:cacheprovider"
```
