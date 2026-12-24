"""Tests de importacion de leads desde Excel y panel administrativo."""
import io
import os
os.environ['CRM_DB_PATH'] = os.path.join(os.path.dirname(__file__), 'test_crm.db')
os.environ['CRM_CREDENTIALS_FILE'] = os.path.join(os.path.dirname(__file__), 'test_credentials.json')
os.environ['GOOGLE_SHEET_ID'] = 'test_id'
os.environ['GOOGLE_SHEET_ID_BACKUP'] = 'test_backup_id'
os.environ['CRM_DISABLE_SCHEDULER'] = '1'

from openpyxl import Workbook

from app import app
from werkzeug.security import generate_password_hash
from models import get_db, get_config, phones_match
from lead_import import parse_excel_rows, import_leads
from unittest.mock import patch, MagicMock

pass_count = 0
fail_count = 0


def test(name, fn):
    global pass_count, fail_count
    try:
        fn()
        print(f'  PASS  {name}')
        pass_count += 1
    except AssertionError as e:
        print(f'  FAIL  {name}: {e}')
        fail_count += 1
    except Exception as e:
        print(f'  ERROR {name}: {e}')
        fail_count += 1


HEADER = ['Numero', 'Celular', 'Nombre', 'Interes', 'Estado', 'Observaciones',
          'Fecha Registro', 'Agente', 'Ultimo contacto', 'Nota interna']


def setup():
    conn = get_db()
    for table in ('users', 'config', 'whatsapp_connection', 'whatsapp_events',
                  'whatsapp_contacts', 'whatsapp_messages', 'backups'):
        conn.execute(f'DELETE FROM {table}')
    conn.execute(
        'INSERT INTO users (username, password_hash, nombre, email, rol) VALUES (?, ?, ?, ?, ?)',
        ('admin', generate_password_hash('admin123'), 'Admin', 'admin@local', 'admin')
    )
    conn.execute(
        'INSERT INTO users (username, password_hash, nombre, email, rol) VALUES (?, ?, ?, ?, ?)',
        ('marketing', generate_password_hash('mk123'), 'Marta Marketing', 'marta@local', 'marketing')
    )
    conn.execute(
        'INSERT INTO users (username, password_hash, nombre, email, rol) VALUES (?, ?, ?, ?, ?)',
        ('ana', generate_password_hash('ana123'), 'Ana Diaz', 'ana@gmail.com', 'agente')
    )
    conn.execute(
        'INSERT INTO users (username, password_hash, nombre, email, rol) VALUES (?, ?, ?, ?, ?)',
        ('maria', generate_password_hash('maria123'), 'Maria Lopez', 'maria@gmail.com', 'agente')
    )
    conn.execute(
        'INSERT INTO users (username, password_hash, nombre, email, rol) VALUES (?, ?, ?, ?, ?)',
        ('pedro', generate_password_hash('pedro123'), 'Pedro Garcia', 'pedro@gmail.com', 'agente')
    )
    conn.commit()
    conn.close()
    from models import set_config
    set_config('round_robin_index', 0)


def login(client, username, password):
    client.get('/logout', follow_redirects=True)
    return client.post('/login', data={'username': username, 'password': password},
                       follow_redirects=False)


def make_sheet(existing_rows=None):
    sheet = MagicMock()
    sheet.get_all_values.return_value = [HEADER] + list(existing_rows or [])
    sheet.append_row = MagicMock()
    sheet.append_rows = MagicMock()
    sheet.update = MagicMock()
    return sheet


def make_xlsx(headers, rows):
    wb = Workbook()
    ws = wb.active
    ws.append(headers)
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


print('=' * 60)
print('TEST SUITE: Importacion Excel + Panel administrativo')
print('=' * 60)


def t01():
    buf = make_xlsx(
        ['WhatsApp ID', 'Nombre completo', 'Cédula de identidad', 'Carrera', 'Celular'],
        [
            [59167267197, 'Edward Rudy Santos Ríos', 15047309, 'Ingeniería de Sistemas', 67267197],
            [59163235509, '', None, 'Derecho', 59163235509],
            [59167221869, 'Chris', None, 'Derecho', None],
            [None, None, None, None, None],
        ],
    )
    rows = parse_excel_rows(buf)
    assert len(rows) == 3, rows
    assert rows[0]['whatsapp_id'] == '59167267197'
    assert rows[0]['nombre'] == 'Edward Rudy Santos Ríos'
    assert rows[0]['cedula'] == '15047309'
    assert rows[0]['carrera'] == 'Ingeniería de Sistemas'
    assert rows[0]['celular'] == '67267197'
    assert rows[2]['celular'] == ''
test('parse_excel_rows lee encabezados del formato del agente de Meta', t01)


def t02():
    buf = make_xlsx(
        ['Carrera', 'Celular', 'Nombre', 'Nro'],
        [['Derecho', 67267197, 'Ana Test', 1]],
    )
    rows = parse_excel_rows(buf)
    assert rows[0]['carrera'] == 'Derecho'
    assert rows[0]['celular'] == '67267197'
    assert rows[0]['nombre'] == 'Ana Test'
