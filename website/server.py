
# =============================================================================
# website/server.py — เว็บไซต์ www.teleseven.org + หลังบ้าน /admin
#
#   /            หน้าเว็บ (เนื้อหาทั้งหมดแก้ไขได้จากหลังบ้าน)
#   /privacy     นโยบายความเป็นส่วนตัว   /terms  ข้อกำหนดการใช้บริการ
#   /admin       หลังบ้าน: แก้ข้อความ อัปโหลดรูป วิดีโอ เอกสาร โซเชียลมีเดีย ประเภทการลงทะเบียน
#   /api/login   ตรวจรหัสผ่านกับฐานข้อมูลเดียวกับระบบ Telemed แล้วพาเข้าแอปอัตโนมัติ (SSO)
#
# รันบนเครื่อง:  cd website && python server.py
# รันบน Render: ใช้ Start Command ที่ตั้งไว้ใน Render (gunicorn server:app ...)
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
from flask import send_from_directory
from markupsafe import Markup, escape
from sqlalchemy import (Boolean, Column, DateTime, Integer, LargeBinary, MetaData, String, Table, Text,
                        create_engine, func, select, text)
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.middleware.proxy_fix import ProxyFix
import sys
from pathlib import Path

_ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

import i18n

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
i18n.init_flask(app)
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
# 2. ไอคอนแบบเส้น
# =============================================================================
ICONS = {
    'stethoscope': '<path d="M6 3v6a4 4 0 0 0 8 0V3"/><path d="M10 13v3a5 5 0 0 0 10 0v-2"/><circle cx="20" cy="12" r="2"/>',
    'doctor': '<circle cx="9" cy="7" r="4"/><path d="M2 21v-1a6 6 0 0 1 12 0v1"/><path d="M16 11l2 2 4-4"/>',
    'heart': '<path d="M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1-1.1a5.5 5.5 0 0 0-7.8 7.8L12 21l8.8-8.6a5.5 5.5 0 0 0 0-7.8z"/>',
    'pulse': '<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>',
    'pharmacy': '<rect x="3" y="7" width="18" height="14" rx="2"/><path d="M8 7V5a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><path d="M12 11v6M9 14h6"/>',
    'record': '<path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6M9 13h6M9 17h6"/>',
    'video': '<rect x="2" y="6" width="14" height="12" rx="2"/><path d="M16 10l6-4v12l-6-4z"/>',
    'calendar': '<rect x="3" y="4" width="18" height="18" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/>',
    'user': '<circle cx="12" cy="8" r="4"/><path d="M4 21v-1a8 8 0 0 1 16 0v1"/>',
    'hospital': '<path d="M3 21h18M5 21V7l7-4 7 4v14"/><path d="M12 9v6M9 12h6"/>',
    'home': '<path d="M3 11l9-8 9 8"/><path d="M5 10v11h14V10"/><path d="M10 21v-6h4v6"/>',
    'shield': '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="M9 12l2 2 4-4"/>',
    'building': '<path d="M3 21h18M4 21V10l8-6 8 6v11"/><path d="M9 21v-6h6v6"/>',
    'landmark': '<path d="M3 21h18M5 21V11M9 21V11M15 21V11M19 21V11"/><path d="M2 11l10-7 10 7z"/>',
    'truck': '<path d="M1 6h13v11H1zM14 10h4l3 3v4h-7z"/><circle cx="5.5" cy="18.5" r="2"/><circle cx="17.5" cy="18.5" r="2"/>',
    'package': '<path d="M21 8l-9-5-9 5v8l9 5 9-5z"/><path d="M3 8l9 5 9-5M12 13v8"/>',
}
ICON_ALIAS = {'user-doctor': 'doctor', 'heart-pulse': 'pulse', 'prescription-bottle-medical': 'pharmacy',
              'file-medical': 'record', 'hand-holding-heart': 'heart', 'shield-heart': 'shield',
              'building-columns': 'landmark', 'truck-medical': 'truck', 'truck-fast': 'package'}
ICON_OPTIONS = [('stethoscope', 'หูฟังแพทย์'), ('doctor', 'แพทย์'), ('heart', 'หัวใจ / สุขภาพใจ / ดูแลผู้ป่วย'),
                ('pulse', 'ชีพจร / โรคเรื้อรัง'), ('pharmacy', 'ร้านยา / ยา'), ('record', 'เวชระเบียน / เอกสาร'),
                ('video', 'วิดีโอคอล'), ('calendar', 'ปฏิทิน / นัดหมาย'), ('user', 'ผู้ใช้ / ผู้ป่วย'),
                ('hospital', 'คลินิก / โรงพยาบาล'), ('home', 'บ้าน'), ('shield', 'โล่ / ประกัน / ความปลอดภัย'),
                ('building', 'อาคาร / สำนักงาน'), ('landmark', 'หน่วยงานรัฐ'), ('truck', 'รถ / รถพยาบาล'),
                ('package', 'พัสดุ / ขนส่ง')]

def svg_icon(name: str | None) -> Markup:
    key = (name or '').strip().replace('fa-', '')
    key = ICON_ALIAS.get(key, key)
    return Markup('<svg viewBox="0 0 24 24" aria-hidden="true">' + ICONS.get(key, ICONS['stethoscope']) + '</svg>')

# =============================================================================
# 3. ฐานข้อมูล (ตารางของเว็บไซต์ ไม่ชนกับตารางของแอป)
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

def audit(conn, actor_name: str, action: str, detail: str = '') -> None:
    conn.execute(site_audit.insert().values(id=new_id(), created_at=utcnow(), actor=(actor_name or '')[:64],
                                            action=action[:64], detail=(detail or '')[:2000]))

# =============================================================================
# 4. รหัสผ่านและ SSO (รูปแบบเดียวกับ app.py)
# =============================================================================
_ROUNDS = 200_000
_LEGACY_SEP = chr(36)

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, _ROUNDS)
    return ':'.join(['pbkdf2_sha256', str(_ROUNDS), base64.b64encode(salt).decode(), base64.b64encode(dk).decode()])

def verify_password(password: str, stored: str | None) -> bool:
    stored = stored or ''
    sep = ':' if ':' in stored else _LEGACY_SEP
    try:
        _, rounds, salt_b64, hash_b64 = stored.split(sep)
        dk = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), base64.b64decode(salt_b64), int(rounds))
        return hmac.compare_digest(dk, base64.b64decode(hash_b64))
    except (ValueError, TypeError):
        return False

def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')

def make_sso_token(user_id: str) -> str:
    payload = json.dumps({'uid': user_id, 'exp': int(time.time()) + SSO_TTL, 'n': secrets.token_hex(8)},
                         separators=(',', ':')).encode()
    body = _b64u(payload)
    sig = _b64u(hmac.new(SSO_SECRET.encode(), body.encode(), hashlib.sha256).digest())
    return body + '.' + sig

# =============================================================================
# 5. เนื้อหาเริ่มต้น (แก้ไขได้ทั้งหมดจากหลังบ้าน)
# =============================================================================
PRIVACY_DEFAULT = """{company} ("ผู้ให้บริการ") ให้ความสำคัญกับการคุ้มครองข้อมูลส่วนบุคคลของผู้ใช้บริการแพลตฟอร์ม Teleseven ตามพระราชบัญญัติคุ้มครองข้อมูลส่วนบุคคล พ.ศ. 2562 (PDPA) นโยบายนี้อธิบายว่าเราเก็บ ใช้ และเปิดเผยข้อมูลของท่านอย่างไร

1. ข้อมูลที่เราเก็บรวบรวม
- ข้อมูลระบุตัวตนและการติดต่อ เช่น ชื่อ-นามสกุล อีเมล เบอร์โทรศัพท์ ที่อยู่สำหรับจัดส่งยา
- ข้อมูลสุขภาพ ซึ่งเป็นข้อมูลอ่อนไหวตามมาตรา 26 เช่น อาการ ประวัติการรักษา ประวัติแพ้ยา ผลการวินิจฉัย และใบสั่งยา เราเก็บข้อมูลประเภทนี้เมื่อได้รับความยินยอมโดยชัดแจ้งจากท่านเท่านั้น
- ข้อมูลการชำระเงินและการทำธุรกรรม
- ข้อมูลการใช้งานระบบ เช่น วันเวลาที่เข้าใช้งาน และบันทึกการเข้าถึงข้อมูล

2. วัตถุประสงค์ในการใช้ข้อมูล
- ให้บริการนัดหมาย ปรึกษาแพทย์ทางไกล ออกใบสั่งยา จ่ายยา และจัดส่งยา
- บันทึกเวชระเบียนเพื่อความต่อเนื่องและความปลอดภัยในการรักษา
- รับชำระเงิน ออกเอกสารทางบัญชี และปฏิบัติตามกฎหมาย
- ติดต่อสื่อสารเกี่ยวกับนัดหมายและบริการ

3. การเปิดเผยข้อมูล
เราเปิดเผยข้อมูลเฉพาะเท่าที่จำเป็นแก่แพทย์ สถานพยาบาล ร้านยา และผู้ให้บริการจัดส่งที่เกี่ยวข้องกับการรักษาของท่าน หรือเมื่อกฎหมายกำหนด เราไม่ขายข้อมูลส่วนบุคคลของท่าน

4. ระยะเวลาในการเก็บข้อมูล
เราเก็บข้อมูลเท่าที่จำเป็นตามวัตถุประสงค์ และตามระยะเวลาที่กฎหมายว่าด้วยสถานพยาบาลและกฎหมายอื่นกำหนด

5. สิทธิของเจ้าของข้อมูล
ท่านมีสิทธิขอเข้าถึงและขอรับสำเนาข้อมูล ขอแก้ไขข้อมูลให้ถูกต้อง ขอลบหรือทำลายข้อมูล ขอระงับหรือคัดค้านการใช้ข้อมูล ขอโอนย้ายข้อมูล และถอนความยินยอมได้ทุกเมื่อ รวมถึงร้องเรียนต่อสำนักงานคณะกรรมการคุ้มครองข้อมูลส่วนบุคคล

6. การรักษาความปลอดภัย
เราเข้ารหัสการรับส่งข้อมูล จำกัดสิทธิ์การเข้าถึงเฉพาะผู้เกี่ยวข้องกับการรักษา และบันทึกทุกการเข้าถึงเพื่อตรวจสอบย้อนหลัง

7. ติดต่อเจ้าหน้าที่คุ้มครองข้อมูลส่วนบุคคล (DPO)
อีเมล: {dpo_email}"""

TERMS_DEFAULT = """ข้อกำหนดนี้เป็นข้อตกลงระหว่างผู้ใช้บริการกับ {company} ในการใช้แพลตฟอร์ม Teleseven

1. ลักษณะของบริการ
Teleseven เป็นแพลตฟอร์มที่เชื่อมผู้ป่วยกับแพทย์ สถานพยาบาล และร้านยาที่ได้รับอนุญาต การวินิจฉัยและการรักษาเป็นความรับผิดชอบของผู้ประกอบวิชาชีพที่ให้บริการแก่ท่าน

2. ไม่ใช่บริการฉุกเฉิน
บริการนี้ไม่ใช้สำหรับเหตุฉุกเฉิน หากมีอาการรุนแรง โปรดโทร 1669 หรือไปห้องฉุกเฉินที่ใกล้ที่สุดทันที

3. บัญชีผู้ใช้
ท่านต้องให้ข้อมูลที่ถูกต้องและเป็นจริง และเก็บรักษารหัสผ่านเป็นความลับ

4. การชำระเงิน การยกเลิก และการเลื่อนนัด
- ยกเลิกล่วงหน้าอย่างน้อย 24 ชั่วโมงก่อนเวลานัด ได้รับเงินคืนเต็มจำนวน
- เลื่อนนัดได้สูงสุด 2 ครั้ง โดยต้องเลื่อนก่อนเวลานัดอย่างน้อย 2 ชั่วโมง
- กรณีไม่มาตามนัด ขอสงวนสิทธิ์ไม่คืนค่าปรึกษา

5. ยาและการจัดส่ง
ยาทุกรายการจ่ายตามใบสั่งของแพทย์และผ่านการตรวจสอบของเภสัชกร ยาบางประเภทอาจจัดส่งไม่ได้ตามที่กฎหมายกำหนด

6. พาร์ทเนอร์
แพทย์ สถานพยาบาล และร้านยาต้องผ่านการตรวจสอบใบอนุญาตก่อนให้บริการ และปฏิบัติตามมาตรฐานวิชาชีพและกฎหมายที่เกี่ยวข้อง

7. การติดต่อ
อีเมล: {email}"""

