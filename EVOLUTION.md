# Integración Evolution API (WhatsApp → CRM)

Esta integración permite **registrar automáticamente los leads** que escriben por WhatsApp usando tu instancia de **Evolution API**. El CRM **no envía mensajes**: solo recibe eventos, registra y clasifica al lead en Google Sheets. El agente de Meta sigue encargándose de la conversación.

## Flujo

```text
WhatsApp / Evolution API (VPS)
        │  webhook POST /webhooks/evolution?token=...
        │  eventos: MESSAGES_UPSERT, CONNECTION_UPDATE, QRCODE_UPDATED
        ▼
CRM Flask
  ├─ valida token del webhook
  ├─ ignora mensajes propios (fromMe), grupos, broadcasts y otros eventos
  ├─ deduplica por message_id (SQLite)
  ├─ obtiene el celular (resuelve LID → número si aplica)
  ├─ clasifica interés según el primer mensaje
  ├─ asigna agente por Round Robin
  └─ agrega fila a Google Sheets (Estado = Nuevo)
```

## Variables de entorno

Añade a `.env` (ver `.env.example`):

```env
EVOLUTION_API_URL=https://evo.tu-dominio.com
EVOLUTION_API_KEY=tu_api_key
EVOLUTION_INSTANCE=tu_instancia
EVOLUTION_WEBHOOK_TOKEN=secreto_largo_aleatorio
CRM_PUBLIC_URL=https://crm.tu-dominio.com
EVOLUTION_POLL_SECONDS=120
EVOLUTION_BLOCKED_NUMBERS=17015557208
```

Genera el token del webhook con:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

> El webhook de Evolution API v2 no viene firmado criptográficamente. Por eso el CRM exige `?token=...` (o header `X-Evolution-Token`) y rechaza cualquier petición sin el token correcto.

## Configurar el webhook

Opción A (desde el CRM): inicia sesión como **admin**, entra a **WhatsApp** en el menú y pulsa **Configurar webhook en Evolution**. Esto llama a:

```http
POST {EVOLUTION_API_URL}/webhook/set/{EVOLUTION_INSTANCE}
apikey: {EVOLUTION_API_KEY}
Content-Type: application/json

{
  "webhook": {
    "enabled": true,
    "url": "https://crm.tu-dominio.com/webhooks/evolution?token=...",
    "byEvents": false,
    "base64": false,
    "events": ["MESSAGES_UPSERT", "CONNECTION_UPDATE", "QRCODE_UPDATED"]
  }
}
```

Opción B (por CLI):

```bash
python scripts/evolution_check.py setup-webhook https://crm.tu-dominio.com
```

> Asegúrate de que Evolution API pueda alcanzar `CRM_PUBLIC_URL` por HTTP/HTTPS.

## Cómo se registra y clasifica el lead

- **Estado inicial:** `Nuevo`.
- **Nombre:** `pushName` de WhatsApp (se completa también si un lead existente no tenía nombre).
- **Interés:** se detecta por palabras clave del primer mensaje (`Ingeniería de Sistemas`, `Administración`, `Medicina`, códigos como `ADM`/`SIS`, etc.). Si no hay coincidencia se guarda `Sin especificar`.
- **Observaciones:** `Mensaje inicial: <texto>` (truncado a 500 caracteres).
- **Nota interna:** `LID: <codigo>` si WhatsApp envió un LID, más `WhatsApp Evolution`.
- **Agente:** Round Robin (mismo comportamiento que el alta manual).
- **Fecha registro:** fecha del `messageTimestamp` (formato `DD/MM/YYYY`).
- **Duplicados:** se compara el celular normalizado (sin importar `+`, espacios o guiones). Si el lead ya existe no se duplica; solo se completa el nombre si estaba vacío.
- **Números bloqueados:** `EVOLUTION_BLOCKED_NUMBERS` (lista separada por comas, ej. `17015557208`). Los mensajes de esos números se ignoran antes de crear/actualizar leads y solo quedan en el historial de eventos como `lead_ignored`. Útil para excluir al agente de Meta u otros números internos.
- **Idempotencia:** cada `key.id` de mensaje se guarda en SQLite; si Evolution reintenta el webhook no se crea otra fila.

## Manejo de LID (WhatsApp ya no envía siempre el teléfono)

WhatsApp está migrando a identificadores `@lid` (`123456789012345@lid`) en lugar del JID clásico con teléfono (`56912345678@s.whatsapp.net`). El CRM intenta obtener el número en este orden:

1. **Datos del propio evento:** `key.remoteJidAlt`, `key.senderPn`, `participantAlt`, `participantPn` (según versión de Evolution/Baileys).
2. **Caché local SQLite (`whatsapp_contacts`):** cada vez que el evento trae LID + teléfono se guarda la relación; también se guarda cuando se resuelve por API.
3. **`POST /chat/fetchProfile/{instance}`** con `{"number": "<lid>@lid"}` y se inspecciona `wuid` (si devuelve `@s.whatsapp.net`).
4. **`POST /chat/whatsappNumbers/{instance}`** con `{"numbers": ["<lid>@lid"]}`.
5. **`POST /chat/findContacts/{instance}`** con `{"where": {"remoteJid": "<lid>@lid"}}` (solo se acepta si la respuesta corresponde exactamente a ese LID para evitar asociar un contacto equivocado).

