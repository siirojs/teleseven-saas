# =============================================================================
# website/server.py — เว็บไซต์ www.teleseven.org
# =============================================================================
from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from urllib.parse import quote

from flask import Flask, Response, abort, flash, jsonify, redirect, render_template, request, session
from markupsafe import Markup, escape
from sqlalchemy import (Boolean, Column, DateTime, Integer, LargeBinary, MetaData, String, Table, Text,
                        create_engine, func, select, text)
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.middleware.proxy_fix import ProxyFix

# =============================================================================
# 1. ตั้งค่า
# =============================================================================
BASE_DIR = Path(__file__).resolve().parent
ON_RENDER = bool(os.getenv('RENDER'))
TZ_TH = timezone(timedelta(hours=7))

DATABASE_URL = (os.getenv('DATABASE_URL') or '').strip() or 'sqlite:///' + str(BASE_DIR / 'website.db')
if DATABASE_URL.startswith('postgres://'):
    DATABASE_URL = DATABASE_URL.replace('postgres://', 'postgresql://', 1)
IS_SQLITE = DATABASE_URL.startswith('sqlite')

APP_URL = (os.getenv('APP_URL')
           or ('https://teleseven-app.onrender.com' if ON_RENDER else 'http://localhost:8501')).rstrip('/')
SECRET_KEY = os.getenv('SESSION_SECRET') or os.getenv('SECRET_KEY') or ''
SSO_SECRET = os.getenv('SSO_SECRET', '')
SSO_TTL = 300

ADMIN_USERNAME = (os.getenv('ADMIN_USERNAME') or 'admin').strip()
ADMIN_PASSWORD = os.getenv('ADMIN_PASSWORD') or ('' if ON_RENDER else 'ChangeMe@123')
ADMIN_RESET = os.getenv('ADMIN_RESET', '0').strip() == '1'

MB = 1024 * 1024
LIMITS = {'image': 5 * MB, 'video': 30 * MB, 'doc': 15 * MB, 'private': 10 * MB}
EXTS = {
    'image': {'.png', '.jpg', '.jpeg', '.gif', '.webp'},
    'video': {'.mp4', '.webm'},
    'doc': {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx'},
}
PRIVATE_EXTS = {'.pdf', '.jpg', '.jpeg', '.png'}
KIND_LABEL = {'image': 'รูปภาพ', 'video': 'วิดีโอ', 'doc': 'เอกสาร', 'private': 'เอกสารใบสมัคร'}
MIME = {
    '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.gif': 'image/gif',
    '.webp': 'image/webp', '.mp4': 'video/mp4', '.webm': 'video/webm', '.pdf': 'application/pdf',
    '.doc': 'application/msword',
    '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    '.xls': 'application/vnd.ms-excel',
    '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    '.ppt': 'application/vnd.ms-powerpoint',
    '.pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
}
APP_STATUS = {'NEW': 'ใหม่', 'CONTACTED': 'ติดต่อแล้ว', 'APPROVED': 'อนุมัติ', 'REJECTED': 'ไม่ผ่าน'}

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config.update(
    SECRET_KEY=SECRET_KEY or secrets.token_hex(32),
    MAX_CONTENT_LENGTH=LIMITS['video'] + 5 * MB,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=ON_RENDER,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
)
if ON_RENDER and not SECRET_KEY:
    print('WARNING: ยังไม่ได้ตั้ง SESSION_SECRET — ผู้ดูแลจะถูกออกจากระบบบ่อย')

# =============================================================================
# 2. ฐานข้อมูล
# =============================================================================
if IS_SQLITE:
    engine = create_engine(DATABASE_URL, connect_args={'check_same_thread': False})
else:
    engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_recycle=300, pool_size=3, max_overflow=2)

md = MetaData()