DEFAULT_CONTENT = {
    'general': {
        'site_name': 'Teleseven', 'logo_part1': 'Tele', 'logo_part2': 'seven', 'logo_sub': 'HEALTH', 'logo': '',
        'page_title': 'Teleseven — ปรึกษาแพทย์ออนไลน์ เวชระเบียนมาตรฐาน และร้านยาใกล้บ้าน',
        'meta_description': 'Teleseven แพลตฟอร์มการแพทย์ทางไกล ปรึกษาแพทย์ผ่านวิดีโอ รับใบสั่งยาอิเล็กทรอนิกส์และจัดส่งยา'
                            'จากร้านยาใกล้บ้าน พร้อมเวชระเบียนตามมาตรฐาน HL7 FHIR สำหรับผู้ป่วย คลินิก แพทย์ และร้านยา',
        'og_title': 'Teleseven — เชื่อมคุณสู่สุขภาพที่ดีกว่า',
        'og_description': 'ปรึกษาแพทย์ออนไลน์ รับยาถึงบ้าน และเวชระเบียนมาตรฐานสากล ในระบบเดียว',
        'canonical_url': 'https://www.teleseven.org/', 'og_image': '', 'favicon': '',
    },
    'announcement': {'enabled': False, 'text': '', 'link': ''},
        'reg_status': {'open': True, 'message': 'กำลังปรับปรุงระบบ กรุณาลงทะเบียนภายหลัง'},
    'nav': [
        {'label': 'ผู้รับบริการ', 'href': '#care'},
        {'label': 'คลินิกและโรงพยาบาล', 'href': '#partners:0'},
        {'label': 'แพทย์', 'href': '#partners:1'},
        {'label': 'ร้านยา', 'href': '#partners:2'},
    ],
    'hero': {
        'badge': 'VIRTUAL CARE PLATFORM',
        'title': 'เชื่อมคุณสู่สุขภาพที่ดีกว่า',
        'subtitle': 'Teleseven เชื่อมผู้ป่วยกับแพทย์ คลินิก และร้านยาในระบบเดียว ตั้งแต่นัดหมาย ปรึกษาผ่านวิดีโอ '
                    'ไปจนถึงรับยาถึงบ้าน พร้อมเวชระเบียนที่บันทึกตามมาตรฐานสากล',
        'primary_text': 'เริ่มปรึกษาแพทย์', 'primary_link': '#login',
        'secondary_text': 'ดูขั้นตอนการใช้งาน', 'secondary_link': '#how',
        'note': 'ไม่ใช่บริการสำหรับเหตุฉุกเฉิน · กรณีฉุกเฉินโทร 1669',
        'background': '',
    },
    'sections': {
        'services_title': 'การดูแลที่คุณต้องการ ครบในที่เดียว',
        'services_subtitle': 'เลือกบริการที่ตรงกับความต้องการ พบแพทย์ที่ผ่านการตรวจสอบใบอนุญาตแล้ว จากที่บ้านหรือที่ทำงาน',
        'services_button_text': 'เริ่มรับการดูแล', 'services_button_link': '#login',
        'partners_title': 'เปลี่ยนการแพทย์ทางไกล\nให้เป็นพลังสู่สุขภาพที่ดีกว่า',
        'partners_subtitle': 'แพลตฟอร์ม SaaS ที่คลินิก แพทย์อิสระ และร้านยา เปิดบัญชีและทำงานร่วมกันได้ในระบบเดียว',
        'steps_title': 'ใช้งานง่ายใน 3 ขั้นตอน',
        'steps_subtitle': 'ลงทะเบียนครั้งเดียว ใช้บริการได้กับทุกแพทย์และคลินิกในเครือข่าย',
        'standards_title': 'ข้อมูลสุขภาพของคุณ ปลอดภัยและเป็นมาตรฐาน',
        'standards_subtitle': 'ระบบเวชระเบียนอิเล็กทรอนิกส์ (EMR)และความเป็นส่วนตัวออกแบบตามมาตรฐานที่ใช้ในวงการสาธารณสุขทั่วโลก',
        'standards_fineprint': 'ระบบออกแบบให้สอดคล้องกับมาตรฐานข้างต้น ข้อความนี้ไม่ได้หมายความว่าได้รับการรับรองจากหน่วยงานใด',
        'faq_title': 'คำถามที่พบบ่อย',
        'faq_subtitle': 'หากไม่พบคำตอบที่ต้องการ ติดต่อทีมงานได้ตามช่องทางด้านล่าง',
        'news_title': 'ข่าวสารและกิจกรรม', 'show_news': True,
        'docs_title': 'เอกสารดาวน์โหลด', 'show_docs': True,
    },
    'services': [
        {'icon': 'stethoscope', 'title': 'ปรึกษาแพทย์ทั่วไป',
         'desc': 'ไข้หวัด ภูมิแพ้ ปวดหัว ท้องเสีย หรืออาการเจ็บป่วยเล็กน้อย ปรึกษาผ่านวิดีโอ แชท หรือโทรเสียง',
         'link_text': 'นัดพบแพทย์', 'link': '#login', 'link2_text': '', 'link2': '',
         'image': '', 'color1': '#CFC6FF', 'color2': '#7B61FF'},
        {'icon': 'doctor', 'title': 'แพทย์เฉพาะทาง',
         'desc': 'พบอายุรแพทย์ แพทย์ผิวหนัง กุมารแพทย์ และสาขาอื่น ๆ จากคลินิกและแพทย์อิสระในเครือข่าย',
         'link_text': 'ค้นหาแพทย์เฉพาะทาง', 'link': '#login', 'link2_text': '', 'link2': '',
         'image': '', 'color1': '#BDE7F0', 'color2': '#3C9DB8'},
        {'icon': 'heart', 'title': 'สุขภาพใจ',
         'desc': 'ปรึกษาจิตแพทย์และผู้เชี่ยวชาญเรื่องความเครียด ความวิตกกังวล การนอนหลับ ในพื้นที่ที่เป็นส่วนตัว',
         'link_text': 'นัดปรึกษา', 'link': '#login', 'link2_text': '', 'link2': '',
         'image': '', 'color1': '#FAD7E4', 'color2': '#C9577F'},
        {'icon': 'pulse', 'title': 'ดูแลโรคเรื้อรัง',
         'desc': 'ติดตามอาการเบาหวาน ความดันโลหิตสูง และไขมันในเลือดกับแพทย์คนเดิม พร้อมต่อยาอย่างต่อเนื่อง',
         'link_text': 'นัดติดตามอาการ', 'link': '#login', 'link2_text': 'ต่อยาเดิม', 'link2': '#login',
         'image': '', 'color1': '#FCE3C2', 'color2': '#E08A2E'},
        {'icon': 'pharmacy', 'title': 'ร้านยาและจัดส่งยา',
         'desc': 'ใบสั่งยาอิเล็กทรอนิกส์ส่งตรงถึงร้านยาใกล้บ้าน เภสัชกรตรวจสอบก่อนจ่ายยา และจัดส่งถึงมือคุณ',
         'link_text': 'ติดตามคำสั่งซื้อยา', 'link': '#login', 'link2_text': '', 'link2': '',
         'image': '', 'color1': '#CDEFD8', 'color2': '#2E9E62'},
        {'icon': 'record', 'title': 'เวชระเบียนของฉัน',
         'desc': 'ดูประวัติการรักษา ประวัติแพ้ยา และรายการยาได้ทุกที่ ข้อมูลเดียวใช้ได้กับทุกคลินิกในเครือข่าย',
         'link_text': 'เข้าดูเวชระเบียน', 'link': '#login', 'link2_text': '', 'link2': '',
         'image': '', 'color1': '#D9DCEB', 'color2': '#4A5385'},
    ],
    'partners': [
        {'tab': 'คลินิกและโรงพยาบาล', 'heading': 'คลินิกออนไลน์ของคุณ\nพร้อมใช้งานโดยไม่ต้องลงทุนระบบเอง',
         'desc': 'จัดการแพทย์ ตารางนัด ห้องตรวจออนไลน์ เวชระเบียน และการเงินจากแดชบอร์ดเดียว '
                 'กำหนดค่าปรึกษาและส่วนแบ่งแพทย์ได้เอง และเลือกจ่ายยาจากห้องยาของคลินิกหรือร้านยาในเครือข่าย',
         'stat1_value': '3 รูปแบบ', 'stat1_label': 'การจัดยา: ร้านในเครือ · ร้านเครือข่าย · แบบผสม',
         'stat2_value': '1 แดชบอร์ด', 'stat2_label': 'นัดหมาย เวชระเบียน รายได้ และรายงาน',
         'button_text': 'สมัครเป็นคลินิกพาร์ทเนอร์', 'button_link': '#register:clinic',
         'image': '', 'image_alt': 'ทีมแพทย์ในคลินิก', 'color1': '#CFC6FF', 'color2': '#4B2FD6'},
        {'tab': 'แพทย์อิสระ', 'heading': 'เปิดคลินิกออนไลน์ส่วนตัว\nรับรายได้อย่างโปร่งใส',
         'desc': 'ตั้งเวลาออกตรวจ ราคา และช่องทางปรึกษาได้เอง ระบบคำนวณ Doctor fee หักภาษี ณ ที่จ่าย '
                 'และโอนรายได้ตามรอบ พร้อมแสดงทุกรายการที่หักให้ตรวจสอบได้',
         'stat1_value': 'T+2', 'stat1_label': 'รอบปิดยอดรายได้หลังให้บริการ',
         'stat2_value': 'ทุกรายการ', 'stat2_label': 'แสดงค่าธรรมเนียมและภาษีที่หักอย่างชัดเจน',
         'button_text': 'สมัครเป็นแพทย์ในเครือข่าย', 'button_link': '#register:solo_doctor',
         'image': '', 'image_alt': 'แพทย์ให้คำปรึกษาผ่านวิดีโอ', 'color1': '#BDE7F0', 'color2': '#2C7F98'},
        {'tab': 'ร้านยา', 'heading': 'รับใบสั่งยาจากแพทย์\nในพื้นที่ที่คุณให้บริการ',
         'desc': 'ระบบส่งใบสั่งยาให้ร้านที่เหมาะสมที่สุดตามระยะทาง สต็อก และประวัติการให้บริการ '
                 'เภสัชกรตรวจใบสั่งยาก่อนรับออเดอร์ และติดตามการจัดส่งได้ในระบบเดียว',
         'stat1_value': 'ตามโซน', 'stat1_label': 'รับออเดอร์จากผู้ป่วยในพื้นที่ที่กำหนด',
         'stat2_value': 'เภสัชกรตรวจก่อน', 'stat2_label': 'ทุกใบสั่งยาผ่านการตรวจสอบก่อนจ่ายยา',
         'button_text': 'สมัครเป็นร้านยาพาร์ทเนอร์', 'button_link': '#register:pharmacy',
         'image': '', 'image_alt': 'เภสัชกรในร้านยา', 'color1': '#CDEFD8', 'color2': '#2E9E62'},
    ],
    'steps': [
        {'title': 'เลือกแพทย์และเวลา', 'desc': 'ดูประวัติแพทย์ ค่าบริการ และเวลาว่าง แล้วจองนัดพร้อมชำระเงินออนไลน์'},
        {'title': 'ปรึกษาผ่านวิดีโอ', 'desc': 'แพทย์เห็นประวัติแพ้ยาและการรักษาเดิมของคุณ ช่วยให้การวินิจฉัยปลอดภัยยิ่งขึ้น'},
        {'title': 'รับยาถึงบ้าน', 'desc': 'ใบสั่งยาส่งถึงร้านยาใกล้บ้าน เภสัชกรตรวจสอบและจัดส่ง ติดตามสถานะได้ตลอด'},
    ],
    'standards': [
        {'title': 'HL7 FHIR R4', 'desc': 'มาตรฐานแลกเปลี่ยนข้อมูลสุขภาพ'},
        {'title': 'OpenMRS', 'desc': 'ระบบเวชระเบียนอิเล็กทรอนิกส์ (EMR)โอเพนซอร์ส'},
        {'title': 'ICD-10', 'desc': 'รหัสการวินิจฉัยโรคสากล'},
        {'title': 'PDPA', 'desc': 'ขอความยินยอมก่อนเก็บข้อมูลสุขภาพ'},
        {'title': 'ตรวจสอบใบอนุญาต', 'desc': 'แพทย์และร้านยาก่อนเปิดให้บริการ'},
    ],
    'faq': [
        {'q': 'ต้องเตรียมอะไรก่อนพบแพทย์ออนไลน์',
         'a': 'โทรศัพท์หรือคอมพิวเตอร์ที่มีกล้องและไมโครโฟน อินเทอร์เน็ตที่เสถียร รายละเอียดอาการ รายการยาที่ใช้อยู่ และประวัติการแพ้ยา'},
        {'q': 'ข้อมูลสุขภาพของฉันปลอดภัยไหม',
         'a': 'ระบบขอความยินยอมก่อนเก็บข้อมูลสุขภาพ เฉพาะแพทย์และผู้ให้บริการที่ดูแลคุณเท่านั้นที่เข้าถึงได้ '
              'ทุกการเข้าถึงถูกบันทึกไว้ตรวจสอบย้อนหลัง และคุณใช้สิทธิตาม PDPA ได้ เช่น ขอดู ขอแก้ไข หรือถอนความยินยอม'},
        {'q': 'ได้รับยาอย่างไร',
         'a': 'เมื่อแพทย์สั่งยา ใบสั่งยาอิเล็กทรอนิกส์จะส่งไปยังร้านยาที่มีเภสัชกรในพื้นที่ของคุณ '
              'เภสัชกรตรวจสอบก่อนจ่ายยา แล้วจัดส่งถึงที่อยู่ของคุณ'},
        {'q': 'ยกเลิกหรือเลื่อนนัดได้ไหม',
         'a': 'ยกเลิกล่วงหน้าอย่างน้อย 24 ชั่วโมงได้รับเงินคืนเต็มจำนวน และเลื่อนนัดได้สูงสุด 2 ครั้ง '
              'โดยต้องเลื่อนก่อนเวลานัดอย่างน้อย 2 ชั่วโมง'},
        {'q': 'แพทย์ คลินิก และร้านยาเข้าร่วมได้อย่างไร',
         'a': 'กดปุ่ม "ลงทะเบียน" แล้วเลือกประเภทของคุณ กรอกข้อมูลและแนบเอกสาร เช่น ใบอนุญาตประกอบวิชาชีพหรือใบอนุญาตให้ประกอบกิจการสถานพยาบาล (ส.พ. 7) '
              'ทีมงานจะตรวจสอบก่อนเปิดให้รับนัดหรือรับออเดอร์'},
        {'q': 'ใช้บริการกรณีฉุกเฉินได้ไหม',
         'a': 'ไม่ได้ หากมีอาการรุนแรง เช่น เจ็บแน่นหน้าอก หายใจลำบาก แขนขาอ่อนแรงเฉียบพลัน หรือหมดสติ '
              'ให้โทร 1669 หรือไปห้องฉุกเฉินที่ใกล้ที่สุดทันที'},
    ],
    'cta': {
        'title': 'พร้อมดูแลสุขภาพของคุณแล้ววันนี้',
        'subtitle': 'ลงทะเบียนฟรี แล้วเลือกพบแพทย์ในเวลาที่สะดวก',
        'primary_text': 'ลงทะเบียนผู้ป่วย', 'primary_link': '#register:patient',
        'secondary_text': 'สำหรับคลินิกและแพทย์', 'secondary_link': '#partners:0',
        'emergency_title': '⚠ ไม่ใช่บริการฉุกเฉิน',
        'emergency_text': 'หากมีอาการรุนแรง เช่น เจ็บแน่นหน้าอกเฉียบพลัน หายใจไม่ออก แขนขาอ่อนแรง หรือได้รับอุบัติเหตุรุนแรง '
                          'โปรดโทร 1669 หรือไปห้องฉุกเฉินของโรงพยาบาลที่ใกล้ที่สุดทันที',
    },
    'video': {'enabled': False, 'title': 'รู้จัก Teleseven ใน 2 นาที', 'subtitle': '', 'youtube_url': '',
              'video': '', 'poster': ''},
    'news': [],
    'documents': [],
    'contact': {'company_name': '', 'address': '', 'phone': '', 'email': '', 'line_id': '',
                'hours': '', 'dpo_email': ''},
    'social': {'facebook': '', 'linkedin': '', 'line': '', 'whatsapp': '', 'x': '', 'youtube': '',
               'instagram': '', 'tiktok': '', 'show_floating': True},
    'registration': [
        {'code': 'patient', 'label': 'ผู้ป่วย / ผู้รับบริการ', 'desc': 'จองนัด ปรึกษาแพทย์ และรับยาถึงบ้าน',
         'icon': 'user', 'target': 'patient', 'license_label': '', 'enabled': True},
        {'code': 'solo_doctor', 'label': 'แพทย์อิสระ', 'desc': 'เปิดคลินิกออนไลน์ของตัวเอง ตั้งราคาและเวลาทำงานเอง',
         'icon': 'doctor', 'target': 'partner', 'license_label': 'เลขที่ใบอนุญาตประกอบวิชาชีพเวชกรรม (ว.)',
         'enabled': True},
        {'code': 'clinic', 'label': 'แพทย์คลินิก / โรงพยาบาล', 'desc': 'เปิดบริการออนไลน์ให้แพทย์ทุกคนในสถานพยาบาล',
         'icon': 'hospital', 'target': 'partner', 'license_label': 'เลขที่ใบอนุญาตประกอบกิจการสถานพยาบาล',
         'enabled': True},
        {'code': 'caregiver', 'label': 'ศูนย์ดูแลผู้ป่วย (Caregiver Center)',
         'desc': 'ดูแลผู้สูงอายุและผู้ป่วยที่บ้าน ร่วมกับแพทย์บนแพลตฟอร์ม', 'icon': 'heart', 'target': 'partner',
         'license_label': 'เลขที่ใบอนุญาตประกอบกิจการ', 'enabled': True},
        {'code': 'pharmacy', 'label': 'ร้านยา', 'desc': 'รับใบสั่งยาออนไลน์และจัดส่งยาในพื้นที่',
         'icon': 'pharmacy', 'target': 'partner', 'license_label': 'เลขที่ใบอนุญาตขายยาแผนปัจจุบัน (ข.ย. 1) (ข.ย.)', 'enabled': True},
        {'code': 'insurer', 'label': 'บริษัทประกันสุขภาพ', 'desc': 'เชื่อมสิทธิ์ประกันและการเคลมค่าบริการ',
         'icon': 'shield', 'target': 'partner', 'license_label': 'เลขทะเบียนนิติบุคคล / ใบอนุญาต คปภ.',
         'enabled': True},
        {'code': 'sso', 'label': 'กองทุนประกันสังคม', 'desc': 'ความร่วมมือดูแลผู้ประกันตนผ่านระบบออนไลน์',
         'icon': 'building', 'target': 'partner', 'license_label': 'หน่วยงาน / สำนักงานเขต', 'enabled': True},
        {'code': 'nhso', 'label': 'สปสช.', 'desc': 'ความร่วมมือบริการตามสิทธิหลักประกันสุขภาพแห่งชาติ',
         'icon': 'landmark', 'target': 'partner', 'license_label': 'หน่วยงาน / สำนักงานเขต', 'enabled': True},
        {'code': 'ambulance', 'label': 'รถพยาบาล (รับ-ส่งผู้ป่วย)',
         'desc': 'รับส่งผู้ป่วยไปตรวจต่อที่โรงพยาบาลหลังปรึกษาแพทย์ (ไม่ใช่บริการฉุกเฉิน)', 'icon': 'truck',
         'target': 'partner', 'license_label': 'เลขทะเบียนนิติบุคคล / ใบอนุญาตประกอบกิจการ', 'enabled': True},
        {'code': 'logistics', 'label': 'บริษัทขนส่งยา',
         'desc': 'เช่น ไปรษณีย์ไทย Flash Express ร่วมจัดส่งยาถึงบ้านผู้ป่วย', 'icon': 'package',
         'target': 'partner', 'license_label': 'เลขทะเบียนนิติบุคคล', 'enabled': True},
    ],
    'footer': {
        'about': 'แพลตฟอร์มการแพทย์ทางไกลสำหรับผู้ป่วย คลินิก แพทย์ และร้านยา',
        'copyright': '© {year} Teleseven. สงวนลิขสิทธิ์',
        'emergency_note': 'กรณีฉุกเฉินโทร 1669',
    },
    'legal': {
        'updated': '', 'privacy_title': 'นโยบายความเป็นส่วนตัว', 'privacy_body': PRIVACY_DEFAULT,
        'terms_title': 'ข้อกำหนดการใช้บริการ', 'terms_body': TERMS_DEFAULT,
    },
}