Si ninguna estrategia consigue el número, el lead **no se pierde**: se registra con `Celular = LID:<codigo>` y `Nota interna = LID: <codigo> (numero pendiente de resolver)`. Cuando más adelante llegue un evento con el teléfono para ese LID, el CRM localiza la fila existente y actualiza la celda Celular automáticamente.

### Probar la resolución de LID en vivo contra tu VPS

Con `.env` configurado:

```bash
python scripts/evolution_check.py status
python scripts/evolution_check.py probe-lid 123456789012345
python scripts/evolution_check.py lookup-number 56912345678
python scripts/evolution_check.py sync
python scripts/evolution_check.py connect
```

`probe-lid` muestra la respuesta cruda de los tres endpoints y el resultado de `resolve_lid_to_phone`. Si tu versión de Evolution aún no expone el mapeo LID→PN en ninguno, el CRM seguirá funcionando con `remoteJidAlt`/`senderPn` cuando vengan en el webhook y con el placeholder `LID:` cuando no.

## Estado de conexión y sesiones cerradas

Evolution API usa una conexión tipo **WhatsApp Web / Baileys** (dispositivo vinculado). Si esa sesión se cierra, no llegan eventos y los leads dejan de registrarse automáticamente. El CRM detecta esto de dos formas:

- **Webhook `CONNECTION_UPDATE`** (inmediato): guarda estado `open` / `connecting` / `close`, motivo (`statusReason`) y perfil.
- **Polling periódico** cada `EVOLUTION_POLL_SECONDS` (default 120 s) a `GET /instance/connectionState/{instance}`: detecta cierres silenciosos o si Evolution quedó inaccesible (estado `unknown` con error).

Cuando hay un problema, **todas las pantallas del CRM muestran un banner** de advertencia para usuarios autenticados. Los supervisores (marketing/admin) ven un enlace a **WhatsApp** (`/config/whatsapp`) con:

- estado actual, motivo de desconexión (401 sesión cerrada, 440 sesión reemplazada, 428 conexión perdida, etc.), última verificación y perfil/WUID;
- botón **Verificar ahora**;
- botón **Configurar webhook en Evolution** (admin);
- botón **Ver QR de reconexión** (admin) que solicita `GET /instance/connect/{instance}` y muestra el QR o código de emparejamiento;
- historial de eventos (`whatsapp_events`): conexión, resolución de LID, leads creados/duplicados, errores.

## Coexistencia: agente de Meta + WhatsApp Web + Evolution API

Puntos importantes revisados:

1. **Evolution API no es el agente de Meta.** Evolution se conecta como un dispositivo vinculado más de WhatsApp Web/Baileys sobre el mismo número. El agente de Meta (Cloud API) y Evolution pueden convivir solo si se respetan las limitaciones de sesiones.
2. **WhatsApp Web/Evolution comparten el cupo de dispositivos vinculados.** Abrir otra sesión de WhatsApp Web, re-vincular o cerrar sesión desde el teléfono puede desplazar/cerrar la sesión de Evolution (motivos típicos `401` logout y `440` sesión reemplazada). Por eso el CRM avisa cuando eso ocurre.
3. **Coexistencia oficial de Meta** (Cloud API + app WhatsApp Business) está pensada para la *app WhatsApp Business* con onboarding de coexistencia; no está garantizada con clientes no oficiales tipo Baileys. Además, con coexistencia activa hay reportes de que Baileys puede no descifrar mensajes entrantes (faltan metadatos de sesión), y las sesiones pueden cerrarse/re-vincularse. En ese escenario, recibir leads por el webhook oficial de Meta/Cloud API es más estable que depender de Evolution.
4. **El CRM no envía mensajes** por Evolution, lo que reduce riesgos de baneo/conflictos, pero **la recepción depende de que la sesión de Evolution esté `open`**.
5. **Recomendaciones prácticas:**
   - Mantener Evolution como un dispositivo vinculado dedicado y evitar abrir/cerrar otras sesiones de WhatsApp Web con la misma cuenta.
   - Revisar el banner/estado ante cualquier `close` y use **Ver QR de reconexión**.
   - Si el agente de Meta usa Cloud API sobre el mismo número, evaluar recibir los leads por el webhook oficial de Meta (y dejar Evolution solo como respaldo o usar otro número), porque la coexistencia con Baileys puede generar cierres y mensajes no descifrables.
   - Usar un número de WhatsApp distinto para Evolution si se necesita estabilidad total sin interferir con el agente de Meta.

## Pruebas locales

```bash
python tests/test_evolution.py
python tests/run_all.py
```

La suite cubre: rechazo de token inválido, filtrado de mensajes propios/grupos, alta con clasificación de interés, Round Robin, deduplicación por message id y por celular normalizado, resolución de LID por `remoteJidAlt`, `senderPn`, API (`fetchProfile`) y caché, placeholder `LID:` y actualización posterior, banner/estado de conexión, página de configuración, verificación manual, configuración de webhook y error de polling.
