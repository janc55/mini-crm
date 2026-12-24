"""Integracion con Evolution API.

- Recibe webhooks de Evolution (MESSAGES_UPSERT, CONNECTION_UPDATE, QRCODE_UPDATED).
- Registra leads nuevos en Google Sheets sin enviar mensajes (solo lectura/registro).
- Resuelve el telefono real cuando WhatsApp envia un @lid como identificador.
- Mantiene el estado de conexion de la instancia para avisar en el CRM si se cierra.
"""
import hmac
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

from flask import (
    Blueprint, flash, jsonify, redirect, render_template, request, url_for
)

from auth import requires_role
from models import (
    WhatsAppContact, WhatsAppMessage, format_phone, get_whatsapp_events,
    get_whatsapp_status, log_whatsapp_event, normalize_name, normalize_phone,
    now_str, phones_match, save_whatsapp_status,
)

logger = logging.getLogger(__name__)

evolution_bp = Blueprint('evolution', __name__)

DEFAULT_INTEREST = 'Sin especificar'
DEFAULT_EVENTS = ['MESSAGES_UPSERT', 'CONNECTION_UPDATE', 'QRCODE_UPDATED']

STATUS_REASONS = {
    200: 'Cierre normal',
    401: 'Sesion cerrada / logout',
    402: 'Pago requerido',
    403: 'Prohibido / cuenta bloqueada',
    406: 'Sesion invalida',
    408: 'Timeout de conexion (reintento automatico)',
    428: 'Conexion perdida (reintento automatico)',
    440: 'Sesion reemplazada por otro dispositivo',
    500: 'Error del servidor',
}


class EvolutionApiError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _env(name, default=''):
    return (os.environ.get(name) or default).strip()


def get_evolution_config():
    try:
        poll_seconds = int(_env('EVOLUTION_POLL_SECONDS', '120') or '120')
    except ValueError:
        poll_seconds = 120
    if poll_seconds < 30:
        poll_seconds = 30
    return {
        'url': _env('EVOLUTION_API_URL').rstrip('/'),
        'api_key': _env('EVOLUTION_API_KEY'),
        'instance': _env('EVOLUTION_INSTANCE'),
        'webhook_token': _env('EVOLUTION_WEBHOOK_TOKEN'),
        'public_url': _env('CRM_PUBLIC_URL').rstrip('/'),
        'poll_seconds': poll_seconds,
    }


def is_evolution_configured():
    cfg = get_evolution_config()
    return bool(cfg['url'] and cfg['api_key'] and cfg['instance'])


def get_poll_seconds():
    return get_evolution_config()['poll_seconds']


def get_blocked_numbers():
    """Numeros de WhatsApp que el CRM debe ignorar (coma/espacio/semicolon)."""
    raw = _env('EVOLUTION_BLOCKED_NUMBERS')
    blocked = set()
    for part in re.split(r'[,;\r\n]+', raw):
        digits = normalize_phone(part).lstrip('0')
        if digits:
            blocked.add(digits)
    return blocked


def is_blocked_phone(phone):
    digits = normalize_phone(phone).lstrip('0')
    return bool(digits and digits in get_blocked_numbers())


# ---------------------------------------------------------------------------
# Cliente HTTP (solo stdlib, sin dependencias extra)
# ---------------------------------------------------------------------------

def _evolution_request(method, path, payload=None, timeout=10):
    """Ejecuta una peticion a Evolution API. Lanza EvolutionApiError si falla."""
    cfg = get_evolution_config()
    if not (cfg['url'] and cfg['api_key'] and cfg['instance']):
        raise EvolutionApiError(
            'Evolution API no esta configurada (EVOLUTION_API_URL / EVOLUTION_API_KEY / EVOLUTION_INSTANCE).'
        )
    url = f"{cfg['url']}{path}"
    data = None
    headers = {
        'apikey': cfg['api_key'],
        'User-Agent': 'MiniCRM-Evolution/1.0',
        'Accept': 'application/json',
    }
    if payload is not None:
        data = json.dumps(payload).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode('utf-8', errors='replace')
            if not raw:
                return {}
            try:
                return json.loads(raw)
            except ValueError:
                return {'raw': raw}
    except urllib.error.HTTPError as e:
        body = ''
        try:
            body = e.read().decode('utf-8', errors='replace')
        except Exception:
            pass
        raise EvolutionApiError(f'HTTP {e.code}: {body[:300]}', status=e.code)
    except Exception as e:
        raise EvolutionApiError(str(e))


def _instance_path(path, instance=None):
    inst = instance or get_evolution_config()['instance']
    return f"{path}/{urllib.parse.quote(inst, safe='')}"


# ---------------------------------------------------------------------------
# Helpers de JID / telefono / LID
# ---------------------------------------------------------------------------