site_settings = Table(
    'site_settings', md,
    Column('key', String(64), primary_key=True),
    Column('value', Text),
    Column('updated_at', DateTime),
    Column('updated_by', String(64)),
)
site_media = Table(
    'site_media', md,
    Column('id', String(32), primary_key=True),
    Column('kind', String(16), nullable=False, index=True),
    Column('filename', String(255)),
    Column('mime', String(128)),
    Column('size', Integer),
    Column('title', String(255)),
    Column('data', LargeBinary),
    Column('created_at', DateTime),
    Column('created_by', String(64)),
)
site_admins = Table(
    'site_admins', md,
    Column('id', String(32), primary_key=True),
    Column('username', String(64), unique=True, nullable=False),
    Column('password_hash', String(255), nullable=False),
    Column('active', Boolean, default=True),
    Column('created_at', DateTime),
    Column('last_login_at', DateTime),
)
partner_applications = Table(
    'partner_applications', md,
    Column('id', String(32), primary_key=True),
    Column('created_at', DateTime, index=True),
    Column('reg_type', String(32)),
    Column('org_name', String(255)),
    Column('contact_name', String(255)),
    Column('phone', String(32)),
    Column('email', String(255)),
    Column('license_no', String(128)),
    Column('province', String(128)),
    Column('message', Text),
    Column('document_id', String(32)),
    Column('status', String(16), default='NEW', index=True),
    Column('admin_note', Text),
    Column('updated_at', DateTime),
    Column('updated_by', String(64)),
)
site_audit = Table(
    'site_audit', md,
    Column('id', String(32), primary_key=True),
    Column('created_at', DateTime),
    Column('actor', String(64)),
    Column('action', String(64)),
    Column('detail', Text),
)


def new_id() -> str:
    return uuid.uuid4().hex


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def audit(conn, actor: str, action: str, detail: str = '') -> None:
    conn.execute(site_audit.insert().values(
        id=new_id(), created_at=utcnow(), actor=(actor or '')[:64],
        action=action[:64], detail=(detail or '')[:2000],
    ))


# =============================================================================
# 3. รหัสผ่าน & SSO
# =============================================================================
_ROUNDS = 200_000


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, _ROUNDS)
    return ':'.join(['pbkdf2_sha256', str(_ROUNDS), base64.b64encode(salt).decode(), base64.b64encode(dk).decode()])


def verify_password(password: str, stored: str | None) -> bool:
    stored = stored or ''
    sep = ':' if ':' in stored else '$'
    parts = stored.split(sep)
    if len(parts) != 4 or parts[0] != 'pbkdf2_sha256':
        return False
    try:
        rounds = int(parts[1])
        salt = base64.b64decode(parts[2])
        expected = base64.b64decode(parts[3])
        dk = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, rounds)
        return hmac.compare_digest(dk, expected)
    except Exception:
        return False


def make_sso_url(email: str, role: str = 'patient') -> str:
    if not SSO_SECRET:
        return APP_URL
    payload = json.dumps({'email': email, 'role': role, 'exp': int(time.time()) + SSO_TTL}, separators=(',', ':')).encode()
    b64 = base64.urlsafe_b64encode(payload).decode().rstrip('=')
    sig = hmac.new(SSO_SECRET.encode('utf-8'), b64.encode('utf-8'), hashlib.sha256).hexdigest()
    return f'{APP_URL}/?sso={quote(f"{b64}.{sig}")}'