test('parse_excel_rows tolera orden distinto y columnas extra', t02)


def t03():
    buf = make_xlsx(['Foo', 'Bar'], [['x', 'y']])
    try:
        parse_excel_rows(buf)
        assert False, 'deberia lanzar ValueError'
    except ValueError as e:
        assert 'Celular' in str(e) or 'WhatsApp ID' in str(e)
test('parse_excel_rows rechaza Excel sin columnas reconocibles', t03)


def t04():
    setup()
    sheet = make_sheet()
    rows = [
        {'whatsapp_id': '59167267197', 'nombre': 'Edward Rudy Santos Ríos',
         'cedula': '15047309', 'carrera': 'Ingeniería de Sistemas', 'celular': '67267197'},
        {'whatsapp_id': '59163235509', 'nombre': '',
         'cedula': '', 'carrera': 'Derecho', 'celular': '59163235509'},
        {'whatsapp_id': '59167221869', 'nombre': 'Chris',
         'cedula': '', 'carrera': 'Derecho', 'celular': '59167221869'},
    ]
    with patch('app.get_initialized_sheet', return_value=sheet):
        result = import_leads(rows)
    assert result['total'] == 3
    assert result['imported'] == 3, result
    assert result['skipped_duplicates'] == 0
    assert sheet.update.call_count == 1
    assert sheet.update.call_args.kwargs['range_name'] == 'A2:J4'
    appended = sheet.update.call_args.kwargs['values']
    assert len(appended) == 3
    r1, r2, r3 = appended

    assert r1[0] == '1' and r1[1] == '67267197', r1
    assert r1[2] == 'Edward Rudy Santos Ríos'
    assert r1[3] == 'Ingeniería de Sistemas'
    assert r1[4] == 'Nuevo'
    assert r1[5] == ''  # Observaciones vacio
    assert len(r1[6]) == 10 and r1[6][2] == '/'
    assert r1[7] == 'ana@gmail.com', r1
    assert r1[8] == ''
    assert 'WhatsApp ID: 59167267197' in r1[9] and 'CI: 15047309' in r1[9]

    assert r2[0] == '2' and r2[1] == '59163235509'
    assert r2[3] == 'Derecho' and r2[4] == 'Nuevo'
    assert r2[7] == 'maria@gmail.com', r2

    assert r3[0] == '3' and r3[2] == 'Chris'
    assert r3[3] == 'Derecho' and r3[7] == 'pedro@gmail.com', r3
    assert int(get_config('round_robin_index')) == 3
test('Importa leads con Round Robin, estado Nuevo, observaciones vacias y nota interna', t04)


def t05():
    setup()
    existing = ['10', '67267197', 'Existente', 'Derecho', 'Nuevo', '', '01/01/2026', 'ana@gmail.com', '', '']
    sheet = make_sheet([existing])
    rows = [
        # Duplicado contra sheet (mismo numero local)
        {'whatsapp_id': '59167267197', 'nombre': 'Dup Sheet', 'cedula': '', 'carrera': 'Derecho', 'celular': '67267197'},
        # Valido por WhatsApp ID sin Celular
        {'whatsapp_id': '59163235509', 'nombre': 'Nuevo por WA', 'cedula': '', 'carrera': 'Medicina', 'celular': ''},
        # Duplicado dentro del mismo Excel (internacional vs local)
        {'whatsapp_id': '59163235509', 'nombre': 'Dup mismo Excel', 'cedula': '', 'carrera': 'Medicina', 'celular': '63235509'},
        # Invalido sin telefono
        {'whatsapp_id': '', 'nombre': 'Sin Tel', 'cedula': '', 'carrera': 'Derecho', 'celular': ''},
    ]
    with patch('app.get_initialized_sheet', return_value=sheet):
        result = import_leads(rows)
    assert result['imported'] == 1, result
    assert result['skipped_duplicates'] == 2, result
    assert result['skipped_invalid'] == 1, result
    assert sheet.update.call_args.kwargs['range_name'] == 'A3:J3'
    appended = sheet.update.call_args.kwargs['values']
    assert len(appended) == 1
    assert appended[0][0] == '11'  # max numero existente + 1
    assert appended[0][1] == '59163235509'
    assert appended[0][2] == 'Nuevo por WA'
    assert appended[0][3] == 'Medicina'
    assert appended[0][7] == 'ana@gmail.com'
    estados = [d['estado'] for d in result['details']]
    assert estados == ['duplicado', 'importado', 'duplicado', 'invalido'], estados
test('Deduplica contra sheet y dentro del Excel (local vs internacional) y omite invalidos', t05)


