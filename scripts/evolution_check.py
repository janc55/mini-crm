"""Diagnostico en vivo de Evolution API para el CRM.

Uso (desde la raiz del proyecto, con el .env configurado):
    python scripts/evolution_check.py status
    python scripts/evolution_check.py probe-lid 123456789012345
    python scripts/evolution_check.py lookup-number 56912345678
    python scripts/evolution_check.py sync
    python scripts/evolution_check.py setup-webhook https://crm.midominio.com
    python scripts/evolution_check.py connect
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault('CRM_DISABLE_SCHEDULER', '1')

from dotenv import load_dotenv  # noqa: E402
load_dotenv(os.path.join(ROOT, '.env'))

import evolution  # noqa: E402
from models import init_db  # noqa: E402

init_db()


def _shorten(obj, max_len=250):
    if isinstance(obj, str):
        if len(obj) > max_len:
            return obj[:max_len] + f'... <{len(obj)} chars>'
        return obj
    if isinstance(obj, list):
        return [_shorten(v, max_len) for v in obj]
    if isinstance(obj, dict):
        return {k: _shorten(v, max_len) for k, v in obj.items()}
    return obj


def _print(title, obj):
    print('=' * 60)
    print(title)
    print('=' * 60)
    print(json.dumps(_shorten(obj), ensure_ascii=False, indent=2, default=str))
    print()


def cmd_status(args):
    cfg = evolution.get_evolution_config()
    summary = {
        'configured': evolution.is_evolution_configured(),
        'url': cfg['url'],
        'instance': cfg['instance'],
        'api_key_set': bool(cfg['api_key']),
        'webhook_token_set': bool(cfg['webhook_token']),
        'public_url': cfg['public_url'],
        'poll_seconds': cfg['poll_seconds'],
    }
    _print('Configuracion', summary)
    if not evolution.is_evolution_configured():
        print('Falta configurar EVOLUTION_API_URL / EVOLUTION_API_KEY / EVOLUTION_INSTANCE en .env')
        return 1
    try:
        raw = evolution._evolution_request(
            'GET', evolution._instance_path('/instance/connectionState')
        )
    except evolution.EvolutionApiError as e:
        print(f'ERROR consultando connectionState: {e}')
        return 1
    _print('connectionState (respuesta cruda)', raw)
    print('Estado normalizado:', evolution._normalize_state(
        (raw.get('instance') or {}).get('state') if isinstance(raw, dict) else None
    ))
    return 0


def cmd_probe_lid(args):
    if not evolution.is_evolution_configured():
        print('Evolution API no configurada en .env')
        return 1
    lid = ''.join(ch for ch in args.lid if ch.isdigit())
    lid_jid = f'{lid}@lid'
    instance = evolution.get_evolution_config()['instance']

    probes = [
        ('POST /chat/fetchProfile', '/chat/fetchProfile', {'number': lid_jid}),
        ('POST /chat/whatsappNumbers', '/chat/whatsappNumbers', {'numbers': [lid_jid]}),
        ('POST /chat/findContacts', '/chat/findContacts', {'where': {'remoteJid': lid_jid}}),
    ]
    for label, path, payload in probes:
        try:
            raw = evolution._evolution_request(
                'POST', evolution._instance_path(path), payload, timeout=15
            )
            _print(label, raw)
        except evolution.EvolutionApiError as e:
            print(f'{label}: ERROR {e}\n')

    resolved = evolution.resolve_lid_to_phone(lid)
    print(f'RESULTADO resolve_lid_to_phone({lid}) -> {resolved or "NO RESUELTO"}')
    return 0 if resolved else 2


def cmd_lookup_number(args):
    if not evolution.is_evolution_configured():
        print('Evolution API no configurada en .env')
        return 1
    number = ''.join(ch for ch in args.number if ch.isdigit() or ch == '+')
    instance = evolution.get_evolution_config()['instance']
    try:
        raw = evolution._evolution_request(
            'POST', evolution._instance_path('/chat/whatsappNumbers', instance),
            {'numbers': [number]}, timeout=15
        )
        _print('whatsappNumbers', raw)
    except evolution.EvolutionApiError as e:
        print(f'whatsappNumbers ERROR: {e}')
    try:
        raw_lid = evolution._evolution_request(
            'POST', evolution._instance_path('/chat/fetchLid', instance),
            {'number': number}, timeout=15
        )
        _print('fetchLid', raw_lid)
    except evolution.EvolutionApiError as e:
        print(f'fetchLid ERROR: {e}')
    return 0


def cmd_sync(args):
    result = evolution.sync_connection_state()
    _print('sync_connection_state', result)
    _print('Estado local', evolution.get_whatsapp_status_for_ui())
    return 0 if result.get('ok') else 1


def cmd_setup_webhook(args):
    if not evolution.is_evolution_configured():
        print('Evolution API no configurada en .env')
        return 1
    if not evolution.get_evolution_config()['webhook_token']:
        print('Falta EVOLUTION_WEBHOOK_TOKEN en .env')
        return 1
    base_url = args.base_url or evolution.get_evolution_config()['public_url']
    if not base_url:
        print('Indica la URL publica del CRM como argumento o configura CRM_PUBLIC_URL en .env')
        return 1
    url = evolution.build_webhook_url(base_url)
    print('Webhook URL:', url)
    try:
        resp = evolution.configure_webhook_in_evolution(url)
    except evolution.EvolutionApiError as e:
        print(f'ERROR configurando webhook: {e}')
        return 1
    _print('Respuesta Evolution', resp)
    return 0


def cmd_connect(args):
    if not evolution.is_evolution_configured():
        print('Evolution API no configurada en .env')
        return 1
    try:
        raw = evolution.request_instance_qr()
    except evolution.EvolutionApiError as e:
        print(f'ERROR solicitando QR: {e}')
        return 1
    qr = evolution._extract_qr_data(raw)
    if qr and qr.get('base64'):
        qr['base64'] = qr['base64'][:80] + '... <base64 omitido>'
    _print('QR / Connect', {'raw': raw, 'qr': qr})
    return 0


def main():
    parser = argparse.ArgumentParser(description='Diagnostico Evolution API - Mini CRM')
    sub = parser.add_subparsers(dest='command', required=True)

    p = sub.add_parser('status', help='Estado de configuracion y conexion')
    p.set_defaults(func=cmd_status)

    p = sub.add_parser('probe-lid', help='Probar resolucion de un LID a telefono')
    p.add_argument('lid', help='Numero del LID (sin @lid)')
    p.set_defaults(func=cmd_probe_lid)

    p = sub.add_parser('lookup-number', help='Consultar un numero y su LID')
    p.add_argument('number', help='Numero con codigo de pais, ej. 56912345678')
    p.set_defaults(func=cmd_lookup_number)

    p = sub.add_parser('sync', help='Sincronizar estado de conexion en la DB local')
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser('setup-webhook', help='Configurar webhook en la instancia')
    p.add_argument('base_url', nargs='?', default=None,
                   help='URL publica del CRM (default: CRM_PUBLIC_URL del .env)')
    p.set_defaults(func=cmd_setup_webhook)

    p = sub.add_parser('connect', help='Solicitar QR de reconexion a Evolution')
    p.set_defaults(func=cmd_connect)

    args = parser.parse_args()
    sys.exit(args.func(args) or 0)


if __name__ == '__main__':
    main()
