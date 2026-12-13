# =============================================================================
# website/server.py — เว็บไซต์ www.teleseven.org + หลังบ้าน /admin
#
#   /            หน้าเว็บ (ดีไซน์ตาม index.html ต้นฉบับ เนื้อหาทั้งหมดแก้ไขได้จากหลังบ้าน)
#   /privacy     นโยบายความเป็นส่วนตัว   /terms  ข้อกำหนดการใช้บริการ
#   /admin       หลังบ้าน: แก้ข้อความ อัปโหลดรูป วิดีโอ เอกสาร โซเชียลมีเดีย ประเภทการลงทะเบียน
#                และตรวจใบสมัครพาร์ทเนอร์
#   /api/login   ตรวจรหัสผ่านกับฐานข้อมูลเดียวกับระบบ Telemed แล้วพาเข้าแอปอัตโนมัติ (SSO)
#
# รันบนเครื่อง:  cd website && pip install -r requirements.txt && python server.py
# รันบน Render: gunicorn server:app --bind 0.0.0.0:$PORT --workers 2 --timeout 120
#
# Environment variables
#   DATABASE_URL     PostgreSQL ตัวเดียวกับ teleseven-app
#   SESSION_SECRET   ข้อความสุ่มยาว ๆ สำหรับ session ของเว็บนี้
#   SSO_SECRET       ข้อความสุ่มยาว ๆ ต้องตรงกับค่าใน teleseven-app
#   APP_URL          ที่อยู่ระบบ Telemed เช่น https://teleseven-app.onrender.com
#   ADMIN_USERNAME   ชื่อผู้ดูแลคนแรก (ค่าเริ่มต้น admin)
#   ADMIN_PASSWORD   รหัสผ่านผู้ดูแลคนแรก (ใช้ตอนสร้างครั้งแรกเท่านั้น)
#   ADMIN_RESET      1 = รีเซ็ตรหัสผ่านของ ADMIN_USERNAME เป็น ADMIN_PASSWORD (ใช้เมื่อลืมรหัส)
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
# 2. ไอคอนแบบเส้น (ชุดเดียวกับ index.html ต้นฉบับ)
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


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, _ROUNDS)
    return ':'.join(['pbkdf2_sha256', str(_ROUNDS), base64.b64encode(salt).decode(), base64.b64encode(dk).decode()])


def verify_password(password: str, stored: str | None) -> bool:
    stored = stored or ''
    sep = ':' if ':' in stored else '

---

## ไฟล์ 2: `website/templates/landing.html`

