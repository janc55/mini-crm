"""Tests de la integracion con Evolution API (leads + estado de conexion)."""
import os
os.environ['CRM_DB_PATH'] = os.path.join(os.path.dirname(__file__), 'test_crm.db')
os.environ['CRM_CREDENTIALS_FILE'] = os.path.join(os.path.dirname(__file__), 'test_credentials.json')
os.environ['GOOGLE_SHEET_ID'] = 'test_id'
os.environ['GOOGLE_SHEET_ID_BACKUP'] = 'test_backup_id'
os.environ['CRM_DISABLE_SCHEDULER'] = '1'

from app import app
from werkzeug.security import generate_password_hash
from models import (
    get_db, get_whatsapp_status, WhatsAppContact, get_whatsapp_events,
)
import evolution
from evolution import EvolutionApiError, classify_interest, build_webhook_url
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
                  'whatsapp_contacts', 'whatsapp_messages'):
        conn.execute(f'DELETE FROM {table}')
    conn.execute(
        'INSERT INTO users (username, password_hash, nombre, email, rol) VALUES (?, ?, ?, ?, ?)',
        ('admin', generate_password_hash('admin123'), 'Admin', 'admin@local', 'admin')
    )
    conn.execute(
        'INSERT INTO users (username, password_hash, nombre, email, rol) VALUES (?, ?, ?, ?, ?)',
        ('maria', generate_password_hash('maria123'), 'Maria Lopez', 'maria@gmail.com', 'agente')
    )
    conn.execute(
        'INSERT INTO users (username, password_hash, nombre, email, rol) VALUES (?, ?, ?, ?, ?)',
        ('ana', generate_password_hash('ana123'), 'Ana Diaz', 'ana@gmail.com', 'agente')
    )
    conn.execute(
        'INSERT INTO users (username, password_hash, nombre, email, rol) VALUES (?, ?, ?, ?, ?)',
        ('pedro', generate_password_hash('pedro123'), 'Pedro Garcia', 'pedro@gmail.com', 'agente')
    )
    conn.commit()
    conn.close()
    os.environ['EVOLUTION_API_URL'] = 'http://evo.test:8080'
    os.environ['EVOLUTION_API_KEY'] = 'test-api-key'
    os.environ['EVOLUTION_INSTANCE'] = 'test-inst'
    os.environ['EVOLUTION_WEBHOOK_TOKEN'] = 'secret-token'
    os.environ['CRM_PUBLIC_URL'] = 'https://crm.test'
    os.environ.pop('EVOLUTION_POLL_SECONDS', None)
    os.environ.pop('EVOLUTION_BLOCKED_NUMBERS', None)


def login(client, username, password):
    client.get('/logout', follow_redirects=True)
    return client.post('/login', data={'username': username, 'password': password},
                       follow_redirects=False)


def make_sheet(extra_rows=None):
    sheet = MagicMock()
    rows = [HEADER] + list(extra_rows or [])
    sheet.get_all_values.return_value = rows
    sheet.append_row = MagicMock()
    sheet.update = MagicMock()
    return sheet


def written_rows(sheet):
    rows = []
    for call in sheet.update.call_args_list:
        rng = call.kwargs.get('range_name', '')
        if not (isinstance(rng, str) and rng.startswith('A') and ':J' in rng):
            continue
        values = call.kwargs.get('values')
        if isinstance(values, list) and values and isinstance(values[0], list):
            rows.extend(values)
    return rows


def last_written_row(sheet):
    return written_rows(sheet)[-1]


def message_payload(key, text='Hola', push_name='Cliente', message_id='MSG-1',
                    event='messages.upsert', instance='test-inst'):
    return {
        'event': event,
        'instance': instance,
        'data': {
            'key': key,
            'pushName': push_name,
            'message': {'conversation': text},
            'messageType': 'conversation',
            'messageTimestamp': 1787070512,
        },
    }


def post_webhook(client, payload, token='secret-token'):
    url = '/webhooks/evolution' + (f'?token={token}' if token is not None else '')
    return client.post(url, json=payload)


print('=' * 60)
print('TEST SUITE: Evolution API (webhook leads + estado conexion)')
print('=' * 60)