# =============================================================================
# 4. เนื้อหาเริ่มต้นของเว็บไซต์ (แก้จากหลังบ้านได้)
# =============================================================================
DEFAULT_CONTENT: dict = {
    'general': {
        'site_name': 'TeleSeven',
        'page_title': 'TeleSeven — แพลตฟอร์มการแพทย์ทางไกลครบวงจร',
        'meta_description': 'ปรึกษาแพทย์ออนไลน์ เชื่อมต่อคลินิกและร้านยาใกล้บ้าน ปลอดภัยตามมาตรฐาน PDPA',
        'logo': '',
        'logo_text': 'TELESEVEN',
        'logo_sub': 'TELEMEDICINE',
        'favicon': '',
        'og_image': '',
    },
    'announcement': {'enabled': False, 'text': '', 'link': ''},
    'nav': [
        {'label': 'บริการ', 'href': '#services'},
        {'label': 'พาร์ทเนอร์', 'href': '#partners'},
        {'label': 'ขั้นตอน', 'href': '#how'},
        {'label': 'ติดต่อเรา', 'href': '#contact'},
    ],
    'hero': {
        'badge': 'TELEMEDICINE PLATFORM',
        'title': 'ดูแลสุขภาพใกล้ชิดทุกที่ ด้วยแพลตฟอร์มการแพทย์ทางไกล',
        'subtitle': 'เชื่อมต่อผู้ป่วย แพทย์ คลินิก และร้านยาไว้ในระบบเดียว นัดหมาย ปรึกษา และรับยาได้อย่างสะดวกปลอดภัย',
        'primary_text': 'ลงทะเบียนใช้งาน',
        'primary_link': '#register',
        'secondary_text': 'เข้าสู่ระบบ',
        'secondary_link': '#login',
        'note': 'ใช้งานได้ทั้งผู้ป่วย แพทย์ คลินิก และร้านยา',
        'background': '',
    },
    'sections': {
        'services_title': 'บริการของเรา',
        'services_subtitle': 'ครบวงจรตั้งแต่การปรึกษาแพทย์จนถึงการรับยาและติดตามอาการ',
        'services_button_text': 'เริ่มต้นใช้งาน',
        'services_button_link': '#register',
        'partners_title': 'เครือข่ายพาร์ทเนอร์สุขภาพ',
        'partners_subtitle': 'ร่วมยกระดับบริการสาธารณสุขดิจิทัลไปด้วยกัน',
        'steps_title': 'ขั้นตอนการใช้งานง่ายๆ ใน 3 ขั้นตอน',
        'steps_subtitle': 'พร้อมเริ่มต้นดูแลสุขภาพได้ทันที',
        'show_news': False,
        'news_title': 'ข่าวสารและบทความ',
        'show_docs': False,
        'docs_title': 'เอกสารดาวน์โหลด',
    },
    'services': [
        {'title': 'ปรึกษาแพทย์ออนไลน์', 'desc': 'พูดคุยกับแพทย์ผ่านวิดีโอคอลได้ทุกที่ ทุกเวลา', 'icon': 'fa-stethoscope', 'image': '', 'color1': '#c4b5fd', 'color2': '#7c3aed', 'link': '#register:patient', 'link_text': 'สมัครผู้ป่วย'},
        {'title': 'ระบบจัดการคลินิก', 'desc': 'บันทึกประวัติการรักษา นัดหมาย และเชื่อมต่อเครือข่ายร้านยา', 'icon': 'fa-hospital', 'image': '', 'color1': '#a5b4fc', 'color2': '#4f46e5', 'link': '#register:clinic', 'link_text': 'สมัครพาร์ทเนอร์'},
        {'title': 'เครือข่ายร้านยาใกล้บ้าน', 'desc': 'รับใบสั่งยาอิเล็กทรอนิกส์และจัดส่งยาถึงมือผู้ป่วยอย่างถูกต้อง', 'icon': 'fa-pills', 'image': '', 'color1': '#93c5fd', 'color2': '#2563eb', 'link': '#register:pharmacy', 'link_text': 'ร่วมเครือข่าย'},
    ],
    'partners': [
        {'tab': 'คลินิก', 'heading': 'ขยายบริการคลินิกสู่ระบบออนไลน์', 'desc': 'เพิ่มช่องทางดูแลผู้ป่วยต่อเนื่องด้วยระบบเวชระเบียนและการนัดหมายครบวงจร', 'stat1_value': '24/7', 'stat1_label': 'รองรับการนัดหมายออนไลน์', 'stat2_value': 'PDPA', 'stat2_label': 'มาตรฐานความปลอดภัยข้อมูล', 'button_text': 'สมัครเป็นคลินิกพาร์ทเนอร์', 'button_link': '#register:clinic', 'image': '', 'color1': '#c4b5fd', 'color2': '#5b3fd6'},
        {'tab': 'ร้านยา', 'heading': 'เชื่อมต่อใบสั่งยากับแพทย์โดยตรง', 'desc': 'รับคำสั่งจ่ายยาและให้คำปรึกษาด้านยาแก่ผู้ป่วยในพื้นที่ได้สะดวกยิ่งขึ้น', 'stat1_value': '100%', 'stat1_label': 'ตรวจสอบประวัติใบสั่งยาได้', 'stat2_value': 'Fast', 'stat2_label': 'ลดเวลารอรับยาของผู้ป่วย', 'button_text': 'สมัครเป็นร้านยาพาร์ทเนอร์', 'button_link': '#register:pharmacy', 'image': '', 'color1': '#a5b4fc', 'color2': '#4338ca'},
    ],
    'steps': [
        {'title': 'ลงทะเบียนบัญชี', 'desc': 'กรอกข้อมูลพื้นฐานเพื่อสร้างบัญชีผู้ใช้งานในไม่กี่วินาที'},
        {'title': 'เลือกบริการหรือนัดหมายแพทย์', 'desc': 'เลือกแพทย์หรือคลินิกที่ต้องการรับคำปรึกษา'},
        {'title': 'รับคำปรึกษาและติดตามผล', 'desc': 'พบแพทย์ออนไลน์ พร้อมรับใบสั่งยาและคำแนะนำการดูแลต่อเนื่อง'},
    ],
    'video': {'enabled': False, 'title': 'แนะนำแพลตฟอร์ม', 'subtitle': '', 'youtube_url': '', 'video': '', 'poster': ''},
    'news': [],
    'documents': [],
    'contact': {'phone': '', 'email': 'contact@teleseven.org', 'line_id': '', 'address': '', 'hours': 'จันทร์ - ศุกร์ 08:30 - 17:30 น.'},
    'social': {'show_floating': False, 'facebook': '', 'line': '', 'whatsapp': '', 'linkedin': '', 'youtube': '', 'instagram': '', 'tiktok': '', 'x': ''},
    'footer': {
        'about': 'แพลตฟอร์มการแพทย์ทางไกลที่เชื่อมต่อผู้ป่วย แพทย์ คลินิก และร้านยาอย่างปลอดภัย',
        'copyright': '© {year} TeleSeven. All rights reserved.',
        'emergency_note': 'กรณีฉุกเฉินทางการแพทย์ กรุณาโทร 1669',
        'privacy_url': '/privacy',
        'terms_url': '/terms',
    },
    'reg_types': [
        {'code': 'patient', 'label': 'ผู้ป่วย / บุคคลทั่วไป', 'desc': 'สมัครสมาชิกเพื่อปรึกษาแพทย์และติดตามการรักษา', 'icon': 'fa-user', 'target': 'patient', 'license_label': ''},
        {'code': 'doctor', 'label': 'แพทย์', 'desc': 'สมัครเข้าร่วมให้บริการปรึกษาทางการแพทย์', 'icon': 'fa-user-doctor', 'target': 'partner', 'license_label': 'เลขที่ใบประกอบวิชาชีพเวชกรรม'},
        {'code': 'clinic', 'label': 'คลินิก / สถานพยาบาล', 'desc': 'เชื่อมต่อคลินิกเข้าสู่เครือข่าย TeleSeven', 'icon': 'fa-hospital', 'target': 'partner', 'license_label': 'เลขที่ใบอนุญาตสถานพยาบาล'},
        {'code': 'pharmacy', 'label': 'ร้านยา', 'desc': 'เข้าร่วมเครือข่ายรับใบสั่งยาและจัดส่งยา', 'icon': 'fa-prescription-bottle-medical', 'target': 'partner', 'license_label': 'เลขที่ใบอนุญาตขายยา'},
    ],
}