```html
<!DOCTYPE html>
<html lang="th">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ c.general.page_title }}</title>
<meta name="description" content="{{ c.general.meta_description }}">
{% if c.general.canonical_url %}<link rel="canonical" href="{{ c.general.canonical_url }}">{% endif %}
<meta property="og:type" content="website">
<meta property="og:url" content="{{ c.general.canonical_url or request.url_root }}">
<meta property="og:title" content="{{ c.general.og_title or c.general.page_title }}">
<meta property="og:description" content="{{ c.general.og_description or c.general.meta_description }}">
{% if c.general.og_image %}<meta property="og:image" content="{{ request.url_root.rstrip('/') }}{{ media_url(c.general.og_image) }}">{% endif %}
<meta name="theme-color" content="#4B2FD6">
<meta name="csrf-token" content="{{ csrf_token() }}">
{% if c.general.favicon %}<link rel="icon" href="{{ media_url(c.general.favicon) }}">
{% else %}<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='14' fill='%234B2FD6'/%3E%3Cpath d='M28 16h8v12h12v8H36v12h-8V36H16v-8h12z' fill='white'/%3E%3C/svg%3E">{% endif %}
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Thai:wght@400;500;600;700&family=Noto+Serif+Thai:wght@500;600;700&display=swap" rel="stylesheet">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.2/css/all.min.css">
<style>
:root{
  --ink:#1C1645; --brand:#4B2FD6; --brand-dark:#3A21B8; --brand-soft:#EEEAFE;
  --soft:#F3F2F8; --line:#E4E2EE; --muted:#5D5A72; --radius:14px;
  --serif:'Noto Serif Thai', Georgia, serif;
  --sans:'IBM Plex Sans Thai', system-ui, -apple-system, 'Segoe UI', sans-serif;
}
*{box-sizing:border-box;margin:0;padding:0}
html{scroll-behavior:smooth}
body{font-family:var(--sans);color:var(--ink);background:#fff;line-height:1.65;-webkit-font-smoothing:antialiased}
body.noscroll{overflow:hidden}
a{color:inherit;text-decoration:none}
ul{list-style:none}
.container{width:min(1120px,92%);margin:0 auto}
.skip{position:absolute;left:-999px;top:0}
.skip:focus{left:12px;top:12px;background:#fff;padding:8px 14px;border-radius:8px;z-index:100}

/* ---------- แถบประกาศ ---------- */
.annc{position:relative;z-index:60;background:var(--ink);color:#fff;text-align:center;font-size:.85rem;padding:8px 16px}
.annc a{text-decoration:underline}
body.has-annc .nav-wrap{top:50px}

/* ---------- เมนูด้านบน ---------- */
.nav-wrap{position:fixed;top:14px;left:0;right:0;z-index:50;display:flex;justify-content:center;pointer-events:none}
.nav{pointer-events:auto;width:min(1040px,94%);background:#fff;border-radius:12px;box-shadow:0 6px 24px rgba(28,22,69,.10);
  display:grid;grid-template-columns:1fr auto 1fr;align-items:center;padding:10px 18px;transition:box-shadow .2s}
.nav.scrolled{box-shadow:0 10px 30px rgba(28,22,69,.20)}
.nav-links{display:flex;gap:22px;font-size:.88rem;font-weight:500}
.nav-links a:hover{color:var(--brand)}
.logo{display:flex;flex-direction:column;align-items:center;line-height:1}
.logo b{font-family:var(--serif);font-size:1.4rem;font-weight:700;letter-spacing:.3px}
.logo b span{color:var(--brand)}
.logo small{font-size:.58rem;letter-spacing:3.5px;color:var(--brand);margin-top:4px;font-weight:600}
.logo img{max-height:40px}
.nav-actions{display:flex;justify-content:flex-end;align-items:center;gap:14px;font-size:.88rem;font-weight:500}
.nav-actions .signin:hover{color:var(--brand)}
.menu-btn{display:none;background:none;border:0;cursor:pointer;color:var(--ink);padding:4px}
.menu-btn svg{width:26px;height:26px}
.mobile-menu{display:none}

/* ---------- เมนูลงทะเบียน (dropdown) ---------- */
.dropdown{position:relative}
.drop-menu{display:none;position:absolute;right:0;top:calc(100% + 14px);width:380px;max-height:72vh;overflow:auto;background:#fff;
  border-radius:14px;box-shadow:0 20px 50px rgba(28,22,69,.25);padding:8px;border:1px solid var(--line);z-index:70}
.dropdown.open .drop-menu{display:block}
.drop-head{font-size:.75rem;color:var(--muted);padding:6px 12px 4px;letter-spacing:.5px;font-weight:600}
.reg-item{display:flex;gap:12px;align-items:flex-start;width:100%;text-align:left;background:#fff;border:0;padding:10px 12px;
  border-radius:10px;cursor:pointer;font-family:inherit;color:var(--ink)}
.reg-item:hover{background:var(--soft)}
.reg-ico{width:38px;height:38px;border-radius:10px;background:var(--brand-soft);display:grid;place-items:center;flex:none}
.reg-ico svg{width:20px;height:20px;stroke:var(--brand);fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.reg-item b{display:block;font-size:.9rem;font-weight:600;line-height:1.4}
.reg-item small{display:block;color:var(--muted);font-size:.78rem;line-height:1.45}
.dd-caret{width:12px;height:12px;stroke:currentColor;fill:none;stroke-width:2.5;transition:transform .2s}
.dropdown.open .dd-caret{transform:rotate(180deg)}

/* ---------- ปุ่ม ---------- */
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;border-radius:999px;font-weight:600;padding:11px 24px;
  font-size:.92rem;transition:all .15s;border:1.5px solid transparent;cursor:pointer;font-family:inherit;white-space:nowrap}
.btn-primary{background:var(--brand);color:#fff}
.btn-primary:hover{background:var(--brand-dark)}
.btn-light{background:#fff;color:var(--brand)}
.btn-light:hover{background:var(--brand-soft)}
.btn-ghost{border-color:rgba(255,255,255,.9);color:#fff}
.btn-ghost:hover{background:rgba(255,255,255,.15)}
.btn-outline{border-color:var(--brand);color:var(--brand);background:#fff}
.btn-outline:hover{background:var(--brand-soft)}
.btn-sm{padding:7px 16px;font-size:.82rem}
.btn-block{width:100%}
.btn:disabled{opacity:.6;cursor:wait}

/* ---------- Hero ---------- */
.hero{--hero-img:none;min-height:580px;display:flex;align-items:flex-end;justify-content:center;text-align:center;color:#fff;padding:160px 0 72px;
  background:
    linear-gradient(180deg,rgba(20,14,60,.10) 0%,rgba(20,14,60,.65) 100%),
    var(--hero-img) center/cover no-repeat,
    radial-gradient(circle at 18% 25%,rgba(140,115,255,.9) 0,transparent 45%),
    radial-gradient(circle at 85% 70%,rgba(80,200,220,.45) 0,transparent 40%),
    linear-gradient(135deg,#21175A,#4B2FD6)}
.eyebrow{display:inline-block;font-size:.75rem;font-weight:600;letter-spacing:2px;background:rgba(255,255,255,.16);
  padding:6px 14px;border-radius:999px;margin-bottom:18px}
.hero h1{font-family:var(--serif);font-weight:600;font-size:clamp(2rem,4.6vw,3.3rem);line-height:1.3;margin-bottom:14px}
.hero p{max-width:660px;margin:0 auto 28px;opacity:.93;font-size:1.05rem}
.hero-ctas{display:flex;gap:12px;justify-content:center;flex-wrap:wrap}
.hero-note{margin-top:20px;font-size:.82rem;opacity:.85}

/* ---------- ส่วนทั่วไป ---------- */
section{padding:76px 0}
.soft{background:var(--soft)}
.section-title{font-family:var(--serif);font-weight:600;font-size:clamp(1.5rem,3vw,2.15rem);text-align:center;line-height:1.4}
.section-sub{text-align:center;color:var(--muted);max-width:660px;margin:10px auto 44px}
.center{text-align:center;margin-top:44px}

/* ---------- การ์ดบริการ ---------- */
.grid-3{display:grid;grid-template-columns:repeat(3,1fr);gap:28px}
.card{background:#fff;border-radius:var(--radius);overflow:hidden;border:1px solid var(--line);display:flex;flex-direction:column;
  transition:transform .2s,box-shadow .2s}
.card:hover{transform:translateY(-4px);box-shadow:0 16px 32px rgba(28,22,69,.10)}
.card-media{height:172px;position:relative;background-size:cover;background-position:center}
.ico{position:absolute;left:18px;bottom:-24px;width:50px;height:50px;border-radius:13px;background:#fff;display:grid;place-items:center;
  box-shadow:0 6px 16px rgba(28,22,69,.15)}
.ico svg{width:24px;height:24px;stroke:var(--brand);fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.card-body{padding:36px 22px 24px;display:flex;flex-direction:column;gap:8px;flex:1}
.card h3{font-family:var(--serif);font-size:1.1rem;font-weight:600}
.card p{color:var(--muted);font-size:.9rem}
.links{margin-top:auto;display:flex;flex-direction:column;gap:4px;padding-top:8px}
.links a{color:var(--brand);font-size:.86rem;font-weight:600}
.links a:hover{text-decoration:underline}

/* ---------- แท็บพาร์ทเนอร์ ---------- */
.tabs{display:flex;justify-content:center;gap:30px;border-bottom:2px solid var(--ink);max-width:760px;margin:0 auto 40px;flex-wrap:wrap}
.tab{background:none;border:0;font-family:inherit;font-size:.84rem;font-weight:700;letter-spacing:.5px;padding:10px 4px;cursor:pointer;
  color:var(--muted);border-bottom:3px solid transparent;margin-bottom:-2px}
.tab[aria-selected="true"]{color:var(--brand);border-bottom-color:var(--brand)}
.panel{display:none;grid-template-columns:1.1fr .9fr;gap:44px;align-items:center;max-width:920px;margin:0 auto}
.panel.active{display:grid}
.panel h3{font-family:var(--serif);font-size:1.75rem;font-weight:600;line-height:1.4;margin-bottom:12px}
.panel p{color:var(--muted);margin-bottom:24px}
.facts{display:grid;grid-template-columns:1fr 1fr;gap:20px;margin-bottom:26px}
.fact b{display:block;color:var(--brand);font-size:1.45rem;font-weight:600;line-height:1.3}
.fact span{font-size:.85rem;color:var(--muted)}
.panel-media{height:340px;border-radius:var(--radius);background-size:cover;background-position:center}

/* ---------- ขั้นตอน ---------- */
.steps{display:grid;grid-template-columns:repeat(3,1fr);gap:28px}
.step{background:#fff;border:1px solid var(--line);border-radius:var(--radius);padding:30px 26px}
.step .n{width:42px;height:42px;border-radius:50%;background:var(--brand-soft);color:var(--brand);font-weight:700;display:grid;place-items:center;margin-bottom:16px}
.step h3{font-family:var(--serif);font-size:1.1rem;font-weight:600;margin-bottom:6px}
.step p{color:var(--muted);font-size:.92rem}

/* ---------- วิดีโอ ข่าว เอกสาร ---------- */
.video-box{max-width:880px;margin:0 auto;aspect-ratio:16/9;border-radius:18px;overflow:hidden;background:#000;box-shadow:0 20px 50px rgba(28,22,69,.2)}
.video-box iframe,.video-box video{width:100%;height:100%;border:0;display:block}
.news-img{height:180px;background-size:cover;background-position:center;background-color:var(--brand-soft)}
.news-date{font-size:.8rem;color:var(--brand);font-weight:600}
.docs{max-width:820px;margin:0 auto;display:grid;gap:12px}
.doc{display:flex;align-items:center;gap:16px;background:#fff;border:1px solid var(--line);border-radius:12px;padding:16px 18px}
.doc .ico-doc svg{width:26px;height:26px;stroke:var(--brand);fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.doc div{flex:1}
.doc small{color:var(--muted);display:block}

/* ---------- มาตรฐาน ---------- */
.trust{display:grid;grid-template-columns:repeat(5,1fr);gap:16px}
.badge{border:1px solid var(--line);border-radius:12px;padding:20px 14px;text-align:center;background:#fff}
.badge b{display:block;font-size:.98rem;margin-bottom:4px}
.badge span{font-size:.8rem;color:var(--muted)}
.fineprint{font-size:.78rem;color:var(--muted);text-align:center;margin-top:18px}

/* ---------- คำถามที่พบบ่อย ---------- */
.faq{max-width:820px;margin:0 auto}
.faq details{border-bottom:1px solid var(--line);padding:18px 4px}
.faq summary{cursor:pointer;font-weight:600;list-style:none;display:flex;justify-content:space-between;gap:16px}
.faq summary::-webkit-details-marker{display:none}
.faq summary::after{content:'+';color:var(--brand);font-size:1.4rem;line-height:1}
.faq details[open] summary::after{content:'–'}
.faq p{color:var(--muted);margin-top:10px;font-size:.93rem}

/* ---------- CTA และคำเตือน ---------- */
.cta-band{background:linear-gradient(135deg,#21175A,#4B2FD6);color:#fff;border-radius:20px;padding:52px 32px;text-align:center}
.cta-band h2{font-family:var(--serif);font-weight:600;font-size:clamp(1.4rem,3vw,2.05rem);margin-bottom:10px;line-height:1.4}
.cta-band p{opacity:.9;margin-bottom:24px}
.emergency{background:#FFF4E5;border:1px solid #F7C98B;color:#7A4100;border-radius:12px;padding:16px 20px;font-size:.92rem;
  display:flex;gap:12px;align-items:flex-start;margin-top:36px}
.emergency strong{white-space:nowrap}

/* ---------- Footer ---------- */
footer{background:#16113A;color:#CFCBE6;padding:60px 0 28px;font-size:.88rem}
.foot-grid{display:grid;grid-template-columns:1.5fr 1fr 1fr 1fr;gap:32px;margin-bottom:40px}
footer .logo{align-items:flex-start;margin-bottom:14px}
footer .logo b{color:#fff}
footer h4{color:#fff;font-size:.92rem;margin-bottom:14px}
footer li{margin-bottom:9px}
footer a:hover{color:#fff}
.socials{display:flex;gap:10px;flex-wrap:wrap;margin-top:18px}
.soc{width:38px;height:38px;border-radius:50%;display:grid;place-items:center;background:rgba(255,255,255,.09);color:#fff;font-size:16px;transition:.2s}
.soc:hover{transform:translateY(-2px)}
.soc-facebook:hover{background:#1877f2}.soc-linkedin:hover{background:#0a66c2}.soc-line:hover{background:#06c755}
.soc-whatsapp:hover{background:#25d366}.soc-x:hover{background:#000}.soc-youtube:hover{background:#f00}
.soc-instagram:hover{background:#d6249f}.soc-tiktok:hover{background:#000}
.foot-bottom{border-top:1px solid rgba(255,255,255,.12);padding-top:22px;display:flex;justify-content:space-between;flex-wrap:wrap;gap:10px;font-size:.8rem}

/* ---------- ปุ่มแชทลอย ---------- */
.float{position:fixed;right:18px;bottom:18px;display:flex;flex-direction:column;gap:10px;z-index:45}
.fab{width:52px;height:52px;border-radius:50%;display:grid;place-items:center;color:#fff;font-size:25px;box-shadow:0 8px 20px rgba(0,0,0,.22);transition:.2s}
.fab:hover{transform:scale(1.06)}
.fab-line{background:#06c755}.fab-whatsapp{background:#25d366}

/* ---------- หน้าต่าง (modal) ---------- */
.modal{position:fixed;inset:0;background:rgba(22,17,58,.55);display:none;align-items:center;justify-content:center;padding:20px;z-index:100}
.modal.show{display:flex}
.modal-card{background:#fff;border-radius:18px;width:100%;max-width:580px;max-height:92vh;overflow:auto;padding:32px 30px;position:relative;
  box-shadow:0 30px 80px rgba(0,0,0,.3)}
.modal-card.sm{max-width:420px}
.modal-card h3{font-family:var(--serif);font-size:1.4rem;font-weight:600;margin-bottom:4px}
.x{position:absolute;right:14px;top:8px;background:none;border:0;font-size:28px;cursor:pointer;color:var(--muted);line-height:1}
.muted{color:var(--muted);font-size:.88rem;margin-bottom:6px}
.form label{display:block;font-size:.88rem;font-weight:600;margin-top:14px}
.form input,.form textarea{display:block;width:100%;margin-top:6px;padding:11px 13px;border:1.5px solid var(--line);border-radius:10px;
  font:inherit;font-weight:400;background:#fff;color:var(--ink)}
.form input:focus,.form textarea:focus{outline:none;border-color:var(--brand)}
.form .check{display:flex;gap:10px;align-items:flex-start;font-weight:400;font-size:.84rem}
.form .check input{width:auto;margin-top:5px}
.form .check a{color:var(--brand);text-decoration:underline}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:0 14px}
.form-msg{margin-top:14px;padding:10px 12px;border-radius:10px;font-size:.88rem}
.form-msg.err{background:#FDECEC;color:#B42318}
.form-msg.ok{background:#ECFDF3;color:#067647}
.form .btn{margin-top:20px}
.divider{display:flex;align-items:center;gap:12px;color:var(--muted);font-size:.82rem;margin:22px 0 12px}
.divider::before,.divider::after{content:'';flex:1;height:1px;background:var(--line)}
.choose{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:16px}
.choose .reg-item{border:1px solid var(--line)}
.alert-body{text-align:center}
.alert-ico{width:58px;height:58px;border-radius:50%;background:#FFF4E5;color:#D97706;display:grid;place-items:center;font-size:24px;margin:0 auto 14px}
.alert-ico.ok{background:#ECFDF3;color:#067647}
.alert-actions{display:flex;gap:10px;justify-content:center;margin-top:20px;flex-wrap:wrap}

/* ---------- มือถือและแท็บเล็ต ---------- */
@media (max-width:920px){
  .nav{grid-template-columns:1fr auto}
  .nav-links,.nav-actions .signin{display:none}
  .logo{align-items:flex-start}
  .menu-btn{display:block}
  .mobile-menu.open{display:flex;flex-direction:column;gap:14px;grid-column:1/-1;padding:16px 4px 8px;margin-top:10px;border-top:1px solid var(--line);font-weight:500}
  .grid-3,.steps{grid-template-columns:1fr 1fr}
  .trust{grid-template-columns:repeat(3,1fr)}
  .panel.active{grid-template-columns:1fr}
  .panel-media{height:240px;order:-1}
  .foot-grid{grid-template-columns:1fr 1fr}
  .drop-menu{width:min(380px,calc(100vw - 32px))}
}
@media (max-width:600px){
  section{padding:56px 0}
  .grid-3,.steps,.choose,.grid2{grid-template-columns:1fr}
  .trust{grid-template-columns:1fr 1fr}
  .foot-grid{grid-template-columns:1fr}
  .hero{min-height:500px;padding-top:140px}
  .nav-actions .btn{padding:7px 14px}
  .facts{grid-template-columns:1fr}
  .modal-card{padding:28px 20px}
}
@media (prefers-reduced-motion:reduce){*{transition:none !important;scroll-behavior:auto !important}}
</style>
</head>
{% set annc = c.announcement.enabled and c.announcement.text %}
<body class="{{ 'has-annc' if annc }}">
<a class="skip" href="#main">ข้ามไปยังเนื้อหาหลัก</a>

{% if annc %}
<div class="annc">{% if c.announcement.link %}<a href="{{ c.announcement.link|safe_href }}">{{ c.announcement.text }} →</a>{% else %}{{ c.announcement.text }}{% endif %}</div>
{% endif %}

{% macro logo_block() %}
  {% if c.general.logo %}<img src="{{ media_url(c.general.logo) }}" alt="{{ c.general.site_name }}">
  {% else %}<b>{{ c.general.logo_part1 }}<span>{{ c.general.logo_part2 }}</span></b>{% if c.general.logo_sub %}<small>{{ c.general.logo_sub }}</small>{% endif %}{% endif %}
{% endmacro %}

<!-- ================= เมนูด้านบน ================= -->
<div class="nav-wrap">
  <nav class="nav" id="nav" aria-label="เมนูหลัก">
    <div class="nav-links">
      {% for n in c.nav %}<a href="{{ n.href|safe_href }}">{{ n.label }}</a>{% endfor %}
    </div>
    <a class="logo" href="#top" aria-label="{{ c.general.site_name }} หน้าแรก">{{ logo_block() }}</a>
    <div class="nav-actions">
      <a class="signin" href="#login">เข้าสู่ระบบ</a>
      <div class="dropdown" id="regDrop">
        <button type="button" class="btn btn-primary btn-sm" data-toggle-drop aria-haspopup="true" aria-expanded="false">
          ลงทะเบียน <svg class="dd-caret" viewBox="0 0 24 24"><path d="M6 9l6 6 6-6"/></svg>
        </button>
        <div class="drop-menu" role="menu">
          <div class="drop-head">เลือกประเภทผู้ใช้งาน</div>
          {% for r in reg_types %}
          <button type="button" class="reg-item" data-reg="{{ r.code }}" role="menuitem">
            <span class="reg-ico">{{ r.icon|svg_icon }}</span><span><b>{{ r.label }}</b><small>{{ r.desc }}</small></span>
          </button>
          {% endfor %}
        </div>
      </div>
      <button class="menu-btn" id="menuBtn" type="button" aria-label="เปิดเมนู" aria-expanded="false" aria-controls="mobileMenu">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 7h16M4 12h16M4 17h16"/></svg>
      </button>
    </div>
    <div class="mobile-menu" id="mobileMenu">
      {% for n in c.nav %}<a href="{{ n.href|safe_href }}">{{ n.label }}</a>{% endfor %}
      {% if c.faq %}<a href="#faq">คำถามที่พบบ่อย</a>{% endif %}
      <a href="#login">เข้าสู่ระบบ</a>
      <a href="#register">ลงทะเบียน</a>
    </div>
  </nav>
</div>

<main id="main">
<!-- ================= Hero ================= -->
<header class="hero" id="top" {% if c.hero.background %}style="--hero-img:url('{{ media_url(c.hero.background) }}')"{% endif %}>
  <div class="container">
    {% if c.hero.badge %}<span class="eyebrow">{{ c.hero.badge }}</span>{% endif %}
    <h1>{{ c.hero.title }}</h1>
    <p>{{ c.hero.subtitle }}</p>
    <div class="hero-ctas">
      {% if c.hero.primary_text %}<a class="btn btn-light" href="{{ c.hero.primary_link|safe_href }}">{{ c.hero.primary_text }}</a>{% endif %}
      {% if c.hero.secondary_text %}<a class="btn btn-ghost" href="{{ c.hero.secondary_link|safe_href }}">{{ c.hero.secondary_text }}</a>{% endif %}
    </div>
    {% if c.hero.note %}<p class="hero-note">{{ c.hero.note }}</p>{% endif %}
  </div>
</header>

<!-- ================= บริการ ================= -->
{% if c.services %}
<section class="soft" id="care">
  <div class="container">
    <h2 class="section-title">{{ c.sections.services_title }}</h2>
    <p class="section-sub">{{ c.sections.services_subtitle }}</p>
    <div class="grid-3">
      {% for s in c.services %}
      <article class="card">
        <div class="card-media" style="background-image:{% if s.image %}url('{{ media_url(s.image) }}'),{% endif %}linear-gradient(135deg,{{ s.color1|css_color('#CFC6FF') }},{{ s.color2|css_color('#7B61FF') }})">
          <span class="ico">{{ s.icon|svg_icon }}</span>
        </div>
        <div class="card-body">
          <h3>{{ s.title }}</h3>
          <p>{{ s.desc }}</p>
          <div class="links">
            {% if s.link_text %}<a href="{{ s.link|safe_href }}">{{ s.link_text }} →</a>{% endif %}
            {% if s.link2_text %}<a href="{{ s.link2|safe_href }}">{{ s.link2_text }} →</a>{% endif %}
          </div>
        </div>
      </article>
      {% endfor %}
    </div>
    {% if c.sections.services_button_text %}
    <div class="center"><a class="btn btn-primary" href="{{ c.sections.services_button_link|safe_href }}">{{ c.sections.services_button_text }}</a></div>
    {% endif %}
  </div>
</section>
{% endif %}

<!-- ================= สำหรับพาร์ทเนอร์ ================= -->
{% if c.partners %}
<section id="partners">
  <div class="container">
    <h2 class="section-title">{{ c.sections.partners_title|nl2br }}</h2>
    <p class="section-sub">{{ c.sections.partners_subtitle }}</p>
    <div class="tabs" role="tablist">
      {% for p in c.partners %}
      <button class="tab" type="button" role="tab" data-tab="ptab{{ loop.index0 }}" aria-selected="{{ 'true' if loop.first else 'false' }}" aria-controls="ptab{{ loop.index0 }}">{{ p.tab }}</button>
      {% endfor %}
    </div>
    {% for p in c.partners %}
    <div class="panel {{ 'active' if loop.first }}" id="ptab{{ loop.index0 }}" role="tabpanel">
      <div>
        <h3>{{ p.heading|nl2br }}</h3>
        <p>{{ p.desc }}</p>
        <div class="facts">
          {% if p.stat1_value %}<div class="fact"><b>{{ p.stat1_value }}</b><span>{{ p.stat1_label }}</span></div>{% endif %}
          {% if p.stat2_value %}<div class="fact"><b>{{ p.stat2_value }}</b><span>{{ p.stat2_label }}</span></div>{% endif %}
        </div>
        {% if p.button_text %}<a class="btn btn-outline" href="{{ p.button_link|safe_href }}">{{ p.button_text }}</a>{% endif %}
      </div>
      <div class="panel-media" role="img" aria-label="{{ p.image_alt or p.tab }}"
           style="background-image:{% if p.image %}url('{{ media_url(p.image) }}'),{% endif %}linear-gradient(135deg,{{ p.color1|css_color('#CFC6FF') }},{{ p.color2|css_color('#4B2FD6') }})"></div>
    </div>
    {% endfor %}
  </div>
</section>
{% endif %}

<!-- ================= ขั้นตอน ================= -->
{% if c.steps %}
<section class="soft" id="how">
  <div class="container">
    <h2 class="section-title">{{ c.sections.steps_title }}</h2>
    <p class="section-sub">{{ c.sections.steps_subtitle }}</p>
    <div class="steps">
      {% for s in c.steps %}<div class="step"><div class="n">{{ loop.index }}</div><h3>{{ s.title }}</h3><p>{{ s.desc }}</p></div>{% endfor %}
    </div>
  </div>
</section>
{% endif %}

<!-- ================= วิดีโอแนะนำ ================= -->
{% set yid = c.video.youtube_url|youtube_id %}
{% if c.video.enabled and (yid or c.video.video) %}
<section id="video">
  <div class="container">
    <h2 class="section-title">{{ c.video.title }}</h2>
    <p class="section-sub">{{ c.video.subtitle }}</p>
    <div class="video-box">
      {% if yid %}
      <iframe src="https://www.youtube-nocookie.com/embed/{{ yid }}" title="{{ c.video.title }}" loading="lazy" allowfullscreen
              allow="accelerometer; clipboard-write; encrypted-media; gyroscope; picture-in-picture"></iframe>
      {% else %}
      <video controls preload="metadata" playsinline {% if c.video.poster %}poster="{{ media_url(c.video.poster) }}"{% endif %}><source src="{{ media_url(c.video.video) }}"></video>
      {% endif %}
    </div>
  </div>
</section>
{% endif %}

<!-- ================= มาตรฐาน ================= -->
{% if c.standards %}
<section id="standards">
  <div class="container">
    <h2 class="section-title">{{ c.sections.standards_title }}</h2>
    <p class="section-sub">{{ c.sections.standards_subtitle }}</p>
    <div class="trust">
      {% for b in c.standards %}<div class="badge"><b>{{ b.title }}</b><span>{{ b.desc }}</span></div>{% endfor %}
    </div>
    {% if c.sections.standards_fineprint %}<p class="fineprint">{{ c.sections.standards_fineprint }}</p>{% endif %}
  </div>
</section>
{% endif %}

<!-- ================= ข่าวสาร ================= -->
{% if c.sections.show_news and c.news %}
<section class="soft" id="news">
  <div class="container">
    <h2 class="section-title" style="margin-bottom:44px">{{ c.sections.news_title }}</h2>
    <div class="grid-3">
      {% for n in c.news %}
      <article class="card">
        {% if n.image %}<div class="news-img" style="background-image:url('{{ media_url(n.image) }}')"></div>{% endif %}
        <div class="card-body" style="padding-top:22px">
          {% if n.date %}<span class="news-date">{{ n.date }}</span>{% endif %}
          <h3>{{ n.title }}</h3>
          <p>{{ n.body|nl2br }}</p>
          {% if n.link %}<div class="links"><a href="{{ n.link|safe_href }}" target="_blank" rel="noopener">{{ n.link_text or 'อ่านต่อ' }} →</a></div>{% endif %}
        </div>
      </article>
      {% endfor %}
    </div>
  </div>
</section>
{% endif %}

<!-- ================= เอกสารดาวน์โหลด ================= -->
{% set docs = c.documents|selectattr('file')|list %}
{% if c.sections.show_docs and docs %}
<section id="documents">
  <div class="container">
    <h2 class="section-title" style="margin-bottom:44px">{{ c.sections.docs_title }}</h2>
    <div class="docs">
      {% for d in docs %}
      <div class="doc">
        <span class="ico-doc">{{ 'record'|svg_icon }}</span>
        <div><b>{{ d.title }}</b>{% if d.desc %}<small>{{ d.desc }}</small>{% endif %}</div>
        <a class="btn btn-outline btn-sm" href="{{ media_url(d.file) }}">ดาวน์โหลด</a>
      </div>
      {% endfor %}
    </div>
  </div>
</section>
{% endif %}

<!-- ================= คำถามที่พบบ่อย ================= -->
{% if c.faq %}
<section class="soft" id="faq">
  <div class="container">
    <h2 class="section-title">{{ c.sections.faq_title }}</h2>
    <p class="section-sub">{{ c.sections.faq_subtitle }}</p>
    <div class="faq">
      {% for f in c.faq %}<details><summary>{{ f.q }}</summary><p>{{ f.a|nl2br }}</p></details>{% endfor %}
    </div>
  </div>
</section>
{% endif %}

<!-- ================= CTA ================= -->
<section>
  <div class="container">
    {% if c.cta.title %}
    <div class="cta-band">
      <h2>{{ c.cta.title }}</h2>
      {% if c.cta.subtitle %}<p>{{ c.cta.subtitle }}</p>{% endif %}
      <div class="hero-ctas">
        {% if c.cta.primary_text %}<a class="btn btn-light" href="{{ c.cta.primary_link|safe_href }}">{{ c.cta.primary_text }}</a>{% endif %}
        {% if c.cta.secondary_text %}<a class="btn btn-ghost" href="{{ c.cta.secondary_link|safe_href }}">{{ c.cta.secondary_text }}</a>{% endif %}
      </div>
    </div>
    {% endif %}
    {% if c.cta.emergency_text %}
    <div class="emergency" role="note"><strong>{{ c.cta.emergency_title }}</strong><span>{{ c.cta.emergency_text }}</span></div>
    {% endif %}
  </div>
</section>
</main>

<!-- ================= Footer ================= -->
<footer id="contact">
  <div class="container">
    <div class="foot-grid">
      <div>
        <a class="logo" href="#top">{{ logo_block() }}</a>
        <p>{{ c.footer.about }}</p>
        {% set ct = c.contact %}
        {% if ct.company_name or ct.address or ct.email or ct.phone or ct.line_id or ct.hours %}
        <p style="margin-top:12px">
          {% if ct.company_name %}{{ ct.company_name }}<br>{% endif %}
          {% if ct.address %}{{ ct.address|nl2br }}<br>{% endif %}
          {% if ct.phone %}โทร: <a href="tel:{{ ct.phone|replace(' ', '')|replace('-', '') }}">{{ ct.phone }}</a><br>{% endif %}
          {% if ct.email %}อีเมล: <a href="mailto:{{ ct.email }}">{{ ct.email }}</a><br>{% endif %}
          {% if ct.line_id %}LINE: {{ ct.line_id }}<br>{% endif %}
          {% if ct.hours %}เวลาทำการ: {{ ct.hours }}{% endif %}
        </p>
        {% endif %}
        {% if socials %}
        <div class="socials">
          {% for s in socials %}<a class="soc soc-{{ s.key }}" href="{{ s.url }}" target="_blank" rel="noopener" aria-label="{{ s.label }}" title="{{ s.label }}"><i class="fa-brands {{ s.icon }}"></i></a>{% endfor %}
        </div>
        {% endif %}
      </div>
      <div>
        <h4>ผู้รับบริการ</h4>
        <ul>
          <li><a href="#care">บริการทั้งหมด</a></li>
          <li><a href="#how">ขั้นตอนการใช้งาน</a></li>
          {% if c.faq %}<li><a href="#faq">คำถามที่พบบ่อย</a></li>{% endif %}
          <li><a href="#login">เข้าสู่ระบบ</a></li>
          <li><a href="#register:patient">ลงทะเบียนผู้ป่วย</a></li>
        </ul>
      </div>
      <div>
        <h4>พาร์ทเนอร์</h4>
        <ul>
          {% for p in c.partners %}<li><a href="#partners:{{ loop.index0 }}">{{ p.tab }}</a></li>{% endfor %}
          <li><a href="#register">สมัครเป็นพาร์ทเนอร์</a></li>
        </ul>
      </div>
      <div>
        <h4>ความเป็นส่วนตัวและกฎหมาย</h4>
        <ul>
          <li><a href="/privacy">นโยบายความเป็นส่วนตัว</a></li>
          <li><a href="/terms">ข้อกำหนดการใช้บริการ</a></li>
          {% if c.standards %}<li><a href="#standards">มาตรฐานข้อมูลสุขภาพ</a></li>{% endif %}
          {% if ct.dpo_email %}<li><a href="mailto:{{ ct.dpo_email }}">ติดต่อเจ้าหน้าที่คุ้มครองข้อมูล (DPO)</a></li>{% endif %}
        </ul>
      </div>
    </div>
    <div class="foot-bottom">
      <span>{{ (c.footer.copyright or '')|replace('{year}', year|string) }}</span>
      <span>{{ c.footer.emergency_note }}</span>
    </div>
  </div>
</footer>

{% if c.social.show_floating %}
<div class="float">
  {% for s in socials if s.key in ('line', 'whatsapp') %}<a class="fab fab-{{ s.key }}" href="{{ s.url }}" target="_blank" rel="noopener" aria-label="แชทผ่าน {{ s.label }}" title="แชทผ่าน {{ s.label }}"><i class="fa-brands {{ s.icon }}"></i></a>{% endfor %}
</div>
{% endif %}

<!-- ================= หน้าต่างเข้าสู่ระบบ ================= -->
<div class="modal" id="m-login" aria-hidden="true">
  <div class="modal-card sm" role="dialog" aria-modal="true" aria-labelledby="loginTitle">
    <button class="x" type="button" data-close aria-label="ปิด">&times;</button>
    <h3 id="loginTitle">เข้าสู่ระบบ</h3>
    <p class="muted">ผู้ป่วย แพทย์ คลินิก และร้านยา ใช้บัญชีเดียวกัน</p>
    <form class="form" id="f-login" novalidate>
      <label>User<input name="username" type="text" inputmode="email" autocomplete="username" placeholder="อีเมลที่ใช้ลงทะเบียน"></label>
      <label>Password<input name="password" type="password" autocomplete="current-password" placeholder="รหัสผ่าน"></label>
      <div class="form-msg" hidden></div>
      <button class="btn btn-primary btn-block" type="submit">Login</button>
    </form>
    <div class="divider">ยังไม่มีบัญชี?</div>
    <button type="button" class="btn btn-outline btn-block" data-open="m-choose">ลงทะเบียน</button>
  </div>
</div>

<!-- ================= เลือกประเภทการลงทะเบียน ================= -->
<div class="modal" id="m-choose" aria-hidden="true">
  <div class="modal-card" role="dialog" aria-modal="true">
    <button class="x" type="button" data-close aria-label="ปิด">&times;</button>
    <h3>ลงทะเบียน</h3>
    <p class="muted">เลือกประเภทผู้ใช้งานที่ตรงกับคุณ</p>
    <div class="choose">
      {% for r in reg_types %}
      <button type="button" class="reg-item" data-reg="{{ r.code }}"><span class="reg-ico">{{ r.icon|svg_icon }}</span><span><b>{{ r.label }}</b><small>{{ r.desc }}</small></span></button>
      {% endfor %}
    </div>
  </div>
</div>

<!-- ================= สมัครผู้ป่วย ================= -->
<div class="modal" id="m-patient" aria-hidden="true">
  <div class="modal-card sm" role="dialog" aria-modal="true">
    <button class="x" type="button" data-close aria-label="ปิด">&times;</button>
    <h3>สมัครสมาชิกผู้ป่วย</h3>
    <p class="muted">ลงทะเบียนครั้งเดียว ใช้ได้กับทุกแพทย์และคลินิกในเครือข่าย</p>
    <form class="form" id="f-patient" novalidate>
      <label>ชื่อ-นามสกุล<input name="full_name" maxlength="200" autocomplete="name"></label>
      <label>อีเมล (ใช้เป็น User สำหรับเข้าสู่ระบบ)<input name="email" type="email" maxlength="200" autocomplete="email"></label>
      <div class="grid2">
        <label>รหัสผ่าน<input name="password" type="password" minlength="8" autocomplete="new-password" placeholder="อย่างน้อย 8 ตัว"></label>
        <label>ยืนยันรหัสผ่าน<input name="password2" type="password" minlength="8" autocomplete="new-password"></label>
      </div>
      <label class="check"><input type="checkbox" name="consent"> <span>ข้าพเจ้ายอมรับ<a href="/terms" target="_blank">ข้อกำหนดการใช้บริการ</a> และยินยอมให้เก็บและใช้ข้อมูลสุขภาพเพื่อการรักษาพยาบาลตาม<a href="/privacy" target="_blank">นโยบายความเป็นส่วนตัว</a> (PDPA)</span></label>
      <div class="form-msg" hidden></div>
      <button class="btn btn-primary btn-block" type="submit">สมัครสมาชิก</button>
    </form>
    <div class="divider">มีบัญชีแล้ว?</div>
    <button type="button" class="btn btn-outline btn-block" data-open="m-login">เข้าสู่ระบบ</button>
  </div>
</div>

<!-- ================= ใบสมัครพาร์ทเนอร์ ================= -->
<div class="modal" id="m-partner" aria-hidden="true">
  <div class="modal-card" role="dialog" aria-modal="true">
    <button class="x" type="button" data-close aria-label="ปิด">&times;</button>
    <h3 id="partnerTitle">สมัครเป็นพาร์ทเนอร์</h3>
    <p class="muted" id="partnerDesc"></p>
    <form class="form" id="f-partner" novalidate>
      <input type="hidden" name="reg_type">
      <label>ชื่อหน่วยงาน / คลินิก / ร้าน / ชื่อแพทย์<input name="org_name" maxlength="255"></label>
      <div class="grid2">
        <label>ชื่อผู้ติดต่อ<input name="contact_name" maxlength="255"></label>
        <label>เบอร์โทร<input name="phone" type="tel" maxlength="20"></label>
      </div>
      <div class="grid2">
        <label>อีเมล<input name="email" type="email" maxlength="255"></label>
        <label>จังหวัด<input name="province" maxlength="128"></label>
      </div>
      <label><span id="licenseLabel">เลขที่ใบอนุญาต / ทะเบียน</span><input name="license_no" maxlength="128"></label>
      <label>รายละเอียดเพิ่มเติม<textarea name="message" rows="3" maxlength="3000" placeholder="เช่น จำนวนแพทย์ พื้นที่ให้บริการ เวลาที่สะดวกให้ติดต่อกลับ"></textarea></label>
      <label>แนบเอกสาร (PDF / JPG / PNG ไม่เกิน 10 MB)<input name="document" type="file" accept=".pdf,.jpg,.jpeg,.png"></label>
      <label class="check"><input type="checkbox" name="consent"> <span>ยินยอมให้เก็บและใช้ข้อมูลนี้เพื่อติดต่อกลับและตรวจสอบคุณสมบัติตาม<a href="/privacy" target="_blank">นโยบายความเป็นส่วนตัว</a></span></label>
      <div class="form-msg" hidden></div>
      <button class="btn btn-primary btn-block" type="submit">ส่งใบสมัคร</button>
    </form>
  </div>
</div>

<!-- ================= กล่องแจ้งเตือน ================= -->
<div class="modal" id="m-alert" aria-hidden="true">
  <div class="modal-card sm alert-body" role="alertdialog" aria-modal="true">
    <button class="x" type="button" data-close aria-label="ปิด">&times;</button>
    <div class="alert-ico" id="alertIco">!</div>
    <h3 id="alertTitle"></h3>
    <p class="muted" id="alertText"></p>
    <div class="alert-actions">
      <button type="button" class="btn btn-primary" id="alertReg" data-open="m-choose">ลงทะเบียน</button>
      <button type="button" class="btn btn-outline" data-close>ปิด</button>
    </div>
  </div>
</div>

<script>
(function () {
  var CSRF = document.querySelector('meta[name="csrf-token"]').content;
  var REG = {{ reg_types|tojson }};
  var $ = function (s) { return document.querySelector(s); };
  var nav = $('#nav'), drop = $('#regDrop'), menuBtn = $('#menuBtn'), mobileMenu = $('#mobileMenu');

  window.addEventListener('scroll', function () { nav.classList.toggle('scrolled', window.scrollY > 10); });

  function closeMenus() {
    drop.classList.remove('open');
    drop.querySelector('[data-toggle-drop]').setAttribute('aria-expanded', 'false');
    mobileMenu.classList.remove('open');
    menuBtn.setAttribute('aria-expanded', 'false');
  }
  function showTab(id) {
    document.querySelectorAll('.tab').forEach(function (t) {
      t.setAttribute('aria-selected', t.getAttribute('data-tab') === id ? 'true' : 'false');
    });
    document.querySelectorAll('.panel').forEach(function (p) { p.classList.toggle('active', p.id === id); });
  }
  function openModal(id) {
    document.querySelectorAll('.modal.show').forEach(function (m) { m.classList.remove('show'); });
    var m = document.getElementById(id);
    if (!m) return;
    m.classList.add('show');
    document.body.classList.add('noscroll');
    var first = m.querySelector('input:not([type=hidden]):not([type=checkbox]):not([type=file])');
    if (first) setTimeout(function () { first.focus(); }, 60);
  }
  function closeModals() {
    document.querySelectorAll('.modal.show').forEach(function (m) { m.classList.remove('show'); });
    document.body.classList.remove('noscroll');
  }
  function msg(form, text, ok) {
    var el = form.querySelector('.form-msg');
    el.textContent = text || '';
    el.className = 'form-msg ' + (ok ? 'ok' : 'err');
    el.hidden = !text;
  }
  function alertBox(title, text, showRegister, success) {
    $('#alertTitle').textContent = title;
    $('#alertText').textContent = text;
    $('#alertReg').hidden = !showRegister;
    $('#alertIco').className = 'alert-ico' + (success ? ' ok' : '');
    $('#alertIco').textContent = success ? '✓' : '!';
    openModal('m-alert');
  }
  function selectReg(code) {
    closeMenus();
    var r = REG.find(function (x) { return x.code === code; });
    if (!r) { openModal('m-choose'); return; }
    if (r.target === 'patient') { msg($('#f-patient'), ''); openModal('m-patient'); return; }
    var f = $('#f-partner');
    f.reset();
    f.elements.reg_type.value = r.code;
    $('#partnerTitle').textContent = 'สมัคร: ' + r.label;
    $('#partnerDesc').textContent = (r.desc ? r.desc + ' · ' : '') + 'ทีมงานจะตรวจสอบข้อมูลและติดต่อกลับภายใน 2 วันทำการ';
    $('#licenseLabel').textContent = r.license_label || 'เลขที่ใบอนุญาต / ทะเบียน';
    msg(f, '');
    openModal('m-partner');
  }
  function handleHash(h) {
    if (h === '#login') { openModal('m-login'); return true; }
    if (h === '#register') { openModal('m-choose'); return true; }
    if (h.indexOf('#register:') === 0) { selectReg(h.slice(10)); return true; }
    var m = h.match(/^#partners:(\d+)$/);
    if (m) {
      showTab('ptab' + m[1]);
      var sec = document.getElementById('partners');
      if (sec) sec.scrollIntoView({ behavior: 'smooth' });
      return true;
    }
    return false;
  }
  async function send(url, body, isForm) {
    var opts = { method: 'POST', headers: { 'X-CSRF-Token': CSRF }, body: isForm ? body : JSON.stringify(body) };
    if (!isForm) opts.headers['Content-Type'] = 'application/json';
    try {
      var res = await fetch(url, opts);
      return await res.json();
    } catch (e) {
      return { ok: false, message: 'เชื่อมต่อเซิร์ฟเวอร์ไม่ได้ กรุณาลองใหม่อีกครั้ง' };
    }
  }

  document.addEventListener('click', function (e) {
    var t = e.target;
    if (t.closest('[data-toggle-drop]')) {
      var open = drop.classList.toggle('open');
      t.closest('[data-toggle-drop]').setAttribute('aria-expanded', open ? 'true' : 'false');
      return;
    }
    if (!t.closest('#regDrop')) drop.classList.remove('open');
    if (t.closest('#menuBtn')) {
      var o = mobileMenu.classList.toggle('open');
      menuBtn.setAttribute('aria-expanded', o ? 'true' : 'false');
      return;
    }
    var a = t.closest('a[href^="#"]');
    if (a) {
      closeMenus();
      if (handleHash(a.getAttribute('href'))) e.preventDefault();
      return;
    }
    var reg = t.closest('[data-reg]');
    if (reg) { e.preventDefault(); selectReg(reg.getAttribute('data-reg')); return; }
    var op = t.closest('[data-open]');
    if (op) { e.preventDefault(); openModal(op.getAttribute('data-open')); return; }
    if (t.closest('[data-close]') || t.classList.contains('modal')) { closeModals(); return; }
    var tab = t.closest('.tab');
    if (tab) showTab(tab.getAttribute('data-tab'));
  });
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape') { closeModals(); closeMenus(); } });

  $('#f-login').addEventListener('submit', async function (e) {
    e.preventDefault();
    var f = e.target, b = f.querySelector('button[type=submit]');
    if (!f.username.value.trim() || !f.password.value) { msg(f, 'กรุณากรอก User และ Password'); return; }
    b.disabled = true; msg(f, 'กำลังตรวจสอบ...', true);
    var r = await send('/api/login', { username: f.username.value, password: f.password.value });
    if (r.ok) { msg(f, 'เข้าสู่ระบบสำเร็จ กำลังพาไปยังระบบ...', true); location.href = r.redirect; return; }
    b.disabled = false;
    if (r.code === 'NOT_REGISTERED') { msg(f, ''); alertBox('กรุณาลงทะเบียน', r.message, true, false); return; }
    msg(f, r.message || 'เข้าสู่ระบบไม่สำเร็จ');
  });

  $('#f-patient').addEventListener('submit', async function (e) {
    e.preventDefault();
    var f = e.target, b = f.querySelector('button[type=submit]');
    if (f.password.value !== f.password2.value) { msg(f, 'รหัสผ่านทั้งสองช่องไม่ตรงกัน'); return; }
    b.disabled = true; msg(f, 'กำลังสมัครสมาชิก...', true);
    var r = await send('/api/register/patient', {
      full_name: f.full_name.value, email: f.email.value, password: f.password.value, consent: f.consent.checked });
    b.disabled = false;
    if (r.ok && r.redirect) { msg(f, r.message, true); location.href = r.redirect; return; }
    if (r.ok) { f.reset(); alertBox('สมัครสมาชิกสำเร็จ', r.message, false, true); return; }
    msg(f, r.message || 'สมัครไม่สำเร็จ');
  });

  $('#f-partner').addEventListener('submit', async function (e) {
    e.preventDefault();
    var f = e.target, b = f.querySelector('button[type=submit]');
    b.disabled = true; msg(f, 'กำลังส่งใบสมัคร...', true);
    var r = await send('/api/register/partner', new FormData(f), true);
    b.disabled = false;
    if (r.ok) { f.reset(); alertBox('ส่งใบสมัครเรียบร้อย', r.message, false, true); return; }
    msg(f, r.message || 'ส่งใบสมัครไม่สำเร็จ');
  });

  if (location.hash) handleHash(location.hash);
})();
</script>
</body>
</html>