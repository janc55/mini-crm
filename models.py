import sqlite3
import os
import re
import unicodedata
from datetime import datetime
from werkzeug.security import generate_password_hash, check_password_hash
from flask_login import UserMixin

# Path de la DB: configurable via variable de entorno (util para tests).
# En produccion queda como 'crm.db' en la raiz del proyecto.
DB_PATH = os.environ.get('CRM_DB_PATH', 'crm.db')


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def normalize_name(value):
    """Normaliza un string para comparacion: minusculas, sin acentos, sin espacios extremos."""
    if not value:
        return ''
    nfkd = unicodedata.normalize('NFKD', value)
    return ''.join(c for c in nfkd if not unicodedata.combining(c)).lower().strip()


def now_str():
    """Timestamp local legible para tablas propias de WhatsApp/Evolution."""
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def normalize_phone(value):
    """Devuelve solo digitos del celular. Ignora identificadores LID placeholder."""
    if not value:
        return ''
    s = str(value).strip()
    if s.upper().startswith('LID:'):
        return ''
    return re.sub(r'\D', '', s)


def format_phone(digits):
    """Formato canonico para celulares resueltos desde WhatsApp."""
    digits = re.sub(r'\D', '', str(digits or ''))
    return f'+{digits}' if digits else ''


def phones_match(a, b):
    """Compara telefonos tolerando formato internacional vs local (ej. 591 + 8 digitos)."""
    da = normalize_phone(a).lstrip('0')
    db = normalize_phone(b).lstrip('0')
    if not da or not db:
        return False
    if da == db:
        return True
    short, long_ = sorted((da, db), key=len)
    # Numero local de al menos 8 digitos contenido al final del internacional
    # con codigo de pais de 1 a 3 digitos.
    return len(short) >= 8 and 0 < len(long_) - len(short) <= 3 and long_.endswith(short)


def get_config(key, default=None):
    conn = get_db()
    row = conn.execute('SELECT value FROM config WHERE key = ?', (key,)).fetchone()
    conn.close()
    return row['value'] if row else default


def set_config(key, value):
    conn = get_db()
    conn.execute('INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)', (key, str(value)))
    conn.commit()
    conn.close()


def init_db():
    conn = get_db()
    conn.execute('''
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            nombre TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            rol TEXT NOT NULL CHECK(rol IN ('agente', 'marketing', 'admin')),
            activo INTEGER DEFAULT 1,
            fecha_creacion TEXT DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS config (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS backups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            row_count INTEGER,
            status TEXT NOT NULL,
            error_message TEXT
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS whatsapp_connection (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            instance TEXT,
            state TEXT,
            status_reason TEXT,
            profile_name TEXT,
            wuid TEXT,
            source TEXT,
            error TEXT,
            updated_at TEXT
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS whatsapp_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT,
            event TEXT NOT NULL,
            instance TEXT,
            state TEXT,
            detail TEXT
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS whatsapp_contacts (
            lid TEXT PRIMARY KEY,
            phone TEXT,
            push_name TEXT,
            updated_at TEXT
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS whatsapp_messages (
            message_id TEXT PRIMARY KEY,
            instance TEXT,
            status TEXT,
            detail TEXT,
            created_at TEXT,
            updated_at TEXT
        )
    ''')
    conn.commit()

    # Migracion: si el admin por defecto existe con email NULL, asignarle uno
    cur = conn.execute('SELECT id, email FROM users WHERE username = ?', ('admin',))
    row = cur.fetchone()
    if row and not row['email']:
        conn.execute('UPDATE users SET email = ? WHERE id = ?', ('admin@local', row['id']))
        conn.commit()

    cur = conn.execute('SELECT COUNT(*) FROM users')
    if cur.fetchone()[0] == 0:
        default_password_hash = generate_password_hash('admin123')
        conn.execute(
            'INSERT INTO users (username, password_hash, nombre, email, rol) VALUES (?, ?, ?, ?, ?)',
            ('admin', default_password_hash, 'Administrador', 'admin@local', 'admin')
        )
        conn.commit()
        print('=' * 60)
        print('  USUARIO POR DEFECTO CREADO')
        print('  Usuario: admin')
        print('  Contrasena: admin123')
        print('  Email: admin@local')
        print('  IMPORTANTE: Cambia esta contrasena y configura un email real')
        print('=' * 60)

    conn.close()