def _clean_jid(value):
    if not isinstance(value, str):
        return ''
    # Quita sufijo de dispositivo: 56912345678:12@s.whatsapp.net -> 56912345678@s.whatsapp.net
    return re.sub(r':\d+(?=@)', '', value.strip())


def is_phone_jid(value):
    value = _clean_jid(value)
    return value.endswith('@s.whatsapp.net') or value.endswith('@c.us')


def is_lid_jid(value):
    return _clean_jid(value).endswith('@lid')


def digits_from_jid(value):
    value = _clean_jid(value)
    if '@' not in value:
        return normalize_phone(value)
    local = value.split('@', 1)[0]
    digits = re.sub(r'\D', '', local)
    return digits


def phone_from_jid(value):
    if not is_phone_jid(value):
        return ''
    digits = digits_from_jid(value)
    if 6 <= len(digits) <= 20:
        return digits
    return ''


def normalize_event_name(event):
    return re.sub(r'[.\-\s]+', '_', str(event or '').strip()).upper()


def _collect_identities(obj):
    """Busca JIDs de telefono y LID en un dict de Evolution (key, contacto o respuesta)."""
    phone = ''
    lid = ''
    if not isinstance(obj, dict):
        return phone, lid
    fields = (
        'remoteJidAlt', 'senderPn', 'senderPnAlt', 'participantAlt',
        'participantPn', 'remoteJid', 'participant', 'jid', 'wuid',
        'remoteJidAlt', 'number', 'phone',
    )
    for field in fields:
        value = obj.get(field)
        if not isinstance(value, str):
            continue
        if is_phone_jid(value):
            phone = phone or phone_from_jid(value)
        elif is_lid_jid(value):
            lid = lid or digits_from_jid(value)
    return phone, lid


def _find_phone_in_response(obj, depth=0, exclude_lid=None):
    """Extrae el primer JID de telefono valido de una respuesta JSON de Evolution."""
    if depth > 5 or obj is None:
        return ''
    if isinstance(obj, str):
        if is_phone_jid(obj):
            digits = phone_from_jid(obj)
            if digits and digits != exclude_lid:
                return digits
        return ''
    if isinstance(obj, list):
        for item in obj:
            found = _find_phone_in_response(item, depth + 1, exclude_lid)
            if found:
                return found
        return ''
    if isinstance(obj, dict):
        # Prioridad a campos conocidos que representan la identidad del contacto.
        for key in ('wuid', 'jid', 'remoteJidAlt', 'remoteJid', 'number', 'phone'):
            if key in obj:
                found = _find_phone_in_response(obj.get(key), depth + 1, exclude_lid)
                if found:
                    return found
        for value in obj.values():
            found = _find_phone_in_response(value, depth + 1, exclude_lid)
            if found:
                return found
    return ''


def format_whatsapp_timestamp(ts):
    """Convierte messageTimestamp (segundos o ms) a DD/MM/YYYY. Fallback: hoy."""
    try:
        value = int(float(ts))
        if value > 10 ** 12:
            value = value // 1000
        if value > 0:
            return datetime.fromtimestamp(value).strftime('%d/%m/%Y')
    except (TypeError, ValueError, OSError, OverflowError):
        pass
    return datetime.now().strftime('%d/%m/%Y')


# ---------------------------------------------------------------------------
# Resolucion LID -> telefono
# ---------------------------------------------------------------------------