def t01():
    setup()
    sheet = make_sheet()
    with patch('app.get_initialized_sheet', return_value=sheet):
        c = app.test_client()
        r = post_webhook(c, {}, token=None)
        assert r.status_code == 403
        r = post_webhook(c, {}, token='incorrecto')
        assert r.status_code == 403
        assert not sheet.update.called
test('Webhook rechaza token faltante o incorrecto', t01)


def t02():
    setup()
    sheet = make_sheet()
    with patch('app.get_initialized_sheet', return_value=sheet):
        c = app.test_client()
        # Mensaje propio (fromMe)
        r = post_webhook(c, message_payload({
            'remoteJid': '56912345678@s.whatsapp.net', 'fromMe': True, 'id': 'M-FROM-ME'
        }))
        assert r.status_code == 200
        assert r.get_json()['action'] == 'ignored'
        # Mensaje de grupo
        r = post_webhook(c, message_payload({
            'remoteJid': '123456789-7654321@g.us', 'fromMe': False, 'id': 'M-GROUP',
            'participant': '56912345678@s.whatsapp.net',
        }))
        assert r.status_code == 200
        assert r.get_json()['action'] == 'ignored'
        # Evento no manejado
        r = post_webhook(c, {'event': 'presence.update', 'instance': 'test-inst', 'data': {}})
        assert r.status_code == 200
        assert r.get_json()['action'] == 'ignored_event'
        assert not sheet.update.called
test('Ignora mensajes propios, de grupo y eventos no soportados', t02)


def t03():
    setup()
    sheet = make_sheet()
    payload = message_payload(
        {'remoteJid': '56912345678@s.whatsapp.net', 'fromMe': False, 'id': 'MSG-CREATE-1'},
        text='Hola, quiero informacion de Ingenieria de Sistemas',
        push_name='Juan Perez',
    )
    with patch('app.get_initialized_sheet', return_value=sheet):
        c = app.test_client()
        r = post_webhook(c, payload)
        assert r.status_code == 200
        body = r.get_json()
        assert body['action'] == 'created', body
        assert len(written_rows(sheet)) == 1
        row = last_written_row(sheet)
        assert row[0] == '1'
        assert row[1] == '+56912345678', row
        assert row[2] == 'Juan Perez'
        assert row[3] == 'Ingeniería de Sistemas', row[3]
        assert row[4] == 'Nuevo'
        assert 'Mensaje inicial' in row[5] and 'Ingenieria de Sistemas' in row[5]
        assert row[6] == '20/08/2026' or len(row[6]) == 10
        assert row[7] == 'ana@gmail.com', row[7]  # round robin primer agente activo
        assert row[9].startswith('WhatsApp Evolution')
test('Registra lead nuevo desde mensaje directo y clasifica interes', t03)


def t04():
    setup()
    sheet = make_sheet()
    payload = message_payload(
        {'remoteJid': '56912345678@s.whatsapp.net', 'fromMe': False, 'id': 'MSG-DUP-1'},
        text='Quiero estudiar Derecho',
    )
    with patch('app.get_initialized_sheet', return_value=sheet):
        c = app.test_client()
        r1 = post_webhook(c, payload)
        r2 = post_webhook(c, payload)
        assert r1.get_json()['action'] == 'created'
        assert r2.get_json()['action'] == 'duplicate'
        assert len(written_rows(sheet)) == 1
test('Idempotencia: webhook repetido con mismo message id no duplica', t04)


def t05():
    setup()
    existing = ['1', '+56 9 1234 5678', '', 'Derecho', 'Nuevo', '', '01/01/2026', '', '', '']
    sheet = make_sheet([existing])
    payload = message_payload(
        {'remoteJid': '56912345678@s.whatsapp.net', 'fromMe': False, 'id': 'MSG-DUP-PHONE'},
        text='Hola', push_name='Juan Actualizado',
    )
    with patch('app.get_initialized_sheet', return_value=sheet):
        c = app.test_client()
        r = post_webhook(c, payload)
        assert r.status_code == 200
        body = r.get_json()
        assert body['action'] == 'updated_name', body
        assert not written_rows(sheet)
        assert sheet.update.called
        args = sheet.update.call_args.kwargs
        assert args['range_name'] == 'C2' and args['values'] == [['Juan Actualizado']]
test('Deduplica telefono con distinto formato y completa nombre vacio', t05)