# Estados posibles y mapeo a clase CSS del badge.
# Fuente unica de verdad: si agregas un estado, modifica ESTADOS y ESTADO_BADGE_CLASS.
ESTADOS = [
    'Nuevo',
    'Información enviada',
    'Interesado',
    'Visitará',
    'Inscrito',
    'No interesado',
    'No responde',
    'Número incorrecto',
]

ESTADO_BADGE_CLASS = {
    'Nuevo': 'estado-nuevo',
    'Información enviada': 'estado-info-enviada',
    'Interesado': 'estado-interesado',
    'Visitará': 'estado-visitara',
    'Inscrito': 'estado-inscrito',
    'No interesado': 'estado-no-interesado',
    'No responde': 'estado-no-responde',
    'Número incorrecto': 'estado-incorrecto',
}

ESTADO_BADGE_CLASS_NORM = {
    normalize_name(k): v for k, v in ESTADO_BADGE_CLASS.items()
}

# Colores hex para usar en graficos (Chart.js) - sincronizados con style.css
ESTADO_COLORS = {
    'estado-nuevo': '#818cf8',
    'estado-info-enviada': '#38bdf8',
    'estado-interesado': '#34d399',
    'estado-visitara': '#fbbf24',
    'estado-inscrito': '#10b981',
    'estado-no-interesado': '#f87171',
    'estado-no-responde': '#cbd5e1',
    'estado-incorrecto': '#f43f5e',
}