def resolve_lid_to_phone(lid_digits, push_name=None):
    """Intenta resolver un LID a telefono usando cache local y endpoints de Evolution.

    Estrategias en orden:
      1. Cache local SQLite (whatsapp_contacts).
      2. POST /chat/fetchProfile con number="<lid>@lid" (respuesta wuid).
      3. POST /chat/whatsappNumbers con ["<lid>@lid"].
      4. POST /chat/findContacts con where.remoteJid="<lid>@lid".

    Devuelve digitos del telefono o None si no se pudo resolver.
    """
    lid_digits = re.sub(r'\D', '', str(lid_digits or ''))
    if not lid_digits:
        return None

    cached = WhatsAppContact.get_phone_by_lid(lid_digits)
    if cached:
        return cached

    if not is_evolution_configured():
        return None

    instance = get_evolution_config()['instance']
    lid_jid = f'{lid_digits}@lid'

    # 1) fetchProfile sobre el LID: devuelve wuid con el JID de telefono si lo conoce.
    try:
        resp = _evolution_request(
            'POST', _instance_path('/chat/fetchProfile', instance), {'number': lid_jid}
        )
        phone = _find_phone_in_response(resp, exclude_lid=lid_digits)
    except EvolutionApiError as e:
        logger.info('LID %s: fetchProfile fallo: %s', lid_digits, e)
        phone = ''

    # 2) whatsappNumbers acepta el LID y devuelve el JID resuelto.
    if not phone:
        try:
            resp = _evolution_request(
                'POST', _instance_path('/chat/whatsappNumbers', instance),
                {'numbers': [lid_jid]}
            )
            entries = resp if isinstance(resp, list) else [resp]
            if len(entries) == 1:
                phone = _find_phone_in_response(entries[0], exclude_lid=lid_digits)
            else:
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    number = str(entry.get('number') or '')
                    if lid_digits in number:
                        phone = _find_phone_in_response(entry, exclude_lid=lid_digits)
                        if phone:
                            break
        except EvolutionApiError as e:
            logger.info('LID %s: whatsappNumbers fallo: %s', lid_digits, e)
            phone = ''

    # 3) findContacts filtrado por remoteJid. Solo se acepta si la respuesta
    # corresponde claramente a este LID (evita asociar un contacto ajeno si la API
    # ignora el filtro en alguna version).
    if not phone:
        try:
            resp = _evolution_request(
                'POST', _instance_path('/chat/findContacts', instance),
                {'where': {'remoteJid': lid_jid}}
            )
            if isinstance(resp, list) and len(resp) == 1 and isinstance(resp[0], dict):
                contact = resp[0]
                remote = _clean_jid(contact.get('remoteJid') or '')
                contact_blob = json.dumps(contact, ensure_ascii=False, default=str)
                if remote == lid_jid or lid_digits in contact_blob:
                    phone = _find_phone_in_response(contact, exclude_lid=lid_digits)
        except EvolutionApiError as e:
            logger.info('LID %s: findContacts fallo: %s', lid_digits, e)
            phone = ''

    if phone:
        WhatsAppContact.save(lid_digits, phone=phone, push_name=push_name)
        log_whatsapp_event(
            'lid_resolved', instance=instance, state=None,
            detail=f'LID {lid_digits} -> +{phone}'
        )
        return phone
    return None


# ---------------------------------------------------------------------------
# Clasificacion y extraccion de mensajes
# ---------------------------------------------------------------------------

def _message_text_from_dict(message, depth=0):
    if not isinstance(message, dict) or depth > 3:
        return ''
    for key in ('conversation', 'text'):
        value = message.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    nested_fields = (
        'extendedTextMessage', 'imageMessage', 'videoMessage',
        'documentMessage', 'audioMessage', 'buttonsResponseMessage',
        'listResponseMessage', 'templateButtonReplyMessage',
        'interactiveResponseMessage', 'contactMessage', 'locationMessage',
    )
    for field in nested_fields:
        nested = message.get(field)
        if not isinstance(nested, dict):
            continue
        for key in ('text', 'caption', 'selectedDisplayText', 'title',
                    'description', 'name', 'address'):
            value = nested.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    for wrapper in ('ephemeralMessage', 'viewOnceMessage', 'viewOnceMessageV2'):
        nested = message.get(wrapper)
        if isinstance(nested, dict) and isinstance(nested.get('message'), dict):
            text = _message_text_from_dict(nested['message'], depth + 1)
            if text:
                return text
    return ''


def extract_message_text(data):
    if not isinstance(data, dict):
        return ''
    message = data.get('message')
    if isinstance(message, dict):
        return _message_text_from_dict(message)
    return ''


def extract_message_info(payload):
    """Normaliza un webhook MESSAGES_UPSERT a un dict simple, o None si no aplica."""
    data = payload.get('data')
    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict):
        return None

    key = data.get('key')
    if not isinstance(key, dict):
        key = {}

    remote_jid = _clean_jid(key.get('remoteJid') or '')
    from_me = bool(key.get('fromMe'))
    is_group = (
        remote_jid.endswith('@g.us')
        or remote_jid == 'status@broadcast'
        or remote_jid.endswith('@newsletter')
    )

    phone, lid = _collect_identities(key)
    extra_phone, extra_lid = _collect_identities({
        'senderPn': data.get('senderPn'),
        'remoteJidAlt': data.get('remoteJidAlt'),
        'jid': data.get('jid'),
        'wuid': data.get('wuid'),
    })
    phone = phone or extra_phone
    lid = lid or extra_lid

    message_id = key.get('id') or data.get('id') or ''
    push_name = ''
    for field in ('pushName', 'notifyName', 'verifiedBizName'):
        value = data.get(field)
        if isinstance(value, str) and value.strip():
            push_name = value.strip()
            break
    text = extract_message_text(data)
    timestamp = data.get('messageTimestamp') or data.get('timestamp') or ''
    instance = payload.get('instance') or data.get('instance') or ''
    if isinstance(instance, dict):
        instance = instance.get('instanceName') or instance.get('name') or ''

    return {
        'message_id': str(message_id) if message_id else '',
        'instance': str(instance) if instance else '',
        'remote_jid': remote_jid,
        'from_me': from_me,
        'is_group': is_group,
        'phone': phone or '',
        'lid': lid or '',
        'push_name': push_name,
        'text': text,
        'fecha_registro': format_whatsapp_timestamp(timestamp),
    }