SOCIAL_META = [
    ('facebook', 'Facebook', 'fa-facebook-f'),
    ('line', 'LINE', 'fa-line'),
    ('whatsapp', 'WhatsApp', 'fa-whatsapp'),
    ('linkedin', 'LinkedIn', 'fa-linkedin-in'),
    ('youtube', 'YouTube', 'fa-youtube'),
    ('instagram', 'Instagram', 'fa-instagram'),
    ('tiktok', 'TikTok', 'fa-tiktok'),
    ('x', 'X', 'fa-x-twitter'),
]


def deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_content() -> dict:
    try:
        with engine.connect() as conn:
            row = conn.execute(select(site_settings.c.value).where(site_settings.c.key == 'content')).fetchone()
            if row and row[0]:
                return deep_merge(DEFAULT_CONTENT, json.loads(row[0]))
    except Exception:
        pass
    return copy.deepcopy(DEFAULT_CONTENT)


def build_socials(c: dict) -> list[dict]:
    soc = c.get('social') or {}
    out = []
    for key, label, icon in SOCIAL_META:
        url = (soc.get(key) or '').strip()
        if url.startswith(('http://', 'https://')):
            out.append({'key': key, 'label': label, 'icon': icon, 'url': url})
    return out


# =============================================================================
# 5. Jinja Filters & Helpers
# =============================================================================
@app.template_filter('safe_href')
def safe_href(val: str | None) -> str:
    s = (val or '').strip()
    if s.startswith(('#', '/', 'http://', 'https://', 'mailto:', 'tel:')):
        return s
    return '#'