def t06():
    setup()
    sheet = make_sheet()
    payload = message_payload(
        {
            'remoteJid': '123456789012345@lid',
            'remoteJidAlt': '56988887777@s.whatsapp.net',
            'fromMe': False,
            'id': 'MSG-LID-ALT',
        },
        text='Busco Odontologia',
    )
    with patch('app.get_initialized_sheet', return_value=sheet):
        c = app.test_client()
        r = post_webhook(c, payload)
        assert r.status_code == 200
        assert r.get_json()['action'] == 'created'
        row = last_written_row(sheet)
        assert row[1] == '+56988887777', row
        assert row[3] == 'Odontología', row[3]
        assert 'LID: 123456789012345' in row[9]
        assert WhatsAppContact.get_phone_by_lid('123456789012345') == '56988887777'
test('Resuelve telefono usando remoteJidAlt cuando llega @lid', t06)


def t07():
    setup()
    sheet = make_sheet()
    payload = message_payload(
        {
            'remoteJid': '178889733210177@lid',
            'senderPn': '56977776666@s.whatsapp.net',
            'fromMe': False,
            'id': 'MSG-LID-SENDERPN',
        },
        text='Medicina por favor',
    )
    with patch('app.get_initialized_sheet', return_value=sheet):
        c = app.test_client()
        r = post_webhook(c, payload)
        assert r.status_code == 200
        row = last_written_row(sheet)
        assert row[1] == '+56977776666', row
        assert row[3] == 'Medicina'
test('Resuelve telefono usando senderPn cuando no hay remoteJidAlt', t07)


def t08():
    setup()
    sheet = make_sheet()
    calls = []

    def fake_request(method, path, payload=None, timeout=10):
        calls.append((method, path, payload))
        if '/chat/fetchProfile/' in path:
            return {'wuid': '56966665555@s.whatsapp.net', 'name': 'Cliente LID'}
        raise EvolutionApiError('no deberia llamarse otra estrategia')

    payload = message_payload(
        {
            'remoteJid': '999111222333444@lid',
            'fromMe': False,
            'id': 'MSG-LID-API',
        },
        text='Quiero Administracion de Empresas',
    )
    with patch('app.get_initialized_sheet', return_value=sheet), \
         patch('evolution._evolution_request', side_effect=fake_request):
        c = app.test_client()
        r = post_webhook(c, payload)
        assert r.status_code == 200
        row = last_written_row(sheet)
        assert row[1] == '+56966665555', row
        assert row[3] == 'Administración de Empresas', row[3]
        assert any('/chat/fetchProfile/' in call[1] for call in calls)
        assert WhatsAppContact.get_phone_by_lid('999111222333444') == '56966665555'
test('Resuelve LID via Evolution API (fetchProfile) y guarda cache', t08)


def t09():
    setup()
    sheet = make_sheet()

    def failing_request(method, path, payload=None, timeout=10):
        raise EvolutionApiError('HTTP 500: boom', status=500)

    payload = message_payload(
        {'remoteJid': '777000111222333@lid', 'fromMe': False, 'id': 'MSG-LID-UNRESOLVED'},
        text='Hola',
    )
    with patch('app.get_initialized_sheet', return_value=sheet), \
         patch('evolution._evolution_request', side_effect=failing_request):
        c = app.test_client()
        r = post_webhook(c, payload)
        assert r.status_code == 200
        row = last_written_row(sheet)
        assert row[1] == 'LID:777000111222333', row
        assert 'numero pendiente' in row[9]
test('Si no se puede resolver el LID registra placeholder LID:<codigo>', t09)


def t10():
    setup()
    existing = ['5', 'LID:555444333222111', 'Cliente', 'Derecho', 'Nuevo', '', '01/01/2026', '', '', 'LID: 555444333222111 (numero pendiente de resolver)']
    sheet = make_sheet([existing])
    payload = message_payload(
        {
            'remoteJid': '555444333222111@lid',
            'remoteJidAlt': '56955554444@s.whatsapp.net',
            'fromMe': False,
            'id': 'MSG-LID-UPDATE',
        },
        text='Hola de nuevo',
    )
    with patch('app.get_initialized_sheet', return_value=sheet):
        c = app.test_client()
        r = post_webhook(c, payload)
        assert r.status_code == 200
        body = r.get_json()
        assert body['action'] == 'updated_phone', body
        assert not written_rows(sheet)
        assert sheet.update.called
        update_args = sheet.update.call_args.kwargs
        assert update_args['range_name'] == 'B2'
        assert update_args['values'] == [['+56955554444']]