_INTEREST_KEYWORDS = {
    'administracion': 'Administración de Empresas',
    'auditoria': 'Auditoría',
    'sistemas': 'Ingeniería de Sistemas',
    'ingenieria': 'Ingeniería de Sistemas',
    'ingenieria de sistemas': 'Ingeniería de Sistemas',
    'derecho': 'Derecho',
    'medicina': 'Medicina',
    'odontologia': 'Odontología',
    'enfermeria': 'Enfermería',
    'protesis': 'Prótesis Dental',
    'protesis dental': 'Prótesis Dental',
    'gastronomia': 'Gastronomía, Turismo y Hotelería',
    'turismo': 'Gastronomía, Turismo y Hotelería',
    'hoteleria': 'Gastronomía, Turismo y Hotelería',
    'guias de turismo': 'Curso Guías de Turismo',
    'guia de turismo': 'Curso Guías de Turismo',
    'atencion y servicio': 'Curso Atención y Servicio',
    'servicio al cliente': 'Curso Atención y Servicio',
}


def _keyword_in_text(keyword, text_norm):
    if not keyword:
        return False
    pattern = r'(?<!\w)' + re.escape(keyword) + r'(?!\w)'
    return re.search(pattern, text_norm) is not None


def classify_interest(text):
    """Clasifica el interes a partir del primer mensaje. Fallback: 'Sin especificar'."""
    if not text:
        return DEFAULT_INTEREST
    text_norm = normalize_name(text)
    if not text_norm:
        return DEFAULT_INTEREST

    # Import lazy para evitar import circular con app.py
    try:
        from app import INTERESES
    except Exception:
        INTERESES = []

    best = None
    best_len = 0

    for value, label in INTERESES:
        if value == 'Otro':
            continue
        candidates = [value, label.split('(')[0].strip()]
        match = re.search(r'\(([^)]+)\)', label)
        if match:
            code = match.group(1).strip()
            if 2 <= len(code) <= 4 and code.isalpha():
                candidates.append(code)
        for candidate in candidates:
            cand_norm = normalize_name(candidate)
            if cand_norm and len(cand_norm) > best_len and _keyword_in_text(cand_norm, text_norm):
                best = value
                best_len = len(cand_norm)

    for keyword, value in _INTEREST_KEYWORDS.items():
        kw_norm = normalize_name(keyword)
        if len(kw_norm) > best_len and _keyword_in_text(kw_norm, text_norm):
            best = value
            best_len = len(kw_norm)

    return best or DEFAULT_INTEREST


# ---------------------------------------------------------------------------
# Registro de lead en Google Sheets
# ---------------------------------------------------------------------------

def _next_numero(leads):
    max_numero = 0
    for lead in leads:
        try:
            n = int(lead.get('numero') or 0)
            if n > max_numero:
                max_numero = n
        except (ValueError, TypeError):
            continue
    return str(max_numero + 1)


def _update_lead_cells(sheet, row_idx, updates):
    """Actualiza celdas B (celular) y/o C (nombre) de una fila existente."""
    if 'celular' in updates and 'nombre' in updates:
        sheet.update(values=[[updates['celular'], updates['nombre']]], range_name=f'B{row_idx}:C{row_idx}')
    elif 'celular' in updates:
        sheet.update(values=[[updates['celular']]], range_name=f'B{row_idx}')
    elif 'nombre' in updates:
        sheet.update(values=[[updates['nombre']]], range_name=f'C{row_idx}')