@app.template_filter('css_color')
def css_color(val: str | None, default: str = '#5b3fd6') -> str:
    s = (val or '').strip()
    return s if re.fullmatch(r'#[0-9a-fA-F]{3}([0-9a-fA-F]{3})?', s) else default


@app.template_filter('nl2br')
def nl2br(val: str | None) -> Markup:
    return Markup('<br>').join(escape(val or '').splitlines())


@app.template_filter('youtube_id')
def youtube_id(url: str | None) -> str:
    m = re.search(r'(?:youtu\.be/|youtube\.com/(?:watch\?v=|embed/|shorts/))([A-Za-z0-9_-]{11})', url or '')
    return m.group(1) if m else ''


def media_url(media_id: str | None) -> str:
    return f'/media/{media_id}' if media_id else ''


def csrf_token() -> str:
    tok = session.get('_csrf')
    if not tok:
        tok = secrets.token_hex(24)
        session['_csrf'] = tok
    return tok


def check_csrf() -> bool:
    sent = request.headers.get('X-CSRF-Token') or request.form.get('csrf_token') or ''
    return bool(sent and session.get('_csrf') and hmac.compare_digest(sent, session['_csrf']))


app.jinja_env.globals.update(media_url=media_url, csrf_token=csrf_token)


# =============================================================================
# 6. Routes หน้าเว็บ & API
# =============================================================================
@app.get('/healthz')
def healthz():
    return jsonify({'ok': True})


@app.get('/')
def index():
    c = load_content()
    return render_template(
        'landing.html',
        c=c,
        reg_types=c.get('reg_types') or DEFAULT_CONTENT['reg_types'],
        socials=build_socials(c),
        year=datetime.now(TZ_TH).year,
    )


@app.get('/media/<media_id>')
def serve_media(media_id: str):
    with engine.connect() as conn:
        row = conn.execute(select(site_media).where(site_media.c.id == media_id)).mappings().first()
    if not row or not row['data'] or row['kind'] == 'private':
        abort(404)
    return Response(row['data'], mimetype=row['mime'] or 'application/octet-stream')