# =============================================================================
# 6. โครงสร้างฟอร์มหลังบ้าน
# =============================================================================
LINK_HELP = ('#care #how #standards #faq #contact = เลื่อนไปยังส่วนนั้น · #partners:0 / :1 / :2 = เปิดแท็บพาร์ทเนอร์ '
             '· #login = หน้าต่างเข้าสู่ระบบ · #register = เลือกประเภทลงทะเบียน · #register:clinic = เปิดฟอร์มประเภทนั้นทันที '
             '· หรือใส่ https://...')
COLOR_HELP = 'สีพื้นเมื่อไม่มีรูป รูปแบบ #RRGGBB เช่น #CFC6FF'

def F(key, label, type='text', **kw):
    return {'key': key, 'label': label, 'type': type, **kw}

ICON_FIELD = F('icon', 'ไอคอน', 'select', options=ICON_OPTIONS)

SCHEMA = [
    {'key': 'general', 'title': 'ข้อมูลทั่วไปและ SEO', 'icon': 'fa-gear', 'kind': 'object', 'fields': [
        F('site_name', 'ชื่อเว็บไซต์'), F('logo_part1', 'โลโก้ ส่วนแรก (สีเข้ม)'), F('logo_part2', 'โลโก้ ส่วนหลัง (สีม่วง)'),
        F('logo_sub', 'คำใต้โลโก้'), F('logo', 'โลโก้แบบรูปภาพ (ถ้าใส่ จะใช้แทนตัวอักษร)', 'image'),
        F('page_title', 'ชื่อหน้าเว็บ (แท็บเบราว์เซอร์และ Google)'),
        F('meta_description', 'คำอธิบายเว็บไซต์สำหรับ Google', 'textarea'),
        F('og_title', 'หัวข้อเมื่อแชร์ลิงก์ (Facebook / LINE)'), F('og_description', 'คำอธิบายเมื่อแชร์ลิงก์', 'textarea'),
        F('og_image', 'รูปเมื่อแชร์ลิงก์ (แนะนำ 1200×630)', 'image'),
        F('canonical_url', 'ที่อยู่หลักของเว็บไซต์'), F('favicon', 'ไอคอนบนแท็บเบราว์เซอร์', 'image')]},
        {'key': 'reg_status', 'title': 'เปิด-ปิดการลงทะเบียน', 'icon': 'fa-user-lock', 'kind': 'object', 'fields': [
        F('open', 'เปิดให้ลงทะเบียน (ติ๊กออก = ปิดรับลงทะเบียนชั่วคราว)', 'checkbox'),
        F('message', 'ข้อความที่แสดงเมื่อปิดรับลงทะเบียน')]},
    {'key': 'announcement', 'title': 'แถบประกาศด้านบน', 'icon': 'fa-bullhorn', 'kind': 'object', 'fields': [
        F('enabled', 'แสดงแถบประกาศ', 'checkbox'), F('text', 'ข้อความประกาศ'), F('link', 'ลิงก์ (ถ้ามี)', help=LINK_HELP)]},
    {'key': 'nav', 'title': 'เมนูด้านบน', 'icon': 'fa-bars', 'kind': 'list', 'fields': [
        F('label', 'ชื่อเมนู'), F('href', 'ลิงก์', help=LINK_HELP)]},
    {'key': 'hero', 'title': 'ส่วนหัว (Hero)', 'icon': 'fa-image', 'kind': 'object', 'fields': [
        F('badge', 'ป้ายข้อความเล็ก'), F('title', 'หัวข้อหลัก'), F('subtitle', 'คำอธิบาย', 'textarea'),
        F('primary_text', 'ปุ่มหลัก: ข้อความ'), F('primary_link', 'ปุ่มหลัก: ลิงก์', help=LINK_HELP),
        F('secondary_text', 'ปุ่มรอง: ข้อความ'), F('secondary_link', 'ปุ่มรอง: ลิงก์', help=LINK_HELP),
        F('note', 'ข้อความใต้ปุ่ม'), F('background', 'ภาพพื้นหลัง (แนะนำ 1920×900)', 'image')]},
    {'key': 'sections', 'title': 'หัวข้อแต่ละส่วน', 'icon': 'fa-heading', 'kind': 'object', 'fields': [
        F('services_title', 'บริการ: หัวข้อ'), F('services_subtitle', 'บริการ: คำอธิบาย', 'textarea'),
        F('services_button_text', 'บริการ: ข้อความปุ่ม'), F('services_button_link', 'บริการ: ลิงก์ปุ่ม', help=LINK_HELP),
        F('partners_title', 'พาร์ทเนอร์: หัวข้อ (ขึ้นบรรทัดใหม่ได้)', 'textarea'),
        F('partners_subtitle', 'พาร์ทเนอร์: คำอธิบาย', 'textarea'),
        F('steps_title', 'ขั้นตอน: หัวข้อ'), F('steps_subtitle', 'ขั้นตอน: คำอธิบาย', 'textarea'),
        F('standards_title', 'มาตรฐาน: หัวข้อ'), F('standards_subtitle', 'มาตรฐาน: คำอธิบาย', 'textarea'),
        F('standards_fineprint', 'มาตรฐาน: หมายเหตุตัวเล็ก', 'textarea'),
        F('faq_title', 'คำถามที่พบบ่อย: หัวข้อ'), F('faq_subtitle', 'คำถามที่พบบ่อย: คำอธิบาย'),
        F('news_title', 'ข่าวสาร: หัวข้อ'), F('show_news', 'แสดงส่วนข่าวสาร (เมื่อมีข่าว)', 'checkbox'),
        F('docs_title', 'เอกสาร: หัวข้อ'), F('show_docs', 'แสดงส่วนเอกสารดาวน์โหลด (เมื่อมีเอกสาร)', 'checkbox')]},
    {'key': 'services', 'title': 'บริการ (การ์ด)', 'icon': 'fa-grip', 'kind': 'list', 'fields': [
        ICON_FIELD, F('title', 'ชื่อบริการ'), F('desc', 'คำอธิบาย', 'textarea'),
        F('link_text', 'ลิงก์ 1: ข้อความ'), F('link', 'ลิงก์ 1: ปลายทาง', help=LINK_HELP),
        F('link2_text', 'ลิงก์ 2: ข้อความ (ถ้ามี)'), F('link2', 'ลิงก์ 2: ปลายทาง', help=LINK_HELP),
        F('image', 'รูปภาพ (แนะนำ 800×520)', 'image'),
        F('color1', 'สีไล่ระดับ 1', help=COLOR_HELP), F('color2', 'สีไล่ระดับ 2', help=COLOR_HELP)]},
    {'key': 'partners', 'title': 'พาร์ทเนอร์ (แท็บ)', 'icon': 'fa-handshake', 'kind': 'list', 'fields': [
        F('tab', 'ชื่อแท็บ'), F('heading', 'หัวข้อ (ขึ้นบรรทัดใหม่ได้)', 'textarea'), F('desc', 'คำอธิบาย', 'textarea'),
        F('stat1_value', 'จุดเด่น 1: ตัวเลข/คำ'), F('stat1_label', 'จุดเด่น 1: คำอธิบาย'),
        F('stat2_value', 'จุดเด่น 2: ตัวเลข/คำ'), F('stat2_label', 'จุดเด่น 2: คำอธิบาย'),
        F('button_text', 'ข้อความปุ่ม'), F('button_link', 'ลิงก์ปุ่ม', help=LINK_HELP),
        F('image', 'รูปภาพ (แนะนำ 900×700)', 'image'), F('image_alt', 'คำอธิบายรูป (สำหรับผู้พิการทางสายตา)'),
        F('color1', 'สีไล่ระดับ 1', help=COLOR_HELP), F('color2', 'สีไล่ระดับ 2', help=COLOR_HELP)]},
    {'key': 'steps', 'title': 'ขั้นตอนการใช้งาน', 'icon': 'fa-list-ol', 'kind': 'list', 'fields': [
        F('title', 'หัวข้อ'), F('desc', 'คำอธิบาย', 'textarea')]},
    {'key': 'standards', 'title': 'มาตรฐานข้อมูลสุขภาพ', 'icon': 'fa-certificate', 'kind': 'list', 'fields': [
        F('title', 'ชื่อมาตรฐาน'), F('desc', 'คำอธิบายสั้น')]},
    {'key': 'faq', 'title': 'คำถามที่พบบ่อย', 'icon': 'fa-circle-question', 'kind': 'list', 'fields': [
        F('q', 'คำถาม'), F('a', 'คำตอบ', 'textarea', rows=4)]},
    {'key': 'cta', 'title': 'แถบชวนสมัคร และคำเตือนฉุกเฉิน', 'icon': 'fa-flag', 'kind': 'object', 'fields': [
        F('title', 'หัวข้อ'), F('subtitle', 'คำอธิบาย'),
        F('primary_text', 'ปุ่มหลัก: ข้อความ'), F('primary_link', 'ปุ่มหลัก: ลิงก์', help=LINK_HELP),
        F('secondary_text', 'ปุ่มรอง: ข้อความ'), F('secondary_link', 'ปุ่มรอง: ลิงก์', help=LINK_HELP),
        F('emergency_title', 'คำเตือนฉุกเฉิน: หัวข้อ'), F('emergency_text', 'คำเตือนฉุกเฉิน: ข้อความ', 'textarea')]},
    {'key': 'video', 'title': 'วิดีโอแนะนำ', 'icon': 'fa-film', 'kind': 'object', 'fields': [
        F('enabled', 'แสดงส่วนวิดีโอ', 'checkbox'), F('title', 'หัวข้อ'), F('subtitle', 'คำอธิบาย', 'textarea'),
        F('youtube_url', 'ลิงก์ YouTube (แนะนำ)', help='เช่น https://youtu.be/xxxxxxxxxxx ถ้าใส่ จะใช้แทนไฟล์วิดีโอ'),
        F('video', 'หรืออัปโหลดไฟล์วิดีโอ (MP4/WebM ไม่เกิน 30 MB)', 'video'), F('poster', 'ภาพปกวิดีโอ', 'image')]},
    {'key': 'news', 'title': 'ข่าวสารและประกาศ', 'icon': 'fa-newspaper', 'kind': 'list', 'fields': [
        F('date', 'วันที่ (เช่น 15 ม.ค. 2568)'), F('title', 'หัวข้อข่าว'), F('body', 'เนื้อหา', 'textarea', rows=5),
        F('image', 'รูปประกอบ', 'image'), F('link_text', 'ข้อความลิงก์อ่านต่อ'), F('link', 'ลิงก์อ่านต่อ')]},
    {'key': 'documents', 'title': 'เอกสารดาวน์โหลด', 'icon': 'fa-file-arrow-down', 'kind': 'list', 'fields': [
        F('title', 'ชื่อเอกสาร'), F('desc', 'คำอธิบายสั้น'), F('file', 'ไฟล์ (PDF, Word, Excel, PowerPoint)', 'file')]},
    {'key': 'contact', 'title': 'ข้อมูลบริษัทและติดต่อ', 'icon': 'fa-address-book', 'kind': 'object', 'fields': [
        F('company_name', 'ชื่อนิติบุคคลผู้ให้บริการ'), F('address', 'ที่อยู่สำนักงาน', 'textarea'),
        F('phone', 'เบอร์โทร'), F('email', 'อีเมลติดต่อ'), F('line_id', 'LINE ID (เช่น @teleseven)'),
        F('hours', 'เวลาทำการ'), F('dpo_email', 'อีเมลเจ้าหน้าที่คุ้มครองข้อมูล (DPO)')]},
    {'key': 'social', 'title': 'โซเชียลมีเดีย', 'icon': 'fa-share-nodes', 'kind': 'object', 'fields': [
        F('facebook', 'Facebook (ลิงก์เพจ)'), F('linkedin', 'LinkedIn (ลิงก์หน้าบริษัท)'),
        F('line', 'LINE Official Account', help='ใส่ @ไอดี เช่น @teleseven หรือลิงก์ https://lin.ee/...'),
        F('whatsapp', 'WhatsApp', help='ใส่เบอร์ เช่น 0812345678 หรือลิงก์ https://wa.me/...'),
        F('x', 'X (Twitter)'), F('youtube', 'YouTube'), F('instagram', 'Instagram'), F('tiktok', 'TikTok'),
        F('show_floating', 'แสดงปุ่มแชท LINE / WhatsApp ลอยที่มุมขวาล่าง', 'checkbox')]},
    {'key': 'registration', 'title': 'ประเภทการลงทะเบียน', 'icon': 'fa-user-plus', 'kind': 'list', 'fields': [
        F('code', 'รหัส (a-z, 0-9, _ ห้ามซ้ำ)', help='ใช้ในลิงก์ เช่น #register:clinic'),
        F('label', 'ชื่อที่แสดง'), F('desc', 'คำอธิบายสั้น'), ICON_FIELD,
        F('target', 'เมื่อเลือกแล้ว', 'select', options=[
            ('patient', 'ผู้ป่วย: สมัครบัญชีและเข้าใช้ได้ทันที'),
            ('partner', 'พาร์ทเนอร์: ส่งใบสมัครให้ทีมงานตรวจสอบ')]),
        F('license_label', 'ชื่อช่องเลขใบอนุญาต (สำหรับพาร์ทเนอร์)'), F('enabled', 'เปิดให้เลือก', 'checkbox')]},
    {'key': 'footer', 'title': 'ส่วนท้ายเว็บ', 'icon': 'fa-table-columns', 'kind': 'object', 'fields': [
        F('about', 'ข้อความแนะนำสั้น', 'textarea'), F('copyright', 'ข้อความลิขสิทธิ์', help='{year} = ปีปัจจุบัน'),
        F('emergency_note', 'ข้อความเตือนฉุกเฉินด้านล่างสุด')]},
    {'key': 'legal', 'title': 'นโยบายและข้อกำหนด', 'icon': 'fa-scale-balanced', 'kind': 'object', 'fields': [
        F('updated', 'ปรับปรุงล่าสุดเมื่อ (เช่น 1 ม.ค. 2568)'),
        F('privacy_title', 'นโยบายความเป็นส่วนตัว: หัวข้อ'),
        F('privacy_body', 'นโยบายความเป็นส่วนตัว: เนื้อหา', 'textarea', rows=18,
          help='{company} {email} {dpo_email} จะถูกแทนด้วยข้อมูลจากเมนู "ข้อมูลบริษัทและติดต่อ" · ควรให้นักกฎหมายตรวจก่อนใช้จริง'),
        F('terms_title', 'ข้อกำหนดการใช้บริการ: หัวข้อ'),
        F('terms_body', 'ข้อกำหนดการใช้บริการ: เนื้อหา', 'textarea', rows=18)]},
]
SCHEMA_BY_KEY = {s['key']: s for s in SCHEMA}
EXTRA_TABS = {'media': ('คลังสื่อ', 'fa-photo-film'), 'applications': ('ใบสมัครพาร์ทเนอร์', 'fa-inbox'),
              'account': ('บัญชีและระบบ', 'fa-user-shield')}