def process_lead_message(info):
    """Crea (o detecta duplicado) el lead en el sheet a partir de un mensaje entrante."""
    phone = re.sub(r'\D', '', info.get('phone') or '')
    lid = re.sub(r'\D', '', info.get('lid') or '')
    push_name = (info.get('push_name') or '').strip()[:120]
    text = (info.get('text') or '').strip()
    instance = info.get('instance') or get_evolution_config()['instance']

    if not phone and not lid:
        log_whatsapp_event('lead_ignored', instance=instance, detail='Mensaje sin telefono ni LID')
        return {'action': 'ignored', 'reason': 'sin_identificador'}

    if lid:
        if phone:
            # Aprendemos el par LID -> telefono para futuros eventos sin remoteJidAlt.
            if WhatsAppContact.get_phone_by_lid(lid) != phone:
                WhatsAppContact.save(lid, phone=phone, push_name=push_name)
        else:
            phone = resolve_lid_to_phone(lid, push_name=push_name) or ''

    if phone:
        celular = format_phone(phone)
    else:
        celular = f'LID:{lid}'

    if phone and is_blocked_phone(phone):
        log_whatsapp_event(
            'lead_ignored', instance=instance, state=None,
            detail=f'Numero bloqueado: +{phone}',
        )
        return {'action': 'ignored', 'reason': 'numero_bloqueado'}

    # Imports lazy: los tests existentes parchean funciones en app.py
    from app import (
        get_all_leads, get_initialized_sheet, get_next_round_robin_agent,
        get_next_row_idx, write_lead_rows,
    )

    sheet = get_initialized_sheet()
    leads = get_all_leads(sheet)

    existing = None
    for lead in leads:
        lead_cel = (lead.get('celular') or '').strip()
        if phone and phones_match(lead_cel, phone):
            existing = lead
            break
        if lid and lead_cel.upper() == f'LID:{lid}':
            existing = lead
            break
        # Algunos registros viejos pueden tener el LID en nota interna
        if lid and not phone and f'LID: {lid}' in (lead.get('nota_interna') or ''):
            existing = lead
            break

    if existing:
        action = 'duplicate'
        updates = {}
        existing_cel = (existing.get('celular') or '').strip()
        if phone and lid and existing_cel.upper() == f'LID:{lid}':
            # El lead habia entrado sin numero; ahora lo resolvimos.
            updates['celular'] = celular
            action = 'updated_phone'
        if push_name and not (existing.get('nombre') or '').strip():
            updates['nombre'] = push_name
            if action == 'duplicate':
                action = 'updated_name'
        if updates:
            try:
                _update_lead_cells(sheet, existing['row_idx'], updates)
                log_whatsapp_event(
                    'lead_updated', instance=instance, state=None,
                    detail=f"Lead {existing_cel} actualizado: {', '.join(updates.keys())}"
                )
            except Exception as e:
                logger.warning('No se pudo actualizar lead existente: %s', e)
        return {
            'action': action,
            'celular': updates.get('celular', existing_cel),
            'lead_row': existing['row_idx'],
        }

    interes = classify_interest(text)
    observaciones = f'Mensaje inicial: {text[:500]}' if text else ''
    nota_interna = f'LID: {lid}' if lid else 'WhatsApp Evolution'
    if not phone:
        nota_interna += ' (numero pendiente de resolver)'

    agente = get_next_round_robin_agent()
    agente_email = agente.email if agente else ''
    fecha_registro = info.get('fecha_registro') or datetime.now().strftime('%d/%m/%Y')

    write_lead_rows(sheet, get_next_row_idx(leads), [[
        _next_numero(leads),
        celular,
        push_name,
        interes,
        'Nuevo',
        observaciones,
        fecha_registro,
        agente_email,
        '',
        nota_interna,
    ]])
    log_whatsapp_event(
        'lead_created', instance=instance, state=None,
        detail=f'{celular} | {interes} | agente={agente_email or "sin asignar"}'
    )
    return {
        'action': 'created',
        'celular': celular,
        'interes': interes,
        'agente': agente_email,
    }


# ---------------------------------------------------------------------------
# Estado de conexion
# ---------------------------------------------------------------------------

def _normalize_state(value):
    raw = str(value or '').strip().lower()
    return {
        'open': 'open',
        'connected': 'open',
        'close': 'close',
        'closed': 'close',
        'disconnected': 'close',
        'connecting': 'connecting',
        'qr': 'connecting',
        'qrcode': 'connecting',
    }.get(raw, raw or 'unknown')


def reason_label(reason):
    if reason is None or reason == '':
        return ''
    try:
        code = int(str(reason).strip())
    except ValueError:
        return str(reason)
    label = STATUS_REASONS.get(code)
    if label:
        return f'{label} (codigo {code})'
    return f'Codigo {code}'


def extract_connection_info(payload):
    data = payload.get('data')
    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict):
        data = {}

    instance = payload.get('instance')
    if instance is None:
        instance = data.get('instance')
    if isinstance(instance, dict):
        instance = instance.get('instanceName') or instance.get('name') or ''
    if not instance:
        nested_instance = data.get('instance')
        if isinstance(nested_instance, dict):
            instance = nested_instance.get('instanceName') or nested_instance.get('name') or ''

    state = (
        data.get('state')
        or data.get('connection')
        or data.get('status')
    )
    if not state and isinstance(data.get('instance'), dict):
        state = (
            data['instance'].get('state')
            or data['instance'].get('connection')
            or data['instance'].get('status')
        )
    if not state:
        state = payload.get('state') or payload.get('connection') or payload.get('status')

    status_reason = data.get('statusReason')
    if status_reason is None:
        status_reason = data.get('reason')
    if status_reason is None and isinstance(data.get('instance'), dict):
        status_reason = data['instance'].get('statusReason')
    if status_reason is None:
        status_reason = payload.get('statusReason')

    profile_name = data.get('profileName') or payload.get('profileName')
    wuid = data.get('wuid') or data.get('ownerJid') or payload.get('wuid')

    return {
        'instance': str(instance) if instance else '',
        'state': _normalize_state(state),
        'status_reason': str(status_reason) if status_reason is not None else None,
        'profile_name': profile_name,
        'wuid': wuid,
    }


