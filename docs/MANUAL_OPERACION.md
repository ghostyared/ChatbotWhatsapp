# Manual de Operación por Roles — EVO CRM WhatsApp

Esta guía explica cómo opera cada perfil del equipo dentro del CRM sin confusión entre módulos.

---

## 1. Mapa Rápido de Módulos

| Pantalla | Uso principal | Roles con acceso |
|---|---|---|
| **`/dashboard`** | Analítica gerencial, filtro por empresa, KPIs EVO y **Rendimiento Call Center por Asesor**. | Administrador |
| **`/monitor`** *(Consola Call Center)* | **Atención en vivo:** cambiar estado (`🟢/🟡/🔴`), alertas sonoras, tomar chats, transferir a otro asesor, enviar multimedia/atajos y finalizar devolviendo a EVO. | Admin, Supervisor, Call Center, Lector (solo lectura) |
| **`/admin/leads`** *(Leads CRM)* | Seguimiento comercial (Lista/Kanban), campañas de Facebook Ads, etiquetas, resultados de llamada y envíos HSM. | Admin, Supervisor, Call Center |
| **`/admin/citas`** *(Agenda de Citas)* | Llamadas y visitas agendadas con **badge en vivo de citas de HOY**, toma en 1 clic y recordatorios WhatsApp. | Admin, Supervisor, Call Center |
| **`/admin/comprobantes`** | Revisión de vouchers JPG auditados por IA, envío a Recaudo (`SubirComprobante.php`) y entrega automática de boleta PDF por WhatsApp. | Admin, Contabilidad |
| **`/admin/ia`** | Empresas (contexto aislado, medios de pago, **horarios Lunes–Domingo**), Cola de Aprendizaje IA, Campañas Ads, Biblioteca multimedia, Plantillas `/atajos` y Webhooks. | Administrador |
| **`/admin/editor`** | Editor visual de nodos, botones, listas y brochures PDF del menú estructurado. | Administrador |
| **`/admin/endpoints`** | Configuración y pruebas en vivo de APIs externas (Periodos, Pagos, Notas, Recaudo, DNI). | Administrador |
| **`/admin/usuarios`** | Creación de cuentas, roles, empresa asignada y límite de chats simultáneos (`max_chats`). | Administrador |

---

## 2. Guía para Asesores Call Center (`callcenter`)

1. **Al iniciar turno:** inicia sesión y verifica en la barra superior que tu estado esté en **`🟢 Disponible`** y la campanita **`🔔`** activa para escuchar alertas sonoras.
2. **Cambiar estado:**
   - **`🟢 Disponible`**: recibes alertas y cuentas como asesor en línea (incluso en campañas fuera de horario).
   - **`🟡 Ocupado`**: sigues atendiendo tus chats actuales, pero no recibes nuevas alertas.
   - **`🔴 No molestar`**: pausa temporal (almuerzo/reunión).
   - Al cerrar sesión (o cerrar la pestaña por > 3 min), pasas automáticamente a **`⚫ Desconectado`**.
3. **Atender un chat en cola (`/monitor`):**
   - Abre la pestaña **`🔔 Cola`** y pulsa **`✋ Tomar chat`**. El chat queda bloqueado en exclusiva para ti (otros asesores pueden leer el historial pero no escribir).
   - Usa la **Ficha IA** superior para ver el resumen sin repetir preguntas al padre.
   - Usa los **atajos** (`/saludo`, `/duda`, `/espera`, `/cierre`) o **`Enviar Imagen / Video / PDF`**.
4. **Transferir a otro asesor:** pulsa **`🔁 Transferir`**, elige un compañero en **`🟢 Disponible`**, escribe una nota interna de contexto y confirma.
5. **Finalizar atención:** pulsa **`✅ Finalizar`** para devolver el chat a EVO IA (opcionalmente enviando la encuesta CSAT).
6. **Citas de Hoy (`/admin/citas`):** revisa el badge ámbar en **`📅 Citas`**, toma tus llamadas pendientes del bloque **Agenda prioritaria de HOY**, llama/escribe y márcalas como **`✅ Lista`** o **`📵 No contestó`**.

---

## 3. Guía para Contabilidad (`contabilidad`)

1. Ingresa a **`/admin/comprobantes`** (el badge rojo indica cuántos vouchers esperan revisión).
2. Filtra por empresa si es necesario y revisa los datos ya extraídos por la IA: **Estudiante, DNI, Periodo, Cuota (`IdCuota`), Banco Origen/Destino, Monto, N° Operación, Fecha y Confianza IA**.
3. Abre la imagen JPG en **`Ver (KB)`** para validar visualmente. Si necesitas ajustar un campo (ej. `Banco Destino` o `IdCuota`), corrígelo en la misma fila.
4. Pulsa **`✔ Aprobar y Enviar Boleta`**:
   - El sistema registra el pago en `SubirComprobante.php`, guarda el número de boleta y envía el **PDF oficial al WhatsApp del padre** junto con el aviso de auditoría bancaria y el enlace a `intranet.mariategui.edu.pe`.
   - Si el voucher es inválido o duplicado, escribe el motivo y pulsa **`✖ Rechazar`** (el padre recibe la observación automáticamente).

---

## 4. Guía para Administrador y Supervisor (`admin` / `supervisor`)

- **Supervisión en vivo:** en `/monitor` puedes usar **`🔒 Susurro`** (nota interna invisible para el cliente) y **`🛡️ Takeover`** (reasignar un chat de emergencia).
- **Entrenamiento continuo de EVO IA (`/admin/ia`):** revisa semanalmente la **Cola de Aprendizaje IA**; escribe la respuesta oficial y presiona **"Aprobar e Integrar en IA"** para que EVO aprenda automáticamente.
- **Reportes:** usa `/dashboard` (con filtro por empresa y tabla de rendimiento Call Center) y exporta CSV desde **`Exportar KPIs (CSV)`** y **`/admin/leads`**.