test('Actualiza telefono de un lead que habia quedado con placeholder LID', t10)


def t11():
    setup()
    sheet = make_sheet()
    with patch('app.get_initialized_sheet', return_value=sheet):
        c = app.test_client()
        login(c, 'maria', 'maria123')
        r = post_webhook(c, {
            'event': 'connection.update',
            'instance': 'test-inst',
            'data': {'instance': 'test-inst', 'state': 'close', 'statusReason': 401},
        })
        assert r.status_code == 200
        st = get_whatsapp_status()
        assert st['state'] == 'close' and st['status_reason'] == '401', st
        body = c.get('/').get_data(as_text=True)
        assert 'WhatsApp desconectado' in body
        assert 'Sesion cerrada / logout' in body

        r = post_webhook(c, {
            'event': 'connection.update',
            'instance': 'test-inst',
            'data': {'instance': 'test-inst', 'state': 'open', 'statusReason': 200},
        })
        assert r.status_code == 200
        assert get_whatsapp_status()['state'] == 'open'
        body = c.get('/').get_data(as_text=True)
        assert 'WhatsApp desconectado' not in body
test('connection.update actualiza estado y muestra/oculta banner global', t11)


def t12():
    setup()
    with patch('app.get_initialized_sheet', return_value=make_sheet()):
        c = app.test_client()
        login(c, 'admin', 'admin123')
        post_webhook(c, {
            'event': 'connection.update', 'instance': 'test-inst',
            'data': {'instance': 'test-inst', 'state': 'close', 'statusReason': 440},
        })
        r = c.get('/config/whatsapp')
        assert r.status_code == 200
        body = r.get_data(as_text=True)
        assert 'Desconectado' in body
        assert 'Sesion reemplazada por otro dispositivo' in body
        assert 'Configurar webhook en Evolution' in body

        c2 = app.test_client()
        login(c2, 'maria', 'maria123')
        r2 = c2.get('/config/whatsapp', follow_redirects=False)
        assert r2.status_code == 302
test('Pagina /config/whatsapp muestra estado y restringe acceso a agentes', t12)


def t13():
    setup()
    with patch('app.get_initialized_sheet', return_value=make_sheet()):
        c = app.test_client()
        login(c, 'admin', 'admin123')
        with patch('evolution._evolution_request', return_value={'instance': {'state': 'open'}}) as m:
            r = c.post('/config/whatsapp/check', follow_redirects=True)
            assert r.status_code == 200
            assert 'Conectado' in r.get_data(as_text=True)
            assert get_whatsapp_status()['state'] == 'open'
            assert m.called
            method, path = m.call_args[0][0], m.call_args[0][1]
            assert method == 'GET' and '/instance/connectionState/test-inst' in path
test('POST /config/whatsapp/check consulta Evolution y actualiza estado', t13)


def t14():
    setup()
    with patch('app.get_initialized_sheet', return_value=make_sheet()):
        c = app.test_client()
        login(c, 'admin', 'admin123')
    with patch('evolution._evolution_request', return_value={'status': 'success'}) as m:
        r = c.post('/config/whatsapp/webhook', follow_redirects=False)
        assert r.status_code == 302
        assert m.called
        method, path, payload = m.call_args[0][0], m.call_args[0][1], m.call_args[0][2]
        assert method == 'POST'
        assert path == '/webhook/set/test-inst'
        wh = payload['webhook']
        assert wh['enabled'] is True
        assert wh['url'] == 'https://crm.test/webhooks/evolution?token=secret-token'
        assert 'MESSAGES_UPSERT' in wh['events']
        assert 'CONNECTION_UPDATE' in wh['events']
test('POST /config/whatsapp/webhook configura webhook en Evolution', t14)


def t15():
    setup()
    with patch('evolution._evolution_request', side_effect=EvolutionApiError('connection refused')):
        result = evolution.sync_connection_state()
    assert result['ok'] is False
    st = get_whatsapp_status()
    assert st['state'] == 'unknown'
    assert 'connection refused' in st['error']
    events = get_whatsapp_events(10)
    assert any(e['event'] == 'connection_check_error' for e in events)