def handle_connection_update(payload):
    info = extract_connection_info(payload)
    instance = info['instance'] or get_evolution_config()['instance']
    state = info['state']
    reason = info['status_reason']
    save_whatsapp_status(
        state=state,
        instance=instance,
        status_reason=reason,
        profile_name=info['profile_name'],
        wuid=info['wuid'],
        source='webhook',
        error=None,
    )
    detail = reason_label(reason) if reason else f'Estado: {state}'
    log_whatsapp_event('connection_update', instance=instance, state=state, detail=detail)
    return {
        'action': 'connection_updated',
        'state': state,
        'status_reason': reason,
    }


def handle_qr_update(payload):
    instance = payload.get('instance') or get_evolution_config()['instance']
    save_whatsapp_status(
        state='connecting',
        instance=instance,
        status_reason=None,
        source='webhook',
        error=None,
    )
    log_whatsapp_event('qrcode_updated', instance=instance, state='connecting',
                       detail='QR actualizado; esperando escaneo')
    return {'action': 'qr_updated', 'state': 'connecting'}


def sync_connection_state():
    """Consulta /instance/connectionState y persiste el estado. Usada por polling/UI/CLI."""
    cfg = get_evolution_config()
    if not is_evolution_configured():
        return {'ok': False, 'state': None, 'error': 'not_configured'}

    instance = cfg['instance']
    previous = get_whatsapp_status() or {}
    try:
        resp = _evolution_request(
            'GET', _instance_path('/instance/connectionState', instance), timeout=8
        )
        state_raw = None
        if isinstance(resp, dict):
            if isinstance(resp.get('instance'), dict):
                state_raw = resp['instance'].get('state')
            if not state_raw:
                state_raw = resp.get('state') or resp.get('connection')
        state = _normalize_state(state_raw)
        # El polling no trae statusReason; al seguir en close conservamos el motivo
        # previo (ej. 401 logout) para no perder el detalle en el banner.
        reason_to_save = previous.get('status_reason') if state == 'close' else None
        save_whatsapp_status(
            state=state,
            instance=instance,
            status_reason=reason_to_save,
            source='poll',
            error=None,
        )
        if not previous or previous.get('state') != state or previous.get('error'):
            log_whatsapp_event('connection_check', instance=instance, state=state,
                               detail='Verificacion de estado')
        return {'ok': True, 'state': state, 'error': None}
    except EvolutionApiError as e:
        error = str(e)
        save_whatsapp_status(
            state='unknown',
            instance=instance,
            status_reason=None,
            source='poll',
            error=error,
        )
        log_whatsapp_event('connection_check_error', instance=instance, state='unknown',
                           detail=error[:500])
        return {'ok': False, 'state': 'unknown', 'error': error}


def get_whatsapp_status_for_ui():
    """Vista resumida para banner global y pagina de configuracion."""
    cfg = get_evolution_config()
    configured = is_evolution_configured()
    if not configured:
        return {'configured': False, 'problem': False, 'level': 'ok'}

    row = get_whatsapp_status()
    state = (row or {}).get('state') or 'unknown'
    reason = (row or {}).get('status_reason')
    error = (row or {}).get('error')
    updated_at = (row or {}).get('updated_at')

    stale = False
    if updated_at:
        try:
            dt = datetime.strptime(updated_at, '%Y-%m-%d %H:%M:%S')
            age = (datetime.now() - dt).total_seconds()
            stale = age > max(cfg['poll_seconds'] * 3, 300)
        except ValueError:
            pass

    level = 'ok'
    problem = False
    banner = ''
    if not row:
        level = 'warning'
        problem = True
        banner = (
            'Integracion de WhatsApp configurada, pero todavia no se verifico la conexion '
            'con Evolution API.'
        )
    elif state == 'open' and not stale:
        level = 'ok'
        problem = False
    elif state == 'open' and stale:
        level = 'warning'
        problem = True
        banner = (
            f'La conexion de WhatsApp no se verifica desde {updated_at}. '
            'Revisa que Evolution API siga activa.'
        )
    elif state == 'close':
        level = 'danger'
        problem = True
        reason_text = reason_label(reason)
        banner = (
            'WhatsApp desconectado en Evolution API. Los leads nuevos NO se estan registrando '
            'automaticamente.'
        )
        if reason_text:
            banner += f' Motivo: {reason_text}.'
    elif state == 'connecting':
        level = 'warning'
        problem = True
        banner = (
            'WhatsApp esperando vinculacion (QR). Los leads nuevos no se registran hasta '
            'volver a conectar la instancia.'
        )
    else:
        level = 'danger'
        problem = True
        banner = 'No se pudo verificar la conexion con Evolution API.'
        if error:
            banner += f' Detalle: {error[:180]}'

    return {
        'configured': True,
        'problem': problem,
        'level': level,
        'state': state,
        'reason': reason_label(reason),
        'error': error,
        'updated_at': updated_at,
        'source': (row or {}).get('source'),
        'instance': (row or {}).get('instance') or cfg['instance'],
        'profile_name': (row or {}).get('profile_name'),
        'wuid': (row or {}).get('wuid'),
        'banner': banner,
        'status': row,
    }


