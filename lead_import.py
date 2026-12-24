"""Importacion de leads desde un Excel exportado por el agente de Meta.

Columnas esperadas (se toleran acentos, mayusculas y orden distinto):
    WhatsApp ID | Nombre completo | Cedula de identidad | Carrera | Celular

Mapeo al Google Sheet:
    Celular -> Celular (o WhatsApp ID si Celular esta vacio)
    Nombre completo -> Nombre
    Carrera -> Interes (se normaliza a la lista conocida si coincide)
    Estado -> Nuevo
    Observaciones -> vacio (lo completa el asesor)
    Fecha -> fecha actual
    Agente -> Round Robin
    Nota interna -> Importado desde Excel | WhatsApp ID | CI
"""
import re
from datetime import datetime

from models import normalize_name, normalize_phone, phones_match

MAX_ROWS = 5000
APPEND_CHUNK_SIZE = 200

HEADER_ALIASES = {
    'whatsapp_id': {
        'whatsapp id', 'whatsapp_id', 'whatsappid', 'wa id', 'id whatsapp',
        'id de whatsapp', 'whatsapp', 'telefono whatsapp', 'numero whatsapp',
    },
    'nombre': {
        'nombre completo', 'nombre', 'nombres', 'nombre y apellido',
        'nombre y apellidos', 'cliente',
    },
    'cedula': {
        'cedula de identidad', 'cedula', 'ci', 'c i', 'documento',
        'documento de identidad',
    },
    'carrera': {
        'carrera', 'interes', 'carrera interes', 'programa', 'curso',
    },
    'celular': {
        'celular', 'telefono', 'telefono celular', 'numero',
        'numero de celular', 'movil',
    },
}


def _norm_header(value):
    text = normalize_name(value if value is not None else '')
    return re.sub(r'[^a-z0-9]+', ' ', text).strip()


def _cell_str(value):
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _detect_headers(row):
    mapping = {}
    for idx, raw in enumerate(row or ()):
        header = _norm_header(raw)
        if not header:
            continue
        for field, aliases in HEADER_ALIASES.items():
            if header in aliases and field not in mapping:
                mapping[field] = idx
                break
    return mapping


def parse_excel_rows(file_stream):
    """Lee un .xlsx/.xlsm y devuelve una lista de dicts con los campos del lead.

    Lanza ValueError con un mensaje legible si el archivo/encabezados no sirven.
    """
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise ValueError('Falta instalar openpyxl en el servidor (pip install openpyxl).')

    try:
        wb = load_workbook(file_stream, read_only=True, data_only=True)
    except Exception as e:
        raise ValueError(
            f'No se pudo leer el Excel. Verifica que sea .xlsx/.xlsm valido ({e}).'
        )

    try:
        ws = wb.active
        row_iter = ws.iter_rows(values_only=True)

        header_map = None
        found_headers = []
        for row in row_iter:
            mapping = _detect_headers(row)
            if mapping:
                found_headers = [_cell_str(c) for c in row if _cell_str(c)]
            if mapping and ('celular' in mapping or 'whatsapp_id' in mapping):
                header_map = mapping
                break

        if not header_map:
            detail = ', '.join(found_headers) if found_headers else 'sin encabezados'
            raise ValueError(
                'No se encontro la fila de encabezados. Se requiere al menos la columna '
                f'"Celular" o "WhatsApp ID". Columnas detectadas: {detail}.'
            )

        parsed = []
        for row in row_iter:
            if not row or not any(_cell_str(c) for c in row):
                continue
            if len(parsed) >= MAX_ROWS:
                raise ValueError(
                    f'El archivo supera el maximo de {MAX_ROWS} filas por importacion.'
                )

            def cell(field):
                idx = header_map.get(field)
                if idx is None or idx >= len(row):
                    return ''
                return _cell_str(row[idx])

            parsed.append({
                'whatsapp_id': cell('whatsapp_id'),
                'nombre': cell('nombre')[:160],
                'cedula': cell('cedula')[:60],
                'carrera': cell('carrera')[:160],
                'celular': cell('celular')[:60],
            })
        return parsed
    finally:
        wb.close()