SOCIALS = [('facebook', 'fa-facebook-f', 'Facebook'), ('linkedin', 'fa-linkedin-in', 'LinkedIn'),
           ('line', 'fa-line', 'LINE'), ('whatsapp', 'fa-whatsapp', 'WhatsApp'), ('x', 'fa-x-twitter', 'X'),
           ('youtube', 'fa-youtube', 'YouTube'), ('instagram', 'fa-instagram', 'Instagram'),
           ('tiktok', 'fa-tiktok', 'TikTok')]

# =============================================================================
# 7. จัดการเนื้อหาและไฟล์
# =============================================================================
def deep_merge(base, saved):
    result = copy.deepcopy(base)
    if not isinstance(saved, dict):
        return result
    for k, v in saved.items():
        if isinstance(result.get(k), dict) and isinstance(v, dict):
            result[k] = deep_merge(result[k], v)
        else:
            result[k] = v
    return result

def get_content() -> dict:
    saved = {}
    try:
        with engine.connect() as c:
            row = c.execute(select(site_settings.c.value).where(site_settings.c.key == 'content')).first()
        if row and row[0]:
            saved = json.loads(row[0])
    except (SQLAlchemyError, ValueError):
        saved = {}
    return deep_merge(DEFAULT_CONTENT, saved)

def save_content(content: dict, actor_name: str) -> None:
    payload = json.dumps(content, ensure_ascii=False)
    with engine.begin() as c:
        res = c.execute(site_settings.update().where(site_settings.c.key == 'content')
                        .values(value=payload, updated_at=utcnow(), updated_by=actor_name))
        if res.rowcount == 0:
            c.execute(site_settings.insert().values(key='content', value=payload, updated_at=utcnow(),
                                                    updated_by=actor_name))

def _bad_signature(ext: str, data: bytes) -> bool:
    if ext == '.png':
        return not data.startswith(b'\x89PNG')
    if ext in ('.jpg', '.jpeg'):
        return not data.startswith(b'\xff\xd8\xff')
    if ext == '.gif':
        return not data.startswith(b'GIF8')
    if ext == '.webp':
        return not (data[:4] == b'RIFF' and data[8:12] == b'WEBP')
    if ext == '.pdf':
        return not data.startswith(b'%PDF')
    return False

def store_media(fs, kind: str | None = None, private: bool = False,
                actor_name: str = '') -> tuple[str | None, str | None]:
    name = os.path.basename(fs.filename or 'file')[:200]
    ext = os.path.splitext(name)[1].lower()
    if private:
        k = 'private'
        if ext not in PRIVATE_EXTS:
            return None, 'รองรับเฉพาะไฟล์ PDF, JPG และ PNG'
    else:
        k = next((kk for kk, exts in EXTS.items() if ext in exts), None)
        if k is None:
            return None, f'ไม่รองรับไฟล์ {ext or "ที่ไม่มีนามสกุล"}'
        if kind and k != kind:
            return None, f'ช่องนี้ต้องเป็นไฟล์ประเภท{KIND_LABEL[kind]}'
    data = fs.read(LIMITS[k] + 1)
    if not data:
        return None, 'ไฟล์ว่างเปล่า'
    if len(data) > LIMITS[k]:
        return None, f'ไฟล์ใหญ่เกิน {LIMITS[k] // MB} MB'
    if _bad_signature(ext, data):
        return None, 'เนื้อไฟล์ไม่ตรงกับนามสกุลไฟล์'
    mime = MIME.get(ext) or mimetypes.guess_type(name)[0] or 'application/octet-stream'
    mid = new_id()
    with engine.begin() as c:
        c.execute(site_media.insert().values(id=mid, kind=k, filename=name, mime=mime, size=len(data),
                                             title=os.path.splitext(name)[0][:255], data=data,
                                             created_at=utcnow(), created_by=actor_name[:64]))
    return mid, None