# ---------------------------------------------------------------------------
# Gestion de instancia (webhook / QR)
# ---------------------------------------------------------------------------

def build_webhook_url(base_url=None):
    cfg = get_evolution_config()
    root = (base_url or cfg['public_url'] or '').rstrip('/')
    if not root:
        try:
            root = request.host_url.rstrip('/')
        except RuntimeError:
            root = ''
    token = cfg['webhook_token']
    return f'{root}/webhooks/evolution?token={urllib.parse.quote(token)}'


def configure_webhook_in_evolution(webhook_url, events=None):
    instance = get_evolution_config()['instance']
    payload = {
        'webhook': {
            'enabled': True,
            'url': webhook_url,
            'byEvents': False,
            'base64': False,
            'events': events or DEFAULT_EVENTS,
        }
    }
    return _evolution_request(
        'POST', _instance_path('/webhook/set', instance), payload, timeout=15
    )


def request_instance_qr():
    instance = get_evolution_config()['instance']
    return _evolution_request(
        'GET', _instance_path('/instance/connect', instance), timeout=20
    )


def _extract_qr_data(resp):
    if not isinstance(resp, dict):
        return None
    container = resp.get('qrcode') or resp.get('qrCode') or resp
    if not isinstance(container, dict):
        container = {}
    base64_data = container.get('base64') or resp.get('base64')
    pairing_code = container.get('pairingCode') or resp.get('pairingCode')
    code = container.get('code') or resp.get('code')
    state = None
    if isinstance(resp.get('instance'), dict):
        state = resp['instance'].get('state') or resp['instance'].get('status')
    if base64_data and not base64_data.startswith('data:'):
        base64_data = 'data:image/png;base64,' + base64_data
    if not any([base64_data, pairing_code, code, state]):
        return None
    return {
        'base64': base64_data,
        'pairing_code': pairing_code,
        'code': code,
        'state': state,
    }


# ---------------------------------------------------------------------------
# Procesamiento de webhooks
# ---------------------------------------------------------------------------

def process_webhook_payload(payload):
    """Procesa un evento de Evolution y devuelve un dict con el resultado."""
    if not isinstance(payload, dict):
        return {'action': 'ignored', 'reason': 'payload_invalido'}

    event = normalize_event_name(payload.get('event') or payload.get('type') or '')
    instance = payload.get('instance') or ''
    if isinstance(instance, dict):
        instance = instance.get('instanceName') or instance.get('name') or ''

    if event == 'MESSAGES_UPSERT':
        data = payload.get('data')
        items = data if isinstance(data, list) else [data]
        results = []
        for item in items:
            item_payload = dict(payload)
            item_payload['data'] = item
            info = extract_message_info(item_payload)
            if not info:
                results.append({'action': 'ignored', 'reason': 'payload_invalido'})
                continue
            if info['from_me']:
                results.append({'action': 'ignored', 'reason': 'mensaje_propio'})
                continue
            if info['is_group']:
                results.append({'action': 'ignored', 'reason': 'grupo_o_broadcast'})
                continue
            if not info['phone'] and not info['lid']:
                results.append({'action': 'ignored', 'reason': 'sin_identificador'})
                continue

            msg_id = info['message_id']
            if msg_id and not WhatsAppMessage.begin(msg_id, info['instance'] or instance):
                results.append({'action': 'duplicate', 'reason': 'mensaje_ya_procesado'})
                continue
            try:
                result = process_lead_message(info)
                if msg_id:
                    WhatsAppMessage.finish(msg_id, 'processed', result.get('action'))
                results.append(result)
            except Exception as e:
                if msg_id:
                    WhatsAppMessage.finish(msg_id, 'error', f'{type(e).__name__}: {e}')
                log_whatsapp_event(
                    'lead_error', instance=info['instance'] or instance, state=None,
                    detail=f'{type(e).__name__}: {e}'
                )
                raise
        if len(results) == 1:
            return results[0]
        return {'action': 'processed_multiple', 'results': results}

    if event == 'CONNECTION_UPDATE':
        return handle_connection_update(payload)

    if event in ('QRCODE_UPDATED', 'QRCODE_UPDATE'):
        return handle_qr_update(payload)

    return {'action': 'ignored_event', 'event': event}