class User(UserMixin):
    def __init__(self, id, username, password_hash, nombre, email, rol, activo, fecha_creacion=None):
        self.id = id
        self.username = username
        self.password_hash = password_hash
        self.nombre = nombre
        self.email = email
        self.rol = rol
        self.activo = bool(activo)
        self.fecha_creacion = fecha_creacion

    @staticmethod
    def get(user_id):
        conn = get_db()
        row = conn.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()
        conn.close()
        if row:
            return User(**dict(row))
        return None

    @staticmethod
    def get_by_username(username):
        conn = get_db()
        row = conn.execute('SELECT * FROM users WHERE username = ?', (username,)).fetchone()
        conn.close()
        if row:
            return User(**dict(row))
        return None

    @staticmethod
    def get_by_email(email):
        conn = get_db()
        row = conn.execute('SELECT * FROM users WHERE email = ?', (email,)).fetchone()
        conn.close()
        if row:
            return User(**dict(row))
        return None

    @staticmethod
    def all():
        conn = get_db()
        rows = conn.execute('SELECT * FROM users ORDER BY nombre').fetchall()
        conn.close()
        return [User(**dict(r)) for r in rows]

    @staticmethod
    def all_agents():
        """Retorna todos los usuarios con rol 'agente' activos, ordenados por nombre."""
        conn = get_db()
        rows = conn.execute(
            "SELECT * FROM users WHERE rol = 'agente' AND activo = 1 ORDER BY nombre"
        ).fetchall()
        conn.close()
        return [User(**dict(r)) for r in rows]

    @staticmethod
    def username_exists(username, exclude_id=None):
        conn = get_db()
        if exclude_id is None:
            row = conn.execute('SELECT 1 FROM users WHERE username = ?', (username,)).fetchone()
        else:
            row = conn.execute('SELECT 1 FROM users WHERE username = ? AND id != ?', (username, exclude_id)).fetchone()
        conn.close()
        return row is not None

    @staticmethod
    def email_exists(email, exclude_id=None):
        conn = get_db()
        if exclude_id is None:
            row = conn.execute('SELECT 1 FROM users WHERE email = ?', (email,)).fetchone()
        else:
            row = conn.execute('SELECT 1 FROM users WHERE email = ? AND id != ?', (email, exclude_id)).fetchone()
        conn.close()
        return row is not None

    @staticmethod
    def create_user(username, password, nombre, email, rol):
        if User.username_exists(username):
            raise ValueError(f"El usuario '{username}' ya existe.")
        if User.email_exists(email):
            raise ValueError(f"El email '{email}' ya esta registrado.")
        if rol not in ('agente', 'marketing', 'admin'):
            raise ValueError(f"Rol invalido: {rol}")
        password_hash = generate_password_hash(password)
        conn = get_db()
        cur = conn.execute(
            'INSERT INTO users (username, password_hash, nombre, email, rol) VALUES (?, ?, ?, ?, ?)',
            (username, password_hash, nombre, email, rol)
        )
        conn.commit()
        user_id = cur.lastrowid
        conn.close()
        return User.get(user_id)

    @staticmethod
    def update_user(user_id, nombre=None, email=None, rol=None, activo=None):
        user = User.get(user_id)
        if not user:
            raise ValueError(f"Usuario con id {user_id} no encontrado.")

        fields = []
        values = []
        if nombre is not None:
            fields.append('nombre = ?')
            values.append(nombre)
        if email is not None and email != user.email:
            if User.email_exists(email, exclude_id=user_id):
                raise ValueError(f"El email '{email}' ya esta registrado por otro usuario.")
            fields.append('email = ?')
            values.append(email)
        if rol is not None:
            if rol not in ('agente', 'marketing', 'admin'):
                raise ValueError(f"Rol invalido: {rol}")
            fields.append('rol = ?')
            values.append(rol)
        if activo is not None:
            fields.append('activo = ?')
            values.append(1 if activo else 0)

        if not fields:
            return user

        values.append(user_id)
        conn = get_db()
        conn.execute(f'UPDATE users SET {", ".join(fields)} WHERE id = ?', values)
        conn.commit()
        conn.close()
        return User.get(user_id)

    @staticmethod
    def set_password(user_id, new_password):
        user = User.get(user_id)
        if not user:
            raise ValueError(f"Usuario con id {user_id} no encontrado.")
        password_hash = generate_password_hash(new_password)
        conn = get_db()
        conn.execute('UPDATE users SET password_hash = ? WHERE id = ?', (password_hash, user_id))
        conn.commit()
        conn.close()
        return True

    @staticmethod
    def toggle_active(user_id):
        user = User.get(user_id)
        if not user:
            raise ValueError(f"Usuario con id {user_id} no encontrado.")
        new_activo = 0 if user.activo else 1
        conn = get_db()
        conn.execute('UPDATE users SET activo = ? WHERE id = ?', (new_activo, user_id))
        conn.commit()
        conn.close()
        return User.get(user_id)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def has_role(self, *roles):
        return self.rol in roles

    @property
    def is_active(self):
        return self.activo

    @property
    def is_supervisor(self):
        return self.rol in ('marketing', 'admin')

    def get_id(self):
        return str(self.id)