test('sync_connection_state registra error si Evolution no responde', t15)


def t16():
    setup()
    assert classify_interest('Hola, quiero informacion sobre ADM') == 'Administración de Empresas'
    assert classify_interest('Me interesa el curso de guias de turismo') == 'Curso Guías de Turismo'
    assert classify_interest('Hola, quiero informacion') == 'Sin especificar'
    assert classify_interest('') == 'Sin especificar'
test('classify_interest detecta carreras/cursos y usa fallback', t16)


def t17():
    setup()
    assert build_webhook_url() == 'https://crm.test/webhooks/evolution?token=secret-token'
    assert build_webhook_url('https://otro.test').startswith('https://otro.test/webhooks/evolution?token=')
    assert evolution._normalize_state('CONNECTED') == 'open'
    assert evolution._normalize_state('disconnected') == 'close'
    assert evolution.reason_label(401) == 'Sesion cerrada / logout (codigo 401)'
test('Helpers de URL, estados y motivos de desconexion', t17)


def t18():
    setup()
    c = app.test_client()
    post_webhook(c, {
        'event': 'connection.update', 'instance': 'test-inst',
        'data': {'instance': 'test-inst', 'state': 'close', 'statusReason': 401},
    })
    with patch('evolution._evolution_request', return_value={'instance': {'state': 'close'}}):
        result = evolution.sync_connection_state()
    assert result['ok'] is True
    st = get_whatsapp_status()
    assert st['state'] == 'close' and st['status_reason'] == '401', st
    with patch('evolution._evolution_request', return_value={'instance': {'state': 'open'}}):
        evolution.sync_connection_state()
    st = get_whatsapp_status()
    assert st['state'] == 'open' and not st['status_reason'], st
test('Polling conserva motivo de cierre y lo limpia al reconectar', t18)


def t19():
    setup()
    os.environ['EVOLUTION_BLOCKED_NUMBERS'] = '+1 701-555-7208, 59170000000'
    sheet = make_sheet()
    payload = message_payload(
        {'remoteJid': '17015557208@s.whatsapp.net', 'fromMe': False, 'id': 'MSG-BLOCKED'},
        text='Conversacion con el agente de Meta', push_name='Meta Business Agent',
    )
    with patch('app.get_initialized_sheet', return_value=sheet):
        c = app.test_client()
        r = post_webhook(c, payload)
        assert r.status_code == 200
        body = r.get_json()
        assert body['action'] == 'ignored' and body['reason'] == 'numero_bloqueado', body
        # Reintento del mismo mensaje no vuelve a procesar/loguear
        r2 = post_webhook(c, payload)
        assert r2.get_json()['action'] == 'duplicate'
        assert not sheet.update.called
        events = get_whatsapp_events(10)
        ignored = [e for e in events if e['event'] == 'lead_ignored']
        assert len(ignored) == 1 and '17015557208' in ignored[0]['detail'], events
test('Bloquea numeros configurados y no crea lead', t19)


def t20():
    setup()
    os.environ['EVOLUTION_BLOCKED_NUMBERS'] = '17015557208'
    sheet = make_sheet()
    # LID que resuelve por remoteJidAlt al numero bloqueado
    payload = message_payload(
        {
            'remoteJid': '123123123123123@lid',
            'remoteJidAlt': '17015557208@s.whatsapp.net',
            'fromMe': False,
            'id': 'MSG-BLOCKED-LID',
        },
        text='Hola',
    )
    assert evolution.is_blocked_phone('+17015557208') is True
    assert evolution.is_blocked_phone('17015557208@s.whatsapp.net') is True
    assert evolution.is_blocked_phone('17015557209') is False
    with patch('app.get_initialized_sheet', return_value=sheet):
        c = app.test_client()
        r = post_webhook(c, payload)
        assert r.status_code == 200
        assert r.get_json()['action'] == 'ignored' and r.get_json()['reason'] == 'numero_bloqueado'
        assert not sheet.update.called
test('Bloqueo por numero aplica tambien cuando llega como @lid con remoteJidAlt', t20)


print()
print(f'Resultados: {pass_count} pasaron, {fail_count} fallaron')
if fail_count > 0:
    import sys
    sys.exit(1)