@evolution_bp.route('/webhooks/evolution', methods=['POST'])
def webhook():
    expected = get_evolution_config()['webhook_token']
    provided = request.args.get('token') or request.headers.get('X-Evolution-Token') or ''
    if not expected or not hmac.compare_digest(str(provided), expected):
        return jsonify({'ok': False, 'error': 'unauthorized'}), 403

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'ok': False, 'error': 'invalid_json'}), 400

    try:
        result = process_webhook_payload(payload)
    except Exception as e:
        logger.exception('Error procesando webhook de Evolution: %s', e)
        return jsonify({'ok': False, 'error': 'processing_error'}), 500
    return jsonify({'ok': True, **result}), 200


# ---------------------------------------------------------------------------
# Pagina de configuracion / estado
# ---------------------------------------------------------------------------

def _render_whatsapp_page(qr_data=None):
    cfg = get_evolution_config()
    configured = is_evolution_configured()
    status_view = get_whatsapp_status_for_ui()
    events = get_whatsapp_events(40)
    webhook_url = ''
    if cfg['webhook_token']:
        webhook_url = build_webhook_url()
    return render_template(
        'config/whatsapp.html',
        configured=configured,
        status=status_view,
        events=events,
        webhook_url=webhook_url,
        webhook_token_configured=bool(cfg['webhook_token']),
        qr=qr_data,
        cfg_instance=cfg['instance'],
        cfg_public_url=cfg['public_url'],
    )


@evolution_bp.route('/config/whatsapp')
@requires_role('marketing', 'admin')
def whatsapp_status():
    return _render_whatsapp_page()


@evolution_bp.route('/config/whatsapp/check', methods=['POST'])
@requires_role('marketing', 'admin')
def check_whatsapp():
    result = sync_connection_state()
    if result.get('ok'):
        state = result.get('state')
        if state == 'open':
            flash('Conexion con WhatsApp verificada: conectado.', 'success')
        elif state == 'close':
            flash('WhatsApp esta desconectado en Evolution API.', 'warning')
        else:
            flash(f'Estado de conexion WhatsApp: {state}.', 'warning')
    else:
        flash(f'No se pudo verificar la conexion: {result.get("error")}', 'error')
    return redirect(url_for('evolution.whatsapp_status'))


@evolution_bp.route('/config/whatsapp/webhook', methods=['POST'])
@requires_role('admin')
def setup_webhook():
    cfg = get_evolution_config()
    if not is_evolution_configured():
        flash('Configura EVOLUTION_API_URL, EVOLUTION_API_KEY y EVOLUTION_INSTANCE en .env.', 'error')
        return redirect(url_for('evolution.whatsapp_status'))
    if not cfg['webhook_token']:
        flash('Configura EVOLUTION_WEBHOOK_TOKEN en .env antes de registrar el webhook.', 'error')
        return redirect(url_for('evolution.whatsapp_status'))
    webhook_url = build_webhook_url()
    try:
        configure_webhook_in_evolution(webhook_url)
    except EvolutionApiError as e:
        flash(f'No se pudo configurar el webhook en Evolution API: {e}', 'error')
    else:
        log_whatsapp_event('webhook_configured', instance=cfg['instance'], state=None,
                           detail='Webhook configurado desde el CRM')
        flash('Webhook configurado en Evolution API correctamente.', 'success')
    return redirect(url_for('evolution.whatsapp_status'))


@evolution_bp.route('/config/whatsapp/connect', methods=['POST'])
@requires_role('admin')
def connect_whatsapp():
    if not is_evolution_configured():
        flash('Configura EVOLUTION_API_URL, EVOLUTION_API_KEY y EVOLUTION_INSTANCE en .env.', 'error')
        return redirect(url_for('evolution.whatsapp_status'))
    try:
        resp = request_instance_qr()
    except EvolutionApiError as e:
        flash(f'No se pudo solicitar el QR a Evolution API: {e}', 'error')
        return redirect(url_for('evolution.whatsapp_status'))
    qr_data = _extract_qr_data(resp)
    if qr_data:
        flash('QR solicitado. Si la instancia ya esta conectada no necesitas escanearlo.', 'warning')
    else:
        flash('Evolution API no devolvio un QR. Revisa el estado de la instancia.', 'warning')
    return _render_whatsapp_page(qr_data=qr_data)