class Backup:
    """Registro de backups automaticos del sheet."""

    @staticmethod
    def create(row_count, status, error_message=None):
        conn = get_db()
        conn.execute(
            'INSERT INTO backups (row_count, status, error_message) VALUES (?, ?, ?)',
            (row_count, status, error_message)
        )
        conn.commit()
        conn.close()

    @staticmethod
    def all(limit=20):
        conn = get_db()
        rows = conn.execute(
            'SELECT * FROM backups ORDER BY id DESC LIMIT ?', (limit,)
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    @staticmethod
    def last():
        conn = get_db()
        row = conn.execute('SELECT * FROM backups ORDER BY id DESC LIMIT 1').fetchone()
        conn.close()
        return dict(row) if row else None


def get_whatsapp_status():
    """Estado persistido de la conexion WhatsApp/Evolution (o None si aun no hay datos)."""
    conn = get_db()
    row = conn.execute('SELECT * FROM whatsapp_connection WHERE id = 1').fetchone()
    conn.close()
    return dict(row) if row else None


def save_whatsapp_status(state, instance=None, status_reason=None, profile_name=None,
                         wuid=None, source='webhook', error=None, updated_at=None):
    """Guarda/actualiza el estado de conexion. Preserva profile_name/wuid si no se envian."""
    current = get_whatsapp_status() or {}
    payload = (
        instance if instance is not None else current.get('instance'),
        state,
        status_reason,
        profile_name if profile_name is not None else current.get('profile_name'),
        wuid if wuid is not None else current.get('wuid'),
        source,
        error,
        updated_at or now_str(),
    )
    conn = get_db()
    conn.execute(
        '''INSERT OR REPLACE INTO whatsapp_connection
           (id, instance, state, status_reason, profile_name, wuid, source, error, updated_at)
           VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)''',
        payload
    )
    conn.commit()
    conn.close()


def log_whatsapp_event(event, instance=None, state=None, detail=None):
    detail = (str(detail)[:1000] if detail is not None else None)
    conn = get_db()
    conn.execute(
        'INSERT INTO whatsapp_events (created_at, event, instance, state, detail) VALUES (?, ?, ?, ?, ?)',
        (now_str(), event, instance, state, detail)
    )
    conn.commit()
    conn.close()


def get_whatsapp_events(limit=30):
    conn = get_db()
    rows = conn.execute(
        'SELECT * FROM whatsapp_events ORDER BY id DESC LIMIT ?', (limit,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


class WhatsAppContact:
    """Cache persistente LID <-> telefono para resolver mensajes de WhatsApp."""

    @staticmethod
    def get_phone_by_lid(lid):
        conn = get_db()
        row = conn.execute('SELECT phone FROM whatsapp_contacts WHERE lid = ?', (lid,)).fetchone()
        conn.close()
        return row['phone'] if row and row['phone'] else None

    @staticmethod
    def get_lid_by_phone(phone):
        conn = get_db()
        row = conn.execute('SELECT lid FROM whatsapp_contacts WHERE phone = ?', (phone,)).fetchone()
        conn.close()
        return row['lid'] if row else None

    @staticmethod
    def save(lid, phone=None, push_name=None):
        if not lid:
            return
        existing = None
        conn = get_db()
        row = conn.execute('SELECT * FROM whatsapp_contacts WHERE lid = ?', (lid,)).fetchone()
        if row:
            existing = dict(row)
        conn.close()
        phone = phone or (existing.get('phone') if existing else None) or None
        push_name = push_name or (existing.get('push_name') if existing else None) or None
        conn = get_db()
        conn.execute(
            'INSERT OR REPLACE INTO whatsapp_contacts (lid, phone, push_name, updated_at) VALUES (?, ?, ?, ?)',
            (lid, phone, push_name, now_str())
        )
        conn.commit()
        conn.close()


class WhatsAppMessage:
    """Control de idempotencia para webhooks repetidos de Evolution API."""

    @staticmethod
    def begin(message_id, instance=None):
        """True si el mensaje debe procesarse; False si ya fue procesado o esta en curso."""
        if not message_id:
            return True
        conn = get_db()
        row = conn.execute('SELECT status FROM whatsapp_messages WHERE message_id = ?', (message_id,)).fetchone()
        if row:
            if row['status'] == 'error':
                conn.execute(
                    "UPDATE whatsapp_messages SET status = 'processing', updated_at = ? WHERE message_id = ?",
                    (now_str(), message_id)
                )
                conn.commit()
                conn.close()
                return True
            conn.close()
            return False
        conn.execute(
            '''INSERT INTO whatsapp_messages (message_id, instance, status, created_at, updated_at)
               VALUES (?, ?, 'processing', ?, ?)''',
            (message_id, instance, now_str(), now_str())
        )
        conn.commit()
        conn.close()
        return True

    @staticmethod
    def finish(message_id, status, detail=None):
        if not message_id:
            return
        detail = str(detail)[:500] if detail else None
        conn = get_db()
        cur = conn.execute(
            'UPDATE whatsapp_messages SET status = ?, detail = ?, updated_at = ? WHERE message_id = ?',
            (status, detail, now_str(), message_id)
        )
        if cur.rowcount == 0:
            conn.execute(
                '''INSERT INTO whatsapp_messages (message_id, status, detail, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?)''',
                (message_id, status, detail, now_str(), now_str())
            )
        conn.commit()
        conn.close()