@app.get('/privacy')
def privacy_page():
    c = load_content()
    try:
        return render_template('legal.html', c=c, kind='privacy', title='นโยบายความเป็นส่วนตัว', year=datetime.now(TZ_TH).year)
    except Exception:
        return '<h1>นโยบายความเป็นส่วนตัว (PDPA)</h1><p>ข้อมูลของคุณได้รับการคุ้มครองตามกฎหมาย PDPA</p>'


@app.get('/terms')
def terms_page():
    c = load_content()
    try:
        return render_template('legal.html', c=c, kind='terms', title='ข้อกำหนดการใช้งาน', year=datetime.now(TZ_TH).year)
    except Exception:
        return '<h1>ข้อกำหนดการใช้งาน</h1><p>ข้อกำหนดการใช้งานแพลตฟอร์ม TeleSeven</p>'


@app.post('/api/login')
def api_login():
    if not check_csrf():
        return jsonify({'ok': False, 'message': 'เซสชันหมดอายุ กรุณารีเฟรชหน้าเว็บ'}), 400
    data = request.get_json(silent=True) or {}
    username = (data.get('username') or '').strip().lower()
    password = data.get('password') or ''
    if not username or not password:
        return jsonify({'ok': False, 'message': 'กรุณากรอก User และ Password'}), 400

    try:
        with engine.connect() as conn:
            row = conn.execute(
                text('SELECT email, password_hash, role FROM users WHERE LOWER(email) = :u LIMIT 1'),
                {'u': username},
            ).mappings().first()
    except SQLAlchemyError:
        return jsonify({'ok': False, 'message': 'ยังไม่พบตารางผู้ใช้งานในฐานข้อมูล กรุณาเชื่อมต่อฐานข้อมูลของแอปหลัก'}), 500

    if not row:
        return jsonify({'ok': False, 'code': 'NOT_REGISTERED', 'message': 'ไม่พบบัญชีนี้ในระบบ กรุณาลงทะเบียนก่อนใช้งาน'}), 404
    if not verify_password(password, row['password_hash']):
        return jsonify({'ok': False, 'message': 'รหัสผ่านไม่ถูกต้อง'}), 401

    return jsonify({'ok': True, 'redirect': make_sso_url(row['email'], row.get('role') or 'patient')})


@app.post('/api/register/patient')
def api_register_patient():
    if not check_csrf():
        return jsonify({'ok': False, 'message': 'เซสชันหมดอายุ กรุณารีเฟรชหน้าเว็บ'}), 400
    data = request.get_json(silent=True) or {}
    full_name = (data.get('full_name') or '').strip()
    email = (data.get('email') or '').strip().lower()
    password = data.get('password') or ''
    consent = bool(data.get('consent'))

    if not full_name or not email or '@' not in email:
        return jsonify({'ok': False, 'message': 'กรุณากรอกชื่อ-นามสกุลและอีเมลให้ถูกต้อง'}), 400
    if len(password) < 8:
        return jsonify({'ok': False, 'message': 'รหัสผ่านต้องมีอย่างน้อย 8 ตัวอักษร'}), 400
    if not consent:
        return jsonify({'ok': False, 'message': 'กรุณายอมรับข้อกำหนดและนโยบายความเป็นส่วนตัว'}), 400

    try:
        with engine.begin() as conn:
            exists = conn.execute(text('SELECT 1 FROM users WHERE LOWER(email) = :e LIMIT 1'), {'e': email}).first()
            if exists:
                return jsonify({'ok': False, 'message': 'อีเมลนี้ถูกใช้งานแล้ว กรุณาเข้าสู่ระบบ'}), 409
            conn.execute(
                text('INSERT INTO users (email, full_name, password_hash, role, created_at) VALUES (:e, :n, :p, :r, :t)'),
                {'e': email, 'n': full_name, 'p': hash_password(password), 'r': 'patient', 't': utcnow()},
            )
    except SQLAlchemyError:
        return jsonify({'ok': False, 'message': 'ไม่สามารถบันทึกข้อมูลได้ กรุณาตรวจสอบโครงสร้างตาราง users ในฐานข้อมูล'}), 500

    return jsonify({'ok': True, 'message': 'สมัครสมาชิกสำเร็จ', 'redirect': make_sso_url(email, 'patient')})