def media_list() -> list[dict]:
    with engine.connect() as c:
        rows = c.execute(select(site_media.c.id, site_media.c.kind, site_media.c.filename, site_media.c.mime,
                                site_media.c.size, site_media.c.title, site_media.c.created_at)
                         .where(site_media.c.kind != 'private').order_by(site_media.c.created_at.desc())).all()
    return [dict(r._mapping) for r in rows]

def _kind_for(ftype: str) -> str | None:
    return {'image': 'image', 'video': 'video', 'file': 'doc'}.get(ftype)

def parse_field(f: dict, form, files, name: str, errors: list, actor_name: str):
    t = f.get('type', 'text')
    if t == 'checkbox':
        return name in form
    if t in ('image', 'video', 'file'):
        up = files.get('upload__' + name)
        if up and up.filename:
            mid, err = store_media(up, kind=_kind_for(t), actor_name=actor_name)
            if err:
                errors.append(f'{f["label"]}: {err}')
                return (form.get(name) or '').strip()
            return mid
        return (form.get(name) or '').strip()
    if t == 'select':
        value = form.get(name) or ''
        allowed = [v for v, _ in f.get('options', [])]
        return value if value in allowed else (allowed[0] if allowed else '')
    return (form.get(name) or '').strip()[:20000]

def parse_section(sec: dict, form, files, actor_name: str):
    errors: list[str] = []
    if sec['kind'] == 'object':
        return {f['key']: parse_field(f, form, files, f['key'], errors, actor_name) for f in sec['fields']}, errors
    try:
        count = int(form.get('_count') or 0)
    except ValueError:
        count = 0
    rows = []
    for i in range(count):
        if form.get(f'_delete__{i}'):
            continue
        item = {f['key']: parse_field(f, form, files, f'{f["key"]}__{i}', errors, actor_name) for f in sec['fields']}
        try:
            order = float(form.get(f'_order__{i}') or i + 1)
        except ValueError:
            order = i + 1
        rows.append((order, i, item))
    rows.sort(key=lambda r: (r[0], r[1]))
    items = [r[2] for r in rows]
    if form.get('_add'):
        items.append({f['key']: (True if f.get('type') == 'checkbox' else
                                 (f['options'][0][0] if f.get('type') == 'select' else ''))
                      for f in sec['fields']})
    if sec['key'] == 'registration':
        seen = set()
        for it in items:
            it['code'] = re.sub(r'[^a-z0-9_]', '', (it.get('code') or '').lower())
            if not it['code']:
                it['code'] = 'type_' + secrets.token_hex(2)
            if it['code'] in seen:
                errors.append(f'รหัส "{it["code"]}" ซ้ำกัน กรุณาแก้ให้ไม่ซ้ำ')
            seen.add(it['code'])
    return items, errors

# =============================================================================
# 8. ตัวช่วยแสดงผล
# =============================================================================
def media_url(mid: str | None) -> str:
    return f'/media/{mid}' if mid else ''

def safe_href(url: str | None) -> str:
    u = (url or '').strip()
    if not u:
        return '#'
    low = u.lower()
    if low.startswith(('http://', 'https://', 'mailto:', 'tel:', '#')) or (low.startswith('/') and not low.startswith('//')):
        return u
    if '.' in u and ' ' not in u and ':' not in u:
        return 'https://' + u
    return '#'

def css_color(value: str | None, default: str = '#CFC6FF') -> str:
    v = (value or '').strip()
    return v if re.fullmatch(r'#[0-9a-fA-F]{3,8}', v) else default

def youtube_id(url: str | None) -> str:
    m = re.search(r'(?:youtu\.be/|v=|/embed/|/shorts/|/live/)([A-Za-z0-9_-]{11})', url or '')
    return m.group(1) if m else ''

def nl2br(value) -> Markup:
    return Markup('<br>').join(escape(line) for line in str(value or '').split('\n'))

def th_time(dt) -> str:
    if not dt:
        return '-'
    if isinstance(dt, str):
        return dt
    return dt.replace(tzinfo=timezone.utc).astimezone(TZ_TH).strftime('%d/%m/%Y %H:%M')

def social_links(social: dict) -> list[dict]:
    out = []
    for key, icon, label in SOCIALS:
        v = (social.get(key) or '').strip()
        if not v:
            continue
        if v.lower().startswith(('http://', 'https://')):
            url = v
        elif key == 'whatsapp':
            digits = re.sub(r'\D', '', v)
            if digits.startswith('0'):
                digits = '66' + digits[1:]
            url = 'https://wa.me/' + digits if digits else ''
        elif key == 'line':
            url = ('https://line.me/R/ti/p/' + quote(v)) if v.startswith('@') else 'https://line.me/ti/p/~' + quote(v)
        else:
            url = safe_href(v)
        if url and url != '#':
            out.append({'key': key, 'icon': icon, 'label': label, 'url': url})
    return out

def fill_placeholders(body: str, contact: dict) -> str:
    return ((body or '')
            .replace('{company}', contact.get('company_name') or 'ผู้ให้บริการแพลตฟอร์ม Teleseven')
            .replace('{email}', contact.get('email') or '-')
            .replace('{dpo_email}', contact.get('dpo_email') or contact.get('email') or '-'))

def csrf_token() -> str:
    if '_csrf' not in session:
        session['_csrf'] = secrets.token_urlsafe(32)
    return session['_csrf']

app.jinja_env.globals.update(csrf_token=csrf_token, media_url=media_url, KIND_LABEL=KIND_LABEL,
                             APP_STATUS=APP_STATUS, EXTRA_TABS=EXTRA_TABS)
app.jinja_env.filters.update(safe_href=safe_href, css_color=css_color, youtube_id=youtube_id, nl2br=nl2br,
                             th_time=th_time, svg_icon=svg_icon)

def brand_logo(variant: str = 'color', height: int = 44, center: bool = False) -> Markup:
    name = 'teleseven-logo-white.svg' if variant == 'white' else 'teleseven-logo-light.svg'
    style = f'height:{int(height)}px;width:auto;display:block' + (';margin:0 auto' if center else '')
    return Markup(f'<img src="/static/brand/{name}" alt="Teleseven HEALTH" style="{style}">')


FAVICON_TAGS = Markup('<link rel="icon" type="image/svg+xml" href="/static/brand/favicon.svg">'
                      '<meta name="theme-color" content="#231158">')
app.jinja_env.globals.update(brand_logo=brand_logo, FAVICON_TAGS=FAVICON_TAGS)


@app.get('/favicon.ico')
def favicon_ico():
    return redirect('/static/brand/favicon.svg', 301)


@app.after_request
def _inject_favicon(resp):
    """ใส่ favicon ให้ทุกหน้า HTML ที่ยังไม่มี (หน้านโยบาย ข้อกำหนด หลังบ้าน)"""
    if resp.mimetype == 'text/html' and not resp.direct_passthrough:
        body = resp.get_data(as_text=True)
        if 'rel="icon"' not in body and '</head>' in body:
            resp.set_data(body.replace('</head>', str(FAVICON_TAGS) + '</head>', 1))
    return resp

# =============================================================================
# 9. ความปลอดภัย
# =============================================================================
_HITS: dict[tuple, list] = {}

def rate_limited(bucket: str, limit: int, window: int) -> bool:
    key = (bucket, request.remote_addr or '-')
    now = time.time()
    hits = [t for t in _HITS.get(key, []) if now - t < window]
    hits.append(now)
    _HITS[key] = hits
    return len(hits) > limit

@app.before_request
def _csrf_protect():
    if request.method != 'POST':
        return None
    token = request.headers.get('X-CSRF-Token') or request.form.get('_csrf') or ''
    expected = session.get('_csrf') or ''
    if not expected or not hmac.compare_digest(token, expected):
        if request.path.startswith('/api/'):
            return jsonify(ok=False, message='เซสชันหมดอายุ กรุณารีเฟรชหน้าเว็บแล้วลองใหม่'), 400
        flash('เซสชันหมดอายุ กรุณาลองใหม่อีกครั้ง', 'error')
        return redirect('/admin')
    return None

@app.after_request
def _security_headers(resp):
    resp.headers.setdefault('X-Frame-Options', 'DENY')
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    resp.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    return resp

@app.errorhandler(413)
def _too_large(_e):
    if request.path.startswith('/api/'):
        return jsonify(ok=False, message='ไฟล์ใหญ่เกินกำหนด (สูงสุด 10 MB)'), 413
    flash(f'ไฟล์ใหญ่เกินกำหนด (วิดีโอสูงสุด {LIMITS["video"] // MB} MB)', 'error')
    return redirect('/admin?tab=media')

def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get('admin_id'):
            return redirect('/admin')
        return fn(*args, **kwargs)
    return wrapper

def actor() -> str:
    return session.get('admin_user', '')

# =============================================================================
# 10. หน้าเว็บสาธารณะ
# =============================================================================
REG_CLOSED_MSG = 'กำลังปรับปรุงระบบ กรุณาลงทะเบียนภายหลัง'


def reg_status() -> tuple[bool, str]:
    rs = get_content().get('reg_status') or {}
    return bool(rs.get('open', True)), (rs.get('message') or '').strip() or REG_CLOSED_MSG


@app.get('/')
def landing():
    c = get_content()
    reg_open, reg_msg = reg_status()
    reg_types = [r for r in c.get('registration', []) if r.get('enabled')] if reg_open else []
    return render_template('landing.html', c=c, reg_types=reg_types, reg_open=reg_open, reg_msg=reg_msg,
                           socials=social_links(c.get('social', {})), app_url=APP_URL,
                           year=datetime.now(TZ_TH).year)
def _legal(kind: str):
    c = get_content()
    lg = c.get('legal', {})
    return render_template('legal.html', c=c, title=lg.get(f'{kind}_title', ''),
                           body=fill_placeholders(lg.get(f'{kind}_body', ''), c.get('contact', {})),
                           updated=lg.get('updated', ''), year=datetime.now(TZ_TH).year)

@app.get('/privacy')
def privacy():
    return _legal('privacy')

@app.get('/terms')
def terms():
    return _legal('terms')