def t06():
    setup()
    sheet = make_sheet()
    xlsx = make_xlsx(
        ['WhatsApp ID', 'Nombre completo', 'Cédula de identidad', 'Carrera', 'Celular'],
        [
            [59167267197, 'Lead Uno', 123456, 'Ingeniería de Sistemas', 67267197],
            [59163235509, 'Lead Dos', '', 'Derecho', 59163235509],
        ],
    )
    with patch('app.get_initialized_sheet', return_value=sheet):
        c = app.test_client()
        login(c, 'admin', 'admin123')
        r = c.post(
            '/import',
            data={'archivo': (xlsx, 'leads.xlsx')},
            content_type='multipart/form-data',
            follow_redirects=True,
        )
        assert r.status_code == 200
        body = r.get_data(as_text=True)
        assert 'Importacion completada: 2 importados' in body, body[:500]
        assert 'Lead Uno' in body
        assert 'Importar leads' in body
        assert sheet.update.called
test('POST /import sube Excel y muestra resumen al admin', t06)


def t07():
    setup()
    with patch('app.get_initialized_sheet', return_value=make_sheet()):
        c = app.test_client()
        login(c, 'marketing', 'mk123')
        r = c.get('/import')
        assert r.status_code == 200
        assert 'Importar leads' in r.get_data(as_text=True)

        c2 = app.test_client()
        login(c2, 'ana', 'ana123')
        r2 = c2.get('/import', follow_redirects=False)
        assert r2.status_code == 302
test('Importacion accesible a marketing y bloqueada a agentes', t07)


def t08():
    setup()
    c = app.test_client()
    login(c, 'admin', 'admin123')
    r = c.get('/admin')
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert 'Panel de administracion' in body
    assert 'Usuarios' in body and 'Importar leads' in body
    assert 'Backups' in body and 'Round Robin' in body
    assert 'WhatsApp / Evolution API' in body
    assert '/import' in body and '/backup' in body and '/config/round-robin' in body

    # En Inicio el navbar ya no muestra los enlaces sueltos de admin
    with patch('app.get_initialized_sheet', return_value=make_sheet()):
        home = c.get('/').get_data(as_text=True)
        assert 'href="/admin"' in home
        assert 'href="/backup"' not in home
        assert 'href="/config/round-robin"' not in home
test('Panel admin centraliza opciones y limpia el navbar (admin)', t08)


def t09():
    setup()
    c = app.test_client()
    login(c, 'marketing', 'mk123')
    r = c.get('/admin')
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert 'Panel de gestion' in body
    assert 'Importar leads' in body
    assert 'Round Robin' in body and 'WhatsApp / Evolution API' in body
    assert 'Usuarios' not in body and 'Backups' not in body

    c2 = app.test_client()
    login(c2, 'ana', 'ana123')
    r2 = c2.get('/admin', follow_redirects=False)
    assert r2.status_code == 302
test('Panel de gestion para marketing sin tarjetas de admin y bloqueado a agentes', t09)


def t10():
    setup()
    with patch('app.get_initialized_sheet', return_value=make_sheet()):
        c = app.test_client()
        login(c, 'admin', 'admin123')
        r = c.post('/import', data={}, content_type='multipart/form-data', follow_redirects=True)
        assert r.status_code == 200
        assert 'Selecciona un archivo Excel' in r.get_data(as_text=True)
test('POST /import sin archivo muestra error claro', t10)


def t11():
    assert phones_match('67267197', '59167267197') is True
    assert phones_match('+591 67267197', '67267197') is True
    assert phones_match('067267197', '59167267197') is True
    assert phones_match('59167267197', '59163235509') is False
    assert phones_match('LID:123456', '123456') is False
    assert phones_match('', '67267197') is False
test('phones_match tolera formato local/internacional y evita LID', t11)


def t12():
    setup()
    from app import get_all_leads, get_initialized_sheet

    # Fila vacia en A:J pero con datos sueltos en K (como el ":" que corrio el append)
    sheet = MagicMock()
    sheet.get_all_values.return_value = [
        ['', 'Celular', 'Nombre', 'Interes', 'Estado', 'Observaciones',
         'Fecha', 'Agente', 'Ultimo contacto', 'Nota interna'],
        ['', '', '', '', '', '', '', '', '', '', ':', ''],
        ['', '', '', '', '', '', '', '', '', ''],
        ['1', '67267197', 'Lead Real', 'Derecho', 'Nuevo', '', '24/12/2026',
         '', '', 'Importado'],
    ]
    leads = get_all_leads(sheet)
    assert len(leads) == 1, leads
    assert leads[0]['row_idx'] == 4
    assert leads[0]['celular'] == '67267197'

    empty_sheet = MagicMock()
    empty_sheet.get_all_values.return_value = []
    with patch('app.get_sheet', return_value=empty_sheet):
        get_initialized_sheet()
    assert empty_sheet.update.call_args.kwargs['range_name'] == 'A1:J1'
    assert empty_sheet.update.call_args.kwargs['values'][0][0] == 'Numero'
test('get_all_leads ignora filas fantasma fuera de A:J y cabecera usa rango explicito', t12)


print()
print(f'Resultados: {pass_count} pasaron, {fail_count} fallaron')
if fail_count > 0:
    import sys
    sys.exit(1)
