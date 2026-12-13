# Arquitectura Técnica — EVO CRM WhatsApp

## 1. Diagrama General de Servicios

```mermaid
flowchart LR
    WA["WhatsApp Cloud API (Meta v22.0)"] <-->|HTTPS Webhook + Graph API| NGX["Nginx Reverse Proxy"]
    NGX <--> APP["qa_chatbot\nFlask + Gunicorn gthread"]
    APP <--> PG["PostgreSQL (Externo)\nBD + pg_advisory_lock"]
    APP <-->|Rate Limit + Cola Webhook| RED["qa_chatbot_redis\nRedis 7 Alpine"]
    WRK["qa_chatbot_worker\nTimers + Consumidor Redis"] <--> PG
    WRK <--> RED
    WRK -->|Alertas / Inactividad / Recordatorios| WA
    APP <-->|Texto, Audio, Visión Comprobantes| IA["Gemini / OpenRouter / Groq"]
    APP <-->|Periodos, Pagos, Notas, Recaudo PDF| ACAD["api.mariategui.edu.pe"]
    APP <-->|Validación Identidad DNI| DNI["dsgperutech.com"]
```

## 2. Estructura del Código

| Ruta | Responsabilidad |
|---|---|
| `app/__init__.py` | Fábrica Flask, seguridad (CSRF, headers, Rate Limit, ProxyFix), context processors (`brand`, `pendientes_comprobantes`, `citas_hoy_count`). |
| `app/models.py` | Modelos SQLAlchemy (`Empresa`, `Usuario`, `Mensaje`, `Conversacion`, `Comprobante`, `Lead`, `Cita`, `EventoAtencion`, `PreguntaPendiente`, `ReglaCampana`, `PlantillaRapida`, `MaterialComercial`, `WebhookSaliente`, `ApiEndpoint`, `UsuarioSistema`, `AuditoriaAdmin`). |
| `app/routes.py` | Webhook Meta (`GET/POST /webhook`), panel admin, Consola Call Center (`/monitor`, `/api/chat/<tel>/*`), Leads, Citas, Comprobantes, IA, Endpoints y KPIs. |
| `app/bot_logic.py` | Orquestador central: verificación `opt_out`, transcripción de audio, atribución `referral` de Ads, middleware global de navegación (`inicio`/`menu`/`CMD_MAIN_MENU`), ruteo hacia flujos o IA. |
| `app/asistente.py` | Motor conversacional IA con herramientas (*function calling*), contexto aislado por empresa, *Strict Grounding*, registro de `[SIN_CONTEXTO]` y derivación a Call Center. |
| `app/ia_gemini.py` / `app/ia_openrouter.py` | Proveedores IA, cadena de fallback de modelos, transcripción de voz (Gemini + Groq Whisper) y auditoría visual bancaria de comprobantes JPG. |
| `app/callcenter.py` | Presencia en tiempo real (4 estados + heartbeat TTL 180s), matriz horaria L–D por empresa, regla *Presencia Primero*, detección de citas de hoy y métricas por asesor. |
| `app/flujos/comprobante.py` | Flujo de comprobantes (Periodos -> Cuotas Pendientes -> Solo JPG -> Auditoría IA -> Nota) + integración `SubirComprobante.php` y reenvío de boleta PDF (`pdf_base64` -> `subir_media` -> `enviar_documento`). |
| `app/flujos/asesor.py` | Flujo guiado de citas/asesor con validación de DNI externo y confirmación en 1 clic. |
| `app/flujos/alumno.py` | Autogestión de estudiantes (Periodos, Notas, Cuotas, Comunicados) con tope diario. |
| `app/timers.py` | Worker background: SLA de cola, cierre por inactividad en 3 etapas, Drip 20h, recordatorios automáticos de citas y consumidor de cola Redis. |
| `app/webhook_queue.py` | Cola persistente en Redis (`evo:webhook:queue` + reintentos + `evo:webhook:deadletter`) con fallback transparente a `ThreadPoolExecutor`. |
| `app/crypto.py` | Cifrado simétrico Fernet derivado de `SECRET_KEY` para tokens de endpoints y secretos de webhooks en BD. |
| `manage.py` | Comandos CLI: `init-db` (migraciones idempotentes + índices), `reset-admin`, `reset-menu`, `seed-demo-crm`, `purge-old`. |

## 3. Concurrencia, Aislamiento y Seguridad

1. **Aislamiento por teléfono:** Ningún chat comparte estado en memoria RAM. Toda conversación se procesa bajo `pg_advisory_lock(hash64(telefono))` en PostgreSQL y se deduplica por `Mensaje.wa_id`.
2. **Toma atómica de chats:** `/api/chat/<tel>/tomar` usa `UPDATE ... WHERE estado_chat != 'atendido'` evitando que dos asesores tomen el mismo chat simultáneamente.
3. **Seguridad web:** Firma HMAC-SHA256 obligatoria en `/webhook` (`X-Hub-Signature-256`), CSRF en todos los formularios y APIs autenticadas, bloqueo por fuerza bruta en `/login`, RBAC por rol en cada ruta, cifrado Fernet de tokens en BD y enmascaramiento de DNIs (`****5678`) en logs.