@app.get('/privacy.html')
def privacy_old():
    return redirect('/privacy', 301)

@app.get('/terms.html')
def terms_old():
    return redirect('/terms', 301)

@app.get('/index.html')
def index_old():
    return redirect('/', 301)

@app.get('/login')
def login_shortcut():
    return redirect('/#login')

@app.get('/register')
def register_shortcut():
    return redirect('/#register')

@app.get('/healthz')
def healthz():
    return 'ok'

@app.get('/media/<mid>')
def media(mid: str):
    with engine.connect() as c:
        row = c.execute(select(site_media).where(site_media.c.id == mid)).first()
    if row is None or (row.kind == 'private' and not session.get('admin_id')):
        abort(404)
    data = bytes(row.data or b'')
    size = len(data)
    headers = {'Accept-Ranges': 'bytes', 'X-Content-Type-Options': 'nosniff',
               'Cache-Control': 'private, no-store' if row.kind == 'private' else 'public, max-age=86400'}
    if row.kind in ('doc', 'private'):
        headers['Content-Disposition'] = "attachment; filename*=UTF-8''" + quote(row.filename or 'file')
    rng = request.headers.get('Range', '')
    if rng.startswith('bytes=') and size:
        start_s, _, end_s = rng[6:].split(',')[0].partition('-')
        try:
            start = int(start_s) if start_s else max(size - int(end_s), 0)
            end = int(end_s) if (end_s and start_s) else size - 1
        except ValueError:
            start, end = 0, size - 1
        end = min(end, size - 1)
        if start > end:
            return Response(status=416, headers={'Content-Range': f'bytes */{size}'})
        headers['Content-Range'] = f'bytes {start}-{end}/{size}'
        return Response(data[start:end + 1], 206, mimetype=row.mime, headers=headers)
    return Response(data, mimetype=row.mime, headers=headers)

EMAIL_RE = re.compile(r'[^@\s]+@[^@\s]+\.[^@\s]+')

def valid_email(value: str) -> bool:
    return bool(EMAIL_RE.fullmatch(value or ''))

@app.post('/api/login')
def api_login():
    if rate_limited('login', 10, 300):
        return jsonify(ok=False, message='พยายามเข้าสู่ระบบบ่อยเกินไป กรุณารอ 5 นาที'), 429
    data = request.get_json(silent=True) or {}
    email = (data.get('username') or '').strip().lower()
    password = data.get('password') or ''
    if not email or not password:
        return jsonify(ok=False, message='กรุณากรอก User และ Password')
    try:
        with engine.connect() as c:
            row = c.execute(text('SELECT id, password_hash, status FROM users WHERE lower(email) = :e'),
                            {'e': email}).first()
    except SQLAlchemyError:
        return jsonify(ok=False, message='ระบบสมาชิกยังไม่พร้อมใช้งาน กรุณาลองใหม่ภายหลัง'), 503
    if row is None:
        return jsonify(ok=False, code='NOT_REGISTERED',
                       message='ไม่พบบัญชีนี้ในระบบ กรุณาลงทะเบียนก่อนเข้าใช้งาน')
    if row.status != 'ACTIVE':
        return jsonify(ok=False, message='บัญชีนี้ถูกระงับการใช้งาน กรุณาติดต่อเจ้าหน้าที่')
    if not verify_password(password, row.password_hash):
        return jsonify(ok=False, code='WRONG_PASSWORD', message='รหัสผ่านไม่ถูกต้อง')
    if not SSO_SECRET:
        return jsonify(ok=False, message='ระบบยังไม่ได้ตั้งค่า SSO_SECRET กรุณาติดต่อผู้ดูแลระบบ'), 503
    return jsonify(ok=True, redirect=f'{APP_URL}/portal?sso={make_sso_token(row.id)}')

@app.post('/api/register/patient')
def api_register_patient():
    is_open, closed_msg = reg_status()
    if not is_open:
        return jsonify(ok=False, code='REG_CLOSED', message=closed_msg), 403

    if rate_limited('register', 6, 600):
        return jsonify(ok=False, message='สมัครบ่อยเกินไป กรุณารอสักครู่'), 429
    d = request.get_json(silent=True) or {}
    name = (d.get('full_name') or '').strip()[:200]
    email = (d.get('email') or '').strip().lower()[:200]
    password = d.get('password') or ''
    if len(name) < 2:
        return jsonify(ok=False, message='กรุณากรอกชื่อ-นามสกุล')
    if not valid_email(email):
        return jsonify(ok=False, message='รูปแบบอีเมลไม่ถูกต้อง')
    if len(password) < 8:
        return jsonify(ok=False, message='รหัสผ่านต้องมีอย่างน้อย 8 ตัวอักษร')
    if not d.get('consent'):
        return jsonify(ok=False, message='กรุณายอมรับข้อกำหนดและนโยบายความเป็นส่วนตัว')
    uid, now = new_id(), utcnow()
    try:
        with engine.begin() as c:
            if c.execute(text('SELECT 1 FROM users WHERE lower(email) = :e'), {'e': email}).first():
                return jsonify(ok=False, code='EXISTS', message='อีเมลนี้ลงทะเบียนแล้ว กรุณาเข้าสู่ระบบ')
            plat = c.execute(text("SELECT id FROM tenants WHERE slug = 'platform'")).first()
            if plat is None:
                return jsonify(ok=False, message='ระบบสมาชิกยังไม่พร้อมใช้งาน กรุณาลองใหม่ภายหลัง'), 503
            c.execute(text('INSERT INTO users (id, created_at, email, full_name, password_hash, status) '
                           'VALUES (:id, :ca, :e, :n, :p, :s)'),
                      {'id': uid, 'ca': now, 'e': email, 'n': name, 'p': hash_password(password), 's': 'ACTIVE'})
            c.execute(text('INSERT INTO patients (id, created_at, user_id, tenant_id, address, lat, lng) '
                           'VALUES (:id, :ca, :u, :t, :a, :lat, :lng)'),
                      {'id': new_id(), 'ca': now, 'u': uid, 't': plat.id, 'a': 'กรุงเทพฯ', 'lat': 13.765,
                       'lng': 100.643})
            c.execute(text('INSERT INTO tenant_members (id, created_at, user_id, tenant_id, role_code, status) '
                           'VALUES (:id, :ca, :u, :t, :r, :s)'),
                      {'id': new_id(), 'ca': now, 'u': uid, 't': plat.id, 'r': 'PATIENT', 's': 'ACTIVE'})
            c.execute(text('INSERT INTO audit_logs (id, created_at, actor_id, tenant_id, action, entity_type, '
                           'entity_id, detail) VALUES (:id, :ca, :a, :t, :ac, :et, :ei, :d)'),
                      {'id': new_id(), 'ca': now, 'a': uid, 't': plat.id, 'ac': 'REGISTER_PATIENT_WEB',
                       'et': 'user', 'ei': uid, 'd': 'สมัครผ่านหน้าเว็บไซต์'})
    except IntegrityError:
        return jsonify(ok=False, code='EXISTS', message='อีเมลนี้ลงทะเบียนแล้ว กรุณาเข้าสู่ระบบ')
    except SQLAlchemyError:
        return jsonify(ok=False, message='ระบบสมาชิกยังไม่พร้อมใช้งาน กรุณาลองใหม่ภายหลัง'), 503
    if SSO_SECRET:
        return jsonify(ok=True, message='ลงทะเบียนผู้ป่วยสำเร็จ กำลังพาเข้าสู่ระบบ...',
                       redirect=f'{APP_URL}/portal?sso={make_sso_token(uid)}')
    return jsonify(ok=True, message='ลงทะเบียนผู้ป่วยสำเร็จ กรุณาเข้าสู่ระบบ')

@app.post('/api/register/partner')
def api_register_partner():
    is_open, closed_msg = reg_status()
    if not is_open:
        return jsonify(ok=False, code='REG_CLOSED', message=closed_msg), 403

    if rate_limited('partner', 5, 600):
        return jsonify(ok=False, message='ส่งใบสมัครบ่อยเกินไป กรุณารอสักครู่'), 429
    f = request.form
    content = get_content()
    types = {r['code']: r for r in content.get('registration', [])
             if r.get('enabled') and r.get('target') == 'partner'}
    reg_type = f.get('reg_type') or ''
    if reg_type not in types:
        return jsonify(ok=False, message='กรุณาเลือกประเภทการลงทะเบียน')
    org = (f.get('org_name') or '').strip()[:255]
    contact = (f.get('contact_name') or '').strip()[:255]
    phone = (f.get('phone') or '').strip()[:32]
    email = (f.get('email') or '').strip().lower()[:255]
    if not org or not contact:
        return jsonify(ok=False, message='กรุณากรอกชื่อหน่วยงานและชื่อผู้ติดต่อ')
    if len(re.sub(r'\D', '', phone)) not in (9, 10):
        return jsonify(ok=False, message='กรุณากรอกเบอร์โทร 9–10 หลัก')
    if not valid_email(email):
        return jsonify(ok=False, message='รูปแบบอีเมลไม่ถูกต้อง')
    if not f.get('consent'):
        return jsonify(ok=False, message='กรุณายอมรับนโยบายความเป็นส่วนตัว')
    doc_id = None
    doc = request.files.get('document')
    if doc and doc.filename:
        doc_id, err = store_media(doc, private=True, actor_name='public')
        if err:
            return jsonify(ok=False, message='เอกสารแนบ: ' + err)
    try:
        with engine.begin() as c:
            aid = new_id()
            c.execute(partner_applications.insert().values(
                id=aid, created_at=utcnow(), reg_type=reg_type, org_name=org, contact_name=contact, phone=phone,
                email=email, license_no=(f.get('license_no') or '').strip()[:128],
                province=(f.get('province') or '').strip()[:128], message=(f.get('message') or '').strip()[:3000],
                document_id=doc_id, status='NEW'))
            audit(c, 'public', 'PARTNER_APPLY', f'{reg_type}: {org}')
    except SQLAlchemyError:
        return jsonify(ok=False, message='บันทึกใบสมัครไม่สำเร็จ กรุณาลองใหม่'), 503
    return jsonify(ok=True, message=f'ได้รับใบสมัคร "{types[reg_type]["label"]}" ของ {org} แล้ว '
                                    'ทีมงานจะติดต่อกลับภายใน 2 วันทำการ')