@app.post('/api/register/partner')
def api_register_partner():
    if not check_csrf():
        return jsonify({'ok': False, 'message': 'เซสชันหมดอายุ กรุณารีเฟรชหน้าเว็บ'}), 400
    f = request.form
    org_name = (f.get('org_name') or '').strip()
    contact_name = (f.get('contact_name') or '').strip()
    phone = (f.get('phone') or '').strip()
    email = (f.get('email') or '').strip().lower()
    if not (org_name and contact_name and phone and email):
        return jsonify({'ok': False, 'message': 'กรุณากรอกข้อมูลที่จำเป็นให้ครบถ้วน'}), 400
    if not f.get('consent'):
        return jsonify({'ok': False, 'message': 'กรุณายอมรับนโยบายความเป็นส่วนตัว'}), 400

    doc_id = None
    up = request.files.get('document')
    if up and up.filename:
        ext = Path(up.filename).suffix.lower()
        if ext not in PRIVATE_EXTS:
            return jsonify({'ok': False, 'message': 'รองรับเฉพาะไฟล์ PDF, JPG, PNG เท่านั้น'}), 400
        raw = up.read()
        if len(raw) > LIMITS['private']:
            return jsonify({'ok': False, 'message': 'ไฟล์มีขนาดเกิน 10 MB'}), 400
        doc_id = new_id()
        with engine.begin() as conn:
            conn.execute(site_media.insert().values(
                id=doc_id, kind='private', filename=up.filename[:255],
                mime=MIME.get(ext, 'application/octet-stream'), size=len(raw),
                title=org_name[:255], data=raw, created_at=utcnow(), created_by=email[:64],
            ))

    with engine.begin() as conn:
        conn.execute(partner_applications.insert().values(
            id=new_id(), created_at=utcnow(), reg_type=(f.get('reg_type') or 'partner')[:32],
            org_name=org_name[:255], contact_name=contact_name[:255], phone=phone[:32],
            email=email[:255], license_no=(f.get('license_no') or '')[:128],
            province=(f.get('province') or '')[:128], message=(f.get('message') or '')[:3000],
            document_id=doc_id, status='NEW',
        ))
    return jsonify({'ok': True, 'message': 'ได้รับใบสมัครเรียบร้อยแล้ว ทีมงานจะติดต่อกลับภายใน 2 วันทำการ'})


# =============================================================================
# 7. เริ่มต้นฐานข้อมูล
# =============================================================================
def init_db() -> None:
    try:
        md.create_all(engine)
        if ADMIN_USERNAME and ADMIN_PASSWORD:
            with engine.begin() as conn:
                existing = conn.execute(
                    select(site_admins.c.id).where(site_admins.c.username == ADMIN_USERNAME)
                ).first()
                if not existing:
                    conn.execute(site_admins.insert().values(
                        id=new_id(), username=ADMIN_USERNAME,
                        password_hash=hash_password(ADMIN_PASSWORD),
                        active=True, created_at=utcnow(),
                    ))
                elif ADMIN_RESET:
                    conn.execute(
                        site_admins.update()
                        .where(site_admins.c.username == ADMIN_USERNAME)
                        .values(password_hash=hash_password(ADMIN_PASSWORD))
                    )
    except Exception as exc:
        print(f'WARNING: init_db error: {exc}')


init_db()

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', '5000')), debug=not ON_RENDER)