def _interest_from_carrera(carrera):
    from evolution import DEFAULT_INTEREST, classify_interest

    raw = (carrera or '').strip()
    if not raw:
        return DEFAULT_INTEREST
    matched = classify_interest(raw)
    if matched != DEFAULT_INTEREST:
        return matched
    return raw


def import_leads(rows):
    """Inserta los leads en Google Sheets. Devuelve un resumen con detalles."""
    # Imports lazy para que los tests puedan parchear funciones en app.py
    from app import get_all_leads, get_initialized_sheet, get_next_round_robin_agent

    sheet = get_initialized_sheet()
    leads = get_all_leads(sheet)

    existing_phones = [(l.get('celular') or '').strip() for l in leads]
    max_numero = 0
    for lead in leads:
        try:
            n = int(lead.get('numero') or 0)
            if n > max_numero:
                max_numero = n
        except (TypeError, ValueError):
            continue

    next_numero = max_numero + 1
    fecha = datetime.now().strftime('%d/%m/%Y')
    new_rows = []
    details = []
    imported = 0
    skipped_duplicates = 0
    skipped_invalid = 0

    for row in rows:
        nombre = (row.get('nombre') or '').strip()
        cedula = (row.get('cedula') or '').strip()
        carrera = (row.get('carrera') or '').strip()
        wa_raw = (row.get('whatsapp_id') or '').strip()
        cel_raw = (row.get('celular') or '').strip()
        wa_digits = normalize_phone(wa_raw)
        cel_digits = normalize_phone(cel_raw)
        phone_value = cel_digits or wa_digits

        if not phone_value:
            skipped_invalid += 1
            details.append({
                'nombre': nombre or '(sin nombre)',
                'celular': cel_raw or wa_raw or '-',
                'interes': carrera or '-',
                'agente': '-',
                'estado': 'invalido',
                'motivo': 'Sin celular ni WhatsApp ID valido',
            })
            continue

        # Duplicado contra el sheet o contra una fila anterior del mismo Excel
        candidates = [p for p in (cel_digits, wa_digits) if p]
        is_duplicate = any(
            phones_match(existing, candidate)
            for existing in existing_phones
            for candidate in candidates
        )
        if is_duplicate:
            skipped_duplicates += 1
            details.append({
                'nombre': nombre or '(sin nombre)',
                'celular': phone_value,
                'interes': _interest_from_carrera(carrera),
                'agente': '-',
                'estado': 'duplicado',
                'motivo': 'El celular ya existe en el sheet o en el archivo',
            })
            continue

        interes = _interest_from_carrera(carrera)
        agente = get_next_round_robin_agent()
        agente_email = agente.email if agente else ''
        nota_parts = ['Importado desde Excel']
        if wa_raw:
            nota_parts.append(f'WhatsApp ID: {wa_digits or wa_raw}')
        if cedula:
            nota_parts.append(f'CI: {cedula}')
        nota_interna = ' | '.join(nota_parts)

        numero = next_numero
        next_numero += 1
        new_rows.append([
            str(numero),
            phone_value,
            nombre,
            interes,
            'Nuevo',
            '',
            fecha,
            agente_email,
            '',
            nota_interna,
        ])
        existing_phones.extend(candidates)
        imported += 1
        details.append({
            'nombre': nombre or '(sin nombre)',
            'celular': phone_value,
            'interes': interes,
            'agente': agente_email,
            'estado': 'importado',
            'motivo': f'#{numero}',
        })

    if new_rows:
        if hasattr(sheet, 'append_rows'):
            for start in range(0, len(new_rows), APPEND_CHUNK_SIZE):
                sheet.append_rows(new_rows[start:start + APPEND_CHUNK_SIZE])
        else:
            for r in new_rows:
                sheet.append_row(r)

    return {
        'total': len(rows),
        'imported': imported,
        'skipped_duplicates': skipped_duplicates,
        'skipped_invalid': skipped_invalid,
        'details': details,
    }