# =============================================================================
# 11. หลังบ้าน /admin
# =============================================================================
def admin_exists() -> bool:
    try:
        with engine.connect() as c:
            return bool(c.execute(select(func.count()).select_from(site_admins)).scalar_one())
    except SQLAlchemyError:
        return False

@app.get('/admin')
def admin_home():
    if not session.get('admin_id'):
        return render_template('admin.html', mode='login', has_admin=admin_exists())
    tab = request.args.get('tab', 'general')
    if tab not in SCHEMA_BY_KEY and tab not in EXTRA_TABS:
        tab = 'general'
    content = get_content()
    status_filter = request.args.get('status', '')
    apps, admins = [], []
    with engine.connect() as c:
        new_count = c.execute(select(func.count()).select_from(partner_applications)
                              .where(partner_applications.c.status == 'NEW')).scalar_one()
        if tab == 'applications':
            q = select(partner_applications).order_by(partner_applications.c.created_at.desc())
            if status_filter in APP_STATUS:
                q = q.where(partner_applications.c.status == status_filter)
            apps = [dict(r._mapping) for r in c.execute(q).all()]
        if tab == 'account':
            admins = [dict(r._mapping) for r in c.execute(
                select(site_admins.c.id, site_admins.c.username, site_admins.c.created_at,
                       site_admins.c.last_login_at).order_by(site_admins.c.created_at)).all()]
    sec = SCHEMA_BY_KEY.get(tab)
    title = sec['title'] if sec else EXTRA_TABS[tab][0]
    return render_template(
        'admin.html', mode='panel', tab=tab, title=title, schema=SCHEMA, sec=sec,
        data=content.get(tab) if sec else None, media=media_list(), apps=apps, admins=admins,
        new_count=new_count, status_filter=status_filter,
        reg_labels={r.get('code'): r.get('label') for r in content.get('registration', [])},
        db_kind='SQLite (ข้อมูลหายเมื่อ deploy ใหม่)' if IS_SQLITE else 'PostgreSQL',
        app_url=APP_URL, sso_ready=bool(SSO_SECRET), me=actor())

@app.post('/admin/login')
def admin_login():
    if rate_limited('admin_login', 8, 900):
        flash('พยายามเข้าสู่ระบบบ่อยเกินไป กรุณารอ 15 นาที', 'error')
        return redirect('/admin')
    username = (request.form.get('username') or '').strip()
    password = request.form.get('password') or ''
    with engine.connect() as c:
        row = c.execute(select(site_admins).where(site_admins.c.username == username,
                                                  site_admins.c.active.is_(True))).first()
    if row is None or not verify_password(password, row.password_hash):
        flash('ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง', 'error')
        return redirect('/admin')
    session.clear()
    session.permanent = True
    session['admin_id'] = row.id
    session['admin_user'] = row.username
    with engine.begin() as c:
        c.execute(site_admins.update().where(site_admins.c.id == row.id).values(last_login_at=utcnow()))
        audit(c, row.username, 'ADMIN_LOGIN')
    return redirect('/admin')

@app.post('/admin/logout')
def admin_logout():
    session.clear()
    return redirect('/admin')

@app.post('/admin/save/<key>')
@admin_required
def admin_save(key: str):
    sec = SCHEMA_BY_KEY.get(key)
    if sec is None:
        abort(404)
    content = get_content()
    value, errors = parse_section(sec, request.form, request.files, actor())
    dup = [e for e in errors if 'ซ้ำกัน' in e]
    if dup:
        for e in dup:
            flash(e, 'error')
        return redirect(f'/admin?tab={key}')
    content[key] = value
    save_content(content, actor())
    with engine.begin() as c:
        audit(c, actor(), 'SAVE_SECTION', key)
    for e in errors:
        flash(e, 'error')
    flash('บันทึกแล้ว หน้าเว็บอัปเดตทันที' + (' (บางไฟล์อัปโหลดไม่สำเร็จ)' if errors else ''), 'ok')
    return redirect(f'/admin?tab={key}')

@app.post('/admin/media/upload')
@admin_required
def admin_media_upload():
    ok, fails = 0, []
    for fs in request.files.getlist('files'):
        if not fs or not fs.filename:
            continue
        mid, err = store_media(fs, actor_name=actor())
        if err:
            fails.append(f'{fs.filename}: {err}')
        else:
            ok += 1
    if ok:
        flash(f'อัปโหลดสำเร็จ {ok} ไฟล์', 'ok')
    for e in fails:
        flash(e, 'error')
    return redirect('/admin?tab=media')

@app.post('/admin/media/<mid>/delete')
@admin_required
def admin_media_delete(mid: str):
    if mid in json.dumps(get_content()):
        flash('ไฟล์นี้ยังถูกใช้อยู่บนหน้าเว็บ กรุณาเอาออกจากส่วนที่ใช้ก่อนแล้วจึงลบ', 'error')
        return redirect('/admin?tab=media')
    with engine.begin() as c:
        c.execute(site_media.delete().where(site_media.c.id == mid, site_media.c.kind != 'private'))
        audit(c, actor(), 'DELETE_MEDIA', mid)
    flash('ลบไฟล์แล้ว', 'ok')
    return redirect('/admin?tab=media')

@app.post('/admin/applications/<aid>')
@admin_required
def admin_application_update(aid: str):
    status = request.form.get('status') or ''
    if status not in APP_STATUS:
        abort(400)
    with engine.begin() as c:
        c.execute(partner_applications.update().where(partner_applications.c.id == aid).values(
            status=status, admin_note=(request.form.get('admin_note') or '').strip()[:3000],
            updated_at=utcnow(), updated_by=actor()))
        audit(c, actor(), 'APPLICATION_' + status, aid)
    flash('บันทึกสถานะใบสมัครแล้ว', 'ok')
    return redirect('/admin?tab=applications')

@app.post('/admin/account/password')
@admin_required
def admin_change_password():
    current = request.form.get('current') or ''
    new = request.form.get('new') or ''
    if len(new) < 10 or new != (request.form.get('confirm') or ''):
        flash('รหัสผ่านใหม่ต้องยาวอย่างน้อย 10 ตัวอักษร และพิมพ์ยืนยันให้ตรงกัน', 'error')
        return redirect('/admin?tab=account')
    with engine.begin() as c:
        row = c.execute(select(site_admins).where(site_admins.c.id == session['admin_id'])).first()
        if row is None or not verify_password(current, row.password_hash):
            flash('รหัสผ่านปัจจุบันไม่ถูกต้อง', 'error')
            return redirect('/admin?tab=account')
        c.execute(site_admins.update().where(site_admins.c.id == row.id).values(password_hash=hash_password(new)))
        audit(c, actor(), 'CHANGE_PASSWORD')
    flash('เปลี่ยนรหัสผ่านแล้ว', 'ok')
    return redirect('/admin?tab=account')

@app.post('/admin/account/add')
@admin_required
def admin_add_user():
    username = re.sub(r'[^A-Za-z0-9_.@-]', '', request.form.get('username') or '')[:64]
    password = request.form.get('password') or ''
    if len(username) < 3 or len(password) < 10:
        flash('ชื่อผู้ใช้อย่างน้อย 3 ตัว (a-z 0-9 _ . @ -) และรหัสผ่านอย่างน้อย 10 ตัวอักษร', 'error')
        return redirect('/admin?tab=account')
    try:
        with engine.begin() as c:
            c.execute(site_admins.insert().values(id=new_id(), username=username,
                                                  password_hash=hash_password(password), active=True,
                                                  created_at=utcnow()))
            audit(c, actor(), 'ADD_ADMIN', username)
    except IntegrityError:
        flash('ชื่อผู้ใช้นี้มีอยู่แล้ว', 'error')
        return redirect('/admin?tab=account')
    flash(f'เพิ่มผู้ดูแล {username} แล้ว', 'ok')
    return redirect('/admin?tab=account')

@app.post('/admin/account/<uid>/delete')
@admin_required
def admin_delete_user(uid: str):
    if uid == session.get('admin_id'):
        flash('ลบบัญชีของตัวเองไม่ได้', 'error')
        return redirect('/admin?tab=account')
    with engine.begin() as c:
        c.execute(site_admins.delete().where(site_admins.c.id == uid))
        audit(c, actor(), 'DELETE_ADMIN', uid)
    flash('ลบผู้ดูแลแล้ว', 'ok')
    return redirect('/admin?tab=account')

@app.get('/admin/export')
@admin_required
def admin_export():
    data = json.dumps(get_content(), ensure_ascii=False, indent=2)
    return Response(data, mimetype='application/json',
                    headers={'Content-Disposition': 'attachment; filename=teleseven-content.json'})

@app.post('/admin/import')
@admin_required
def admin_import():
    fs = request.files.get('file')
    try:
        data = json.loads((fs.read() if fs else b'').decode('utf-8'))
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, UnicodeDecodeError):
        flash('ไฟล์สำรองไม่ถูกต้อง', 'error')
        return redirect('/admin?tab=account')
    save_content(deep_merge(DEFAULT_CONTENT, data), actor())
    flash('นำเข้าเนื้อหาจากไฟล์สำรองแล้ว', 'ok')
    return redirect('/admin?tab=account')

# =============================================================================
# 12. เริ่มต้นระบบ
# =============================================================================
def init_db() -> None:
    for attempt in range(3):
        try:
            md.create_all(engine)
            break
        except SQLAlchemyError:
            if attempt == 2:
                raise
            time.sleep(1.5)
    try:
        with engine.begin() as c:
            row = c.execute(select(site_admins.c.id).where(site_admins.c.username == ADMIN_USERNAME)).first()
            total = c.execute(select(func.count()).select_from(site_admins)).scalar_one()
            if row and ADMIN_RESET and ADMIN_PASSWORD:
                c.execute(site_admins.update().where(site_admins.c.id == row.id)
                          .values(password_hash=hash_password(ADMIN_PASSWORD), active=True))
            elif total == 0 and ADMIN_PASSWORD:
                c.execute(site_admins.insert().values(id=new_id(), username=ADMIN_USERNAME,
                                                      password_hash=hash_password(ADMIN_PASSWORD), active=True,
                                                      created_at=utcnow()))
    except IntegrityError:
        pass

try:
    init_db()
except SQLAlchemyError as exc:
    print('WARNING: เตรียมฐานข้อมูลไม่สำเร็จ:', exc)

@app.route('/call')
@app.route('/call/')
def vdo_call_page():
    return send_from_directory(BASE_DIR / 'call', 'index.html')

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', '8000')), debug=not ON_RENDER)
