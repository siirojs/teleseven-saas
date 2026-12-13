# =============================================================================
# website/server.py — เว็บไซต์ www.teleseven.org
#   1) Landing page (เนื้อหาทั้งหมดแก้ไขได้จากหลังบ้าน)
#   2) หลังบ้าน /admin : แก้ข้อความ อัปโหลดรูป วิดีโอ เอกสาร โซเชียลมีเดีย ประเภทการลงทะเบียน
#                       และตรวจใบสมัครพาร์ทเนอร์
#   3) ประตูเข้าสู่ระบบ: ตรวจรหัสผ่านกับฐานข้อมูลเดียวกับระบบ Telemed แล้วพาเข้าแอปอัตโนมัติ (SSO)
#
# รันบนเครื่อง:  cd website && pip install -r requirements.txt && python server.py
# รันบน Render: gunicorn server:app --bind 0.0.0.0:$PORT --workers 2 --timeout 120
#
# Environment variables
#   DATABASE_URL     PostgreSQL ตัวเดียวกับ teleseven-app (จำเป็นสำหรับเข้าสู่ระบบ/ลงทะเบียน)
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
SSO_TTL = 300   # วินาที (เผื่อเวลาที่แอปบน Render กำลังตื่นจากโหมดพัก)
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
# 2. ฐานข้อมูล (ตารางของเว็บไซต์ ไม่ชนกับตารางของแอป)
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
    conn.execute(site_audit.insert().values(id=new_id(), created_at=utcnow(), actor=(actor or '')[:64],
                                            action=action[:64], detail=(detail or '')[:2000]))


# =============================================================================
# 3. รหัสผ่าน (รูปแบบเดียวกับ app.py เพื่อให้ใช้บัญชีร่วมกันได้)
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

## ไฟล์ 3: `website/templates/landing.html`

```html
<!doctype html>
<html lang="th">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ c.general.page_title }}</title>
<meta name="description" content="{{ c.general.meta_description }}">
<meta property="og:type" content="website">
<meta property="og:title" content="{{ c.general.page_title }}">
<meta property="og:description" content="{{ c.general.meta_description }}">
{% if c.general.og_image %}<meta property="og:image" content="{{ request.url_root.rstrip('/') }}{{ media_url(c.general.og_image) }}">{% endif %}
{% if c.general.favicon %}<link rel="icon" href="{{ media_url(c.general.favicon) }}">{% endif %}
<meta name="csrf-token" content="{{ csrf_token() }}">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Thai:wght@400;500;600;700&family=Noto+Serif+Thai:wght@600;700&display=swap" rel="stylesheet">
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.2/css/all.min.css">
<style>
:root{--p:#5b3fd6;--p2:#4a30bf;--ink:#1b1340;--muted:#6b6785;--line:#e8e6f3;--soft:#f6f5fb;--r:14px}
*{box-sizing:border-box}
html{scroll-behavior:smooth;scroll-padding-top:90px}
body{margin:0;font-family:'IBM Plex Sans Thai',system-ui,sans-serif;color:var(--ink);background:#fff;line-height:1.65}
h1,h2,h3{font-family:'Noto Serif Thai',serif;line-height:1.35;margin:0 0 .5em}
a{color:inherit;text-decoration:none}
img{max-width:100%}
.wrap{max-width:1120px;margin:0 auto;padding:0 20px}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;border-radius:999px;padding:11px 22px;font-weight:600;font-size:15px;border:1.5px solid transparent;cursor:pointer;font-family:inherit;transition:.2s;line-height:1.3}
.btn-primary{background:var(--p);color:#fff}.btn-primary:hover{background:var(--p2)}
.btn-light{background:#fff;color:var(--p)}.btn-light:hover{background:#efeafd}
.btn-ghost{border-color:rgba(255,255,255,.75);color:#fff}.btn-ghost:hover{background:rgba(255,255,255,.12)}
.btn-outline{border-color:var(--p);color:var(--p);background:#fff}.btn-outline:hover{background:var(--soft)}
.btn-sm{padding:7px 16px;font-size:14px}.btn-block{width:100%}
.btn:disabled{opacity:.6;cursor:wait}
.annc{background:var(--ink);color:#fff;text-align:center;font-size:14px;padding:8px 16px}
.annc a{text-decoration:underline}
.nav-wrap{position:sticky;top:0;z-index:50;padding:12px 20px;margin-bottom:-76px}
.nav{position:relative;max-width:1120px;margin:0 auto;background:#fff;border-radius:14px;box-shadow:0 10px 30px rgba(20,10,60,.18);display:grid;grid-template-columns:1fr auto 1fr;align-items:center;padding:10px 18px;gap:12px}
.nav-links{display:flex;gap:18px;list-style:none;margin:0;padding:0;font-size:14px}
.nav-links a:hover{color:var(--p)}
.only-mobile{display:none}
.brand{display:flex;flex-direction:column;align-items:center;line-height:1}
.brand-name{font-family:'Noto Serif Thai',serif;font-weight:700;font-size:20px}
.brand-sub{font-size:9px;letter-spacing:.35em;color:var(--p);margin-top:4px}
.brand img{max-height:38px}
.nav-actions{display:flex;justify-content:flex-end;align-items:center;gap:14px;font-size:14px}
.nav-actions .link-login:hover{color:var(--p)}
.dropdown{position:relative}
.drop-menu{display:none;position:absolute;right:0;top:calc(100% + 12px);width:380px;max-height:72vh;overflow:auto;background:#fff;border-radius:14px;box-shadow:0 20px 50px rgba(20,10,60,.25);padding:8px;border:1px solid var(--line)}
.dropdown.open .drop-menu{display:block}
.drop-head{font-size:12px;color:var(--muted);padding:6px 12px 4px;letter-spacing:.04em}
.drop-item{display:flex;gap:12px;align-items:flex-start;width:100%;text-align:left;background:#fff;border:0;padding:10px 12px;border-radius:10px;cursor:pointer;font-family:inherit;color:var(--ink)}
.drop-item:hover{background:var(--soft)}
.drop-item i{width:34px;height:34px;border-radius:10px;background:#efeafd;color:var(--p);display:grid;place-items:center;flex:none;font-size:15px}
.drop-item b{display:block;font-size:14px;font-weight:600}
.drop-item small{display:block;color:var(--muted);font-size:12.5px;line-height:1.45}
.burger{display:none;background:none;border:0;font-size:20px;cursor:pointer;color:var(--ink);padding:4px}
.hero{position:relative;color:#fff;background:linear-gradient(135deg,#7a64dc 0%,#3f2b97 50%,#4d66c9 100%);padding:150px 0 100px;overflow:hidden}
.hero::before{content:'';position:absolute;inset:0;background-image:var(--hero-img,none);background-size:cover;background-position:center;opacity:.25}
.hero-body{position:relative;text-align:center;max-width:780px;margin:0 auto;padding:0 20px}
.badge{display:inline-block;background:rgba(255,255,255,.16);border:1px solid rgba(255,255,255,.3);border-radius:999px;padding:5px 14px;font-size:11px;letter-spacing:.18em;font-weight:600}
.hero h1{font-size:clamp(32px,5vw,54px);margin:18px 0 14px}
.hero .lead{font-size:17px;opacity:.92;margin:0 auto 28px;max-width:660px}
.hero-actions{display:flex;gap:12px;justify-content:center;flex-wrap:wrap}
.hero-note{font-size:13px;opacity:.8;margin-top:16px}
.sec{padding:84px 0}.sec-soft{background:var(--soft)}
.sec-head{text-align:center;max-width:660px;margin:0 auto 42px}
.sec-head h2{font-size:clamp(24px,3vw,32px)}.sec-head p{color:var(--muted);margin:0}
.cards{display:grid;grid-template-columns:repeat(3,1fr);gap:22px}
.card{background:#fff;border:1px solid var(--line);border-radius:var(--r);overflow:hidden;display:flex;flex-direction:column;transition:.2s}
.card:hover{transform:translateY(-3px);box-shadow:0 16px 36px rgba(40,20,120,.10)}
.card-img{height:150px;background-size:cover;background-position:center;position:relative}
.card-ico{position:absolute;left:16px;bottom:-17px;width:36px;height:36px;border-radius:10px;background:#fff;color:var(--p);display:grid;place-items:center;box-shadow:0 4px 12px rgba(0,0,0,.12)}
.card-body{padding:28px 18px 20px;display:flex;flex-direction:column;flex:1}
.card-body h3{font-size:17px}
.card-body p{color:var(--muted);font-size:14px;margin:0 0 14px;flex:1}
.more{color:var(--p);font-weight:600;font-size:14px}
.center{text-align:center;margin-top:38px}
.tabs{display:flex;justify-content:center;gap:4px;border-bottom:2px solid var(--line);max-width:600px;margin:0 auto 42px;flex-wrap:wrap}
.tab{background:none;border:0;padding:10px 18px;font-family:inherit;font-size:15px;color:var(--muted);cursor:pointer;border-bottom:3px solid transparent;margin-bottom:-2px}
.tab.active{color:var(--p);border-color:var(--p);font-weight:600}
.tab-panel{display:none}.tab-panel.active{display:block}
.split{display:grid;grid-template-columns:1.1fr .9fr;gap:48px;align-items:center}
.split h3{font-size:clamp(22px,2.6vw,28px)}
.split p{color:var(--muted)}
.stats{display:flex;gap:36px;margin:22px 0 26px;flex-wrap:wrap}
.stats b{display:block;font-size:22px;color:var(--p);font-family:'Noto Serif Thai',serif}
.stats small{color:var(--muted);font-size:13px;display:block;max-width:230px}
.split-img{border-radius:18px;min-height:320px;background-size:cover;background-position:center}
.steps{display:grid;grid-template-columns:repeat(3,1fr);gap:22px}
.step{background:#fff;border:1px solid var(--line);border-radius:var(--r);padding:24px}
.step-no{width:34px;height:34px;border-radius:50%;background:#efeafd;color:var(--p);display:grid;place-items:center;font-weight:700;margin-bottom:14px}
.step h3{font-size:17px}.step p{color:var(--muted);font-size:14px;margin:0}
.video-box{max-width:880px;margin:0 auto;aspect-ratio:16/9;border-radius:18px;overflow:hidden;background:#000;box-shadow:0 20px 50px rgba(20,10,60,.2)}
.video-box iframe,.video-box video{width:100%;height:100%;border:0;display:block}
.news{display:grid;grid-template-columns:repeat(3,1fr);gap:22px}
.news-img{height:170px;background-size:cover;background-position:center;background-color:#ece9f8}
.news-date{font-size:12.5px;color:var(--p);font-weight:600}
.docs{max-width:820px;margin:0 auto;display:grid;gap:12px}
.doc{display:flex;align-items:center;gap:16px;background:#fff;border:1px solid var(--line);border-radius:12px;padding:16px 18px}
.doc>i{font-size:22px;color:var(--p)}.doc div{flex:1}.doc small{color:var(--muted);display:block}
.footer{background:var(--ink);color:#d9d6ee;padding:64px 0 0;font-size:14px}
.foot-grid{display:grid;grid-template-columns:1.4fr 1fr 1.2fr 1fr;gap:36px}
.footer h4{color:#fff;font-size:15px;margin:0 0 14px}
.footer ul{list-style:none;margin:0;padding:0;display:grid;gap:8px}
.footer a:hover{color:#fff}
.footer .brand{align-items:flex-start}.footer .brand-name{color:#fff}.footer .brand-sub{color:#b9a9ff}
.footer p{margin:14px 0 0}
.contact-list li{display:flex;gap:10px}.contact-list i{width:16px;margin-top:5px;color:#b9a9ff}
.socials{display:flex;gap:10px;flex-wrap:wrap;margin-top:18px}
.soc{width:38px;height:38px;border-radius:50%;display:grid;place-items:center;background:rgba(255,255,255,.09);color:#fff;font-size:16px;transition:.2s}
.soc:hover{transform:translateY(-2px)}
.soc-facebook:hover{background:#1877f2}.soc-linkedin:hover{background:#0a66c2}.soc-line:hover{background:#06c755}
.soc-whatsapp:hover{background:#25d366}.soc-x:hover{background:#000}.soc-youtube:hover{background:#f00}
.soc-instagram:hover{background:#d6249f}.soc-tiktok:hover{background:#010101}
.foot-bottom{border-top:1px solid rgba(255,255,255,.1);margin-top:48px;padding:20px;display:flex;justify-content:space-between;gap:16px;flex-wrap:wrap;font-size:13px;color:#a7a3c4}
.foot-bottom a{margin-left:14px}
.float{position:fixed;right:18px;bottom:18px;display:flex;flex-direction:column;gap:10px;z-index:60}
.fab{width:52px;height:52px;border-radius:50%;display:grid;place-items:center;color:#fff;font-size:25px;box-shadow:0 8px 20px rgba(0,0,0,.22);transition:.2s}
.fab:hover{transform:scale(1.06)}
.fab-line{background:#06c755}.fab-whatsapp{background:#25d366}
.modal{position:fixed;inset:0;background:rgba(20,14,50,.55);display:none;align-items:center;justify-content:center;padding:20px;z-index:100}
.modal.show{display:flex}
.modal-card{background:#fff;border-radius:18px;width:100%;max-width:580px;max-height:92vh;overflow:auto;padding:30px;position:relative;box-shadow:0 30px 80px rgba(0,0,0,.3)}
.modal-card.sm{max-width:420px}
.modal-card h3{font-size:22px;margin-bottom:4px}
.x{position:absolute;right:14px;top:8px;background:none;border:0;font-size:28px;cursor:pointer;color:var(--muted);line-height:1}
.muted{color:var(--muted);font-size:14px;margin:0 0 6px}
.form label{display:block;font-size:14px;font-weight:600;margin:14px 0 0}
.form input,.form textarea,.form select{display:block;width:100%;margin-top:6px;padding:11px 13px;border:1.5px solid var(--line);border-radius:10px;font:inherit;font-weight:400;background:#fff}
.form input:focus,.form textarea:focus{outline:none;border-color:var(--p)}
.form .check{display:flex;gap:10px;align-items:flex-start;font-weight:400;font-size:13.5px}
.form .check input{width:auto;margin-top:5px}
.form .check a{color:var(--p);text-decoration:underline}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:0 14px}
.form-msg{margin:14px 0 0;padding:10px 12px;border-radius:10px;font-size:14px}
.form-msg.err{background:#fdecec;color:#b42318}.form-msg.ok{background:#ecfdf3;color:#067647}
.form .btn{margin-top:20px}
.divider{display:flex;align-items:center;gap:12px;color:var(--muted);font-size:13px;margin:22px 0 12px}
.divider::before,.divider::after{content:'';flex:1;height:1px;background:var(--line)}
.choose{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:16px}
.choose .drop-item{border:1px solid var(--line)}
.alert-body{text-align:center}
.alert-ico{width:58px;height:58px;border-radius:50%;background:#fff4e5;color:#d97706;display:grid;place-items:center;font-size:24px;margin:0 auto 14px}
.alert-ico.ok{background:#ecfdf3;color:#067647}
.alert-actions{display:flex;gap:10px;justify-content:center;margin-top:20px;flex-wrap:wrap}
body.noscroll{overflow:hidden}
@media(max-width:900px){
 .nav{grid-template-columns:auto 1fr auto}.burger{display:block}.brand{align-items:flex-start}
 .nav-links{display:none;position:absolute;left:0;right:0;top:calc(100% + 8px);background:#fff;flex-direction:column;gap:12px;padding:16px 18px;border-radius:14px;box-shadow:0 20px 40px rgba(20,10,60,.2)}
 .nav.open .nav-links{display:flex}.only-mobile{display:list-item}
 .cards,.steps,.news{grid-template-columns:1fr 1fr}.split{grid-template-columns:1fr}.foot-grid{grid-template-columns:1fr 1fr}
 .drop-menu{width:min(380px,calc(100vw - 40px))}
}
@media(max-width:600px){
 .cards,.steps,.news,.choose,.grid2,.foot-grid{grid-template-columns:1fr}
 .nav-actions .link-login{display:none}.hero{padding-top:130px}
}
</style>
</head>
<body>

{% if c.announcement.enabled and c.announcement.text %}
<div class="annc">{% if c.announcement.link %}<a href="{{ c.announcement.link|safe_href }}">{{ c.announcement.text }} →</a>{% else %}{{ c.announcement.text }}{% endif %}</div>
{% endif %}

<div class="nav-wrap">
  <nav class="nav" id="nav">
    <button class="burger" type="button" aria-label="เมนู" data-toggle-menu><i class="fa-solid fa-bars"></i></button>
    <ul class="nav-links">
      {% for n in c.nav %}<li><a href="{{ n.href|safe_href }}">{{ n.label }}</a></li>{% endfor %}
      <li class="only-mobile"><a href="#login">เข้าสู่ระบบ</a></li>
    </ul>
    <a class="brand" href="#top" aria-label="{{ c.general.site_name }}">
      {% if c.general.logo %}<img src="{{ media_url(c.general.logo) }}" alt="{{ c.general.site_name }}">
      {% else %}<span class="brand-name">{{ c.general.logo_text }}</span><span class="brand-sub">{{ c.general.logo_sub }}</span>{% endif %}
    </a>
    <div class="nav-actions">
      <a href="#login" class="link-login">เข้าสู่ระบบ</a>
      <div class="dropdown" id="regDrop">
        <button type="button" class="btn btn-primary btn-sm" data-toggle-drop aria-haspopup="true">ลงทะเบียน <i class="fa-solid fa-chevron-down" style="font-size:11px"></i></button>
        <div class="drop-menu" role="menu">
          <div class="drop-head">เลือกประเภทผู้ใช้งาน</div>
          {% for r in reg_types %}
          <button type="button" class="drop-item" data-reg="{{ r.code }}" role="menuitem">
            <i class="fa-solid {{ r.icon or 'fa-user' }}"></i><span><b>{{ r.label }}</b><small>{{ r.desc }}</small></span>
          </button>
          {% endfor %}
        </div>
      </div>
    </div>
  </nav>
</div>

<header class="hero" id="top" {% if c.hero.background %}style="--hero-img:url('{{ media_url(c.hero.background) }}')"{% endif %}>
  <div class="hero-body">
    {% if c.hero.badge %}<span class="badge">{{ c.hero.badge }}</span>{% endif %}
    <h1>{{ c.hero.title }}</h1>
    <p class="lead">{{ c.hero.subtitle }}</p>
    <div class="hero-actions">
      {% if c.hero.primary_text %}<a class="btn btn-light" href="{{ c.hero.primary_link|safe_href }}">{{ c.hero.primary_text }}</a>{% endif %}
      {% if c.hero.secondary_text %}<a class="btn btn-ghost" href="{{ c.hero.secondary_link|safe_href }}">{{ c.hero.secondary_text }}</a>{% endif %}
    </div>
    {% if c.hero.note %}<div class="hero-note">{{ c.hero.note }}</div>{% endif %}
  </div>
</header>

<section class="sec sec-soft" id="services">
  <div class="wrap">
    <div class="sec-head"><h2>{{ c.sections.services_title }}</h2><p>{{ c.sections.services_subtitle }}</p></div>
    <div class="cards">
      {% for s in c.services %}
      <article class="card">
        <div class="card-img" style="{% if s.image %}background-image:url('{{ media_url(s.image) }}'){% else %}background:linear-gradient(135deg,{{ s.color1|css_color('#c4b5fd') }},{{ s.color2|css_color('#7c3aed') }}){% endif %}">
          <span class="card-ico"><i class="fa-solid {{ s.icon or 'fa-stethoscope' }}"></i></span>
        </div>
        <div class="card-body">
          <h3>{{ s.title }}</h3><p>{{ s.desc }}</p>
          {% if s.link_text %}<a class="more" href="{{ s.link|safe_href }}">{{ s.link_text }} →</a>{% endif %}
        </div>
      </article>
      {% endfor %}
    </div>
    {% if c.sections.services_button_text %}
    <div class="center"><a class="btn btn-primary" href="{{ c.sections.services_button_link|safe_href }}">{{ c.sections.services_button_text }}</a></div>
    {% endif %}
  </div>
</section>

{% if c.partners %}
<section class="sec" id="partners">
  <div class="wrap">
    <div class="sec-head"><h2>{{ c.sections.partners_title|nl2br }}</h2><p>{{ c.sections.partners_subtitle }}</p></div>
    <div class="tabs" role="tablist">
      {% for p in c.partners %}<button type="button" class="tab {{ 'active' if loop.first }}" data-tab="ptab{{ loop.index0 }}">{{ p.tab }}</button>{% endfor %}
    </div>
    {% for p in c.partners %}
    <div class="tab-panel {{ 'active' if loop.first }}" id="ptab{{ loop.index0 }}">
      <div class="split">
        <div>
          <h3>{{ p.heading|nl2br }}</h3>
          <p>{{ p.desc }}</p>
          <div class="stats">
            {% if p.stat1_value %}<div><b>{{ p.stat1_value }}</b><small>{{ p.stat1_label }}</small></div>{% endif %}
            {% if p.stat2_value %}<div><b>{{ p.stat2_value }}</b><small>{{ p.stat2_label }}</small></div>{% endif %}
          </div>
          {% if p.button_text %}<a class="btn btn-outline" href="{{ p.button_link|safe_href }}">{{ p.button_text }}</a>{% endif %}
        </div>
        <div class="split-img" style="{% if p.image %}background-image:url('{{ media_url(p.image) }}'){% else %}background:linear-gradient(135deg,{{ p.color1|css_color('#c4b5fd') }},{{ p.color2|css_color('#5b3fd6') }}){% endif %}"></div>
      </div>
    </div>
    {% endfor %}
  </div>
</section>
{% endif %}

<section class="sec sec-soft" id="how">
  <div class="wrap">
    <div class="sec-head"><h2>{{ c.sections.steps_title }}</h2><p>{{ c.sections.steps_subtitle }}</p></div>
    <div class="steps">
      {% for s in c.steps %}<div class="step"><div class="step-no">{{ loop.index }}</div><h3>{{ s.title }}</h3><p>{{ s.desc }}</p></div>{% endfor %}
    </div>
  </div>
</section>

{% set yid = c.video.youtube_url|youtube_id %}
{% if c.video.enabled and (yid or c.video.video) %}
<section class="sec" id="video">
  <div class="wrap">
    <div class="sec-head"><h2>{{ c.video.title }}</h2>{% if c.video.subtitle %}<p>{{ c.video.subtitle }}</p>{% endif %}</div>
    <div class="video-box">
      {% if yid %}
      <iframe src="https://www.youtube-nocookie.com/embed/{{ yid }}" title="{{ c.video.title }}" loading="lazy" allowfullscreen allow="accelerometer; clipboard-write; encrypted-media; gyroscope; picture-in-picture"></iframe>
      {% else %}
      <video controls preload="metadata" playsinline {% if c.video.poster %}poster="{{ media_url(c.video.poster) }}"{% endif %}><source src="{{ media_url(c.video.video) }}"></video>
      {% endif %}
    </div>
  </div>
</section>
{% endif %}

{% if c.sections.show_news and c.news %}
<section class="sec sec-soft" id="news">
  <div class="wrap">
    <div class="sec-head"><h2>{{ c.sections.news_title }}</h2></div>
    <div class="news">
      {% for n in c.news %}
      <article class="card">
        {% if n.image %}<div class="news-img" style="background-image:url('{{ media_url(n.image) }}')"></div>{% endif %}
        <div class="card-body" style="padding-top:18px">
          {% if n.date %}<div class="news-date">{{ n.date }}</div>{% endif %}
          <h3>{{ n.title }}</h3><p>{{ n.body|nl2br }}</p>
          {% if n.link %}<a class="more" href="{{ n.link|safe_href }}" target="_blank" rel="noopener">{{ n.link_text or 'อ่านต่อ' }} →</a>{% endif %}
        </div>
      </article>
      {% endfor %}
    </div>
  </div>
</section>
{% endif %}

{% if c.sections.show_docs and c.documents %}
<section class="sec" id="documents">
  <div class="wrap">
    <div class="sec-head"><h2>{{ c.sections.docs_title }}</h2></div>
    <div class="docs">
      {% for d in c.documents if d.file %}
      <div class="doc"><i class="fa-solid fa-file-lines"></i><div><b>{{ d.title }}</b>{% if d.desc %}<small>{{ d.desc }}</small>{% endif %}</div>
        <a class="btn btn-outline btn-sm" href="{{ media_url(d.file) }}"><i class="fa-solid fa-download"></i> ดาวน์โหลด</a></div>
      {% endfor %}
    </div>
  </div>
</section>
{% endif %}

<footer class="footer" id="contact">
  <div class="wrap foot-grid">
    <div>
      <a class="brand" href="#top">{% if c.general.logo %}<img src="{{ media_url(c.general.logo) }}" alt="{{ c.general.site_name }}">{% else %}<span class="brand-name">{{ c.general.logo_text }}</span><span class="brand-sub">{{ c.general.logo_sub }}</span>{% endif %}</a>
      <p>{{ c.footer.about }}</p>
      {% if socials %}<div class="socials">{% for s in socials %}<a class="soc soc-{{ s.key }}" href="{{ s.url }}" target="_blank" rel="noopener" aria-label="{{ s.label }}" title="{{ s.label }}"><i class="fa-brands {{ s.icon }}"></i></a>{% endfor %}</div>{% endif %}
    </div>
    <div>
      <h4>บริการ</h4>
      <ul>{% for n in c.nav %}<li><a href="{{ n.href|safe_href }}">{{ n.label }}</a></li>{% endfor %}<li><a href="#how">ขั้นตอนการใช้งาน</a></li></ul>
    </div>
    <div>
      <h4>ติดต่อเรา</h4>
      <ul class="contact-list">
        {% if c.contact.phone %}<li><i class="fa-solid fa-phone"></i><a href="tel:{{ c.contact.phone|replace(' ', '')|replace('-', '') }}">{{ c.contact.phone }}</a></li>{% endif %}
        {% if c.contact.email %}<li><i class="fa-solid fa-envelope"></i><a href="mailto:{{ c.contact.email }}">{{ c.contact.email }}</a></li>{% endif %}
        {% if c.contact.line_id %}<li><i class="fa-brands fa-line"></i><span>LINE: {{ c.contact.line_id }}</span></li>{% endif %}
        {% if c.contact.address %}<li><i class="fa-solid fa-location-dot"></i><span>{{ c.contact.address|nl2br }}</span></li>{% endif %}
        {% if c.contact.hours %}<li><i class="fa-regular fa-clock"></i><span>{{ c.contact.hours }}</span></li>{% endif %}
      </ul>
    </div>
    <div>
      <h4>เข้าใช้งาน</h4>
      <ul>
        <li><a href="#login">เข้าสู่ระบบ</a></li>
        <li><a href="#register">ลงทะเบียน</a></li>
        <li><a href="#register:clinic">สมัครเป็นพาร์ทเนอร์</a></li>
      </ul>
    </div>
  </div>
  <div class="wrap foot-bottom">
    <span>{{ (c.footer.copyright or '')|replace('{year}', year|string) }}{% if c.footer.emergency_note %} · {{ c.footer.emergency_note }}{% endif %}</span>
    <span>{% if c.footer.privacy_url %}<a href="{{ c.footer.privacy_url|safe_href }}">นโยบายความเป็นส่วนตัว</a>{% endif %}{% if c.footer.terms_url %}<a href="{{ c.footer.terms_url|safe_href }}">ข้อกำหนดการใช้งาน</a>{% endif %}</span>
  </div>
</footer>

{% if c.social.show_floating %}
<div class="float">{% for s in socials if s.key in ('line', 'whatsapp') %}<a class="fab fab-{{ s.key }}" href="{{ s.url }}" target="_blank" rel="noopener" aria-label="แชทผ่าน {{ s.label }}" title="แชทผ่าน {{ s.label }}"><i class="fa-brands {{ s.icon }}"></i></a>{% endfor %}</div>
{% endif %}

<!-- ===== หน้าต่างเข้าสู่ระบบ ===== -->
<div class="modal" id="m-login" aria-hidden="true">
  <div class="modal-card sm">
    <button class="x" type="button" data-close aria-label="ปิด">&times;</button>
    <h3>เข้าสู่ระบบ</h3>
    <p class="muted">ผู้ป่วย แพทย์ คลินิก และร้านยา ใช้บัญชีเดียวกัน</p>
    <form class="form" id="f-login" novalidate>
      <label>User<input name="username" type="text" inputmode="email" autocomplete="username" placeholder="อีเมลที่ใช้ลงทะเบียน" required></label>
      <label>Password<input name="password" type="password" autocomplete="current-password" placeholder="รหัสผ่าน" required></label>
      <div class="form-msg" hidden></div>
      <button class="btn btn-primary btn-block" type="submit">Login</button>
    </form>
    <div class="divider">ยังไม่มีบัญชี?</div>
    <button type="button" class="btn btn-outline btn-block" data-open="m-choose">ลงทะเบียน</button>
  </div>
</div>

<!-- ===== เลือกประเภทการลงทะเบียน ===== -->
<div class="modal" id="m-choose" aria-hidden="true">
  <div class="modal-card">
    <button class="x" type="button" data-close aria-label="ปิด">&times;</button>
    <h3>ลงทะเบียน</h3>
    <p class="muted">เลือกประเภทผู้ใช้งานที่ตรงกับคุณ</p>
    <div class="choose">
      {% for r in reg_types %}
      <button type="button" class="drop-item" data-reg="{{ r.code }}"><i class="fa-solid {{ r.icon or 'fa-user' }}"></i><span><b>{{ r.label }}</b><small>{{ r.desc }}</small></span></button>
      {% endfor %}
    </div>
  </div>
</div>

<!-- ===== สมัครผู้ป่วย ===== -->
<div class="modal" id="m-patient" aria-hidden="true">
  <div class="modal-card sm">
    <button class="x" type="button" data-close aria-label="ปิด">&times;</button>
    <h3>สมัครสมาชิกผู้ป่วย</h3>
    <p class="muted">ลงทะเบียนครั้งเดียว ใช้ได้กับทุกแพทย์และคลินิกในเครือข่าย</p>
    <form class="form" id="f-patient" novalidate>
      <label>ชื่อ-นามสกุล<input name="full_name" maxlength="200" autocomplete="name" required></label>
      <label>อีเมล (ใช้เป็นชื่อผู้ใช้)<input name="email" type="email" maxlength="200" autocomplete="email" required></label>
      <div class="grid2">
        <label>รหัสผ่าน<input name="password" type="password" minlength="8" autocomplete="new-password" required></label>
        <label>ยืนยันรหัสผ่าน<input name="password2" type="password" minlength="8" autocomplete="new-password" required></label>
      </div>
      <label class="check"><input type="checkbox" name="consent"> <span>ข้าพเจ้ายอมรับข้อกำหนดการใช้งาน และยินยอมให้เก็บและใช้ข้อมูลสุขภาพเพื่อการรักษาพยาบาลตาม{% if c.footer.privacy_url %}<a href="{{ c.footer.privacy_url|safe_href }}" target="_blank" rel="noopener">นโยบายความเป็นส่วนตัว</a>{% else %}นโยบายความเป็นส่วนตัว{% endif %} (PDPA)</span></label>
      <div class="form-msg" hidden></div>
      <button class="btn btn-primary btn-block" type="submit">สมัครสมาชิก</button>
    </form>
    <div class="divider">มีบัญชีแล้ว?</div>
    <button type="button" class="btn btn-outline btn-block" data-open="m-login">เข้าสู่ระบบ</button>
  </div>
</div>

<!-- ===== ใบสมัครพาร์ทเนอร์ ===== -->
<div class="modal" id="m-partner" aria-hidden="true">
  <div class="modal-card">
    <button class="x" type="button" data-close aria-label="ปิด">&times;</button>
    <h3 id="partnerTitle">สมัครเป็นพาร์ทเนอร์</h3>
    <p class="muted" id="partnerDesc"></p>
    <form class="form" id="f-partner" novalidate>
      <input type="hidden" name="reg_type">
      <label>ชื่อหน่วยงาน / คลินิก / ร้าน / ชื่อแพทย์<input name="org_name" maxlength="255" required></label>
      <div class="grid2">
        <label>ชื่อผู้ติดต่อ<input name="contact_name" maxlength="255" required></label>
        <label>เบอร์โทร<input name="phone" type="tel" maxlength="20" required></label>
      </div>
      <div class="grid2">
        <label>อีเมล<input name="email" type="email" maxlength="255" required></label>
        <label>จังหวัด<input name="province" maxlength="128"></label>
      </div>
      <label><span id="licenseLabel">เลขที่ใบอนุญาต / ทะเบียน</span><input name="license_no" maxlength="128"></label>
      <label>รายละเอียดเพิ่มเติม<textarea name="message" rows="3" maxlength="3000" placeholder="เช่น จำนวนแพทย์ พื้นที่ให้บริการ เวลาที่สะดวกให้ติดต่อกลับ"></textarea></label>
      <label>แนบเอกสาร (PDF / JPG / PNG ไม่เกิน 10 MB)<input name="document" type="file" accept=".pdf,.jpg,.jpeg,.png"></label>
      <label class="check"><input type="checkbox" name="consent"> <span>ยินยอมให้เก็บและใช้ข้อมูลนี้เพื่อติดต่อกลับและตรวจสอบคุณสมบัติตาม{% if c.footer.privacy_url %}<a href="{{ c.footer.privacy_url|safe_href }}" target="_blank" rel="noopener">นโยบายความเป็นส่วนตัว</a>{% else %}นโยบายความเป็นส่วนตัว{% endif %}</span></label>
      <div class="form-msg" hidden></div>
      <button class="btn btn-primary btn-block" type="submit">ส่งใบสมัคร</button>
    </form>
  </div>
</div>

<!-- ===== กล่องแจ้งเตือน ===== -->
<div class="modal" id="m-alert" aria-hidden="true">
  <div class="modal-card sm alert-body">
    <button class="x" type="button" data-close aria-label="ปิด">&times;</button>
    <div class="alert-ico" id="alertIco"><i class="fa-solid fa-user-plus"></i></div>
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
  const CSRF = document.querySelector('meta[name="csrf-token"]').content;
  const REG = {{ reg_types|tojson }};
  const $ = (s) => document.querySelector(s);
  const drop = $('#regDrop'), nav = $('#nav');

  function openModal(id) {
    document.querySelectorAll('.modal.show').forEach(m => m.classList.remove('show'));
    const m = document.getElementById(id);
    if (!m) return;
    m.classList.add('show');
    document.body.classList.add('noscroll');
    const first = m.querySelector('input:not([type=hidden]):not([type=checkbox]):not([type=file])');
    if (first) setTimeout(() => first.focus(), 60);
  }
  function closeAll() {
    document.querySelectorAll('.modal.show').forEach(m => m.classList.remove('show'));
    document.body.classList.remove('noscroll');
  }
  function msg(form, text, ok) {
    const el = form.querySelector('.form-msg');
    el.textContent = text || '';
    el.className = 'form-msg ' + (ok ? 'ok' : 'err');
    el.hidden = !text;
  }
  function alertBox(title, text, showRegister, success) {
    $('#alertTitle').textContent = title;
    $('#alertText').textContent = text;
    $('#alertReg').hidden = !showRegister;
    $('#alertIco').className = 'alert-ico' + (success ? ' ok' : '');
    $('#alertIco').innerHTML = success ? '<i class="fa-solid fa-check"></i>' : '<i class="fa-solid fa-user-plus"></i>';
    openModal('m-alert');
  }
  function selectReg(code) {
    drop.classList.remove('open');
    const r = REG.find(x => x.code === code);
    if (!r) { openModal('m-choose'); return; }
    if (r.target === 'patient') { msg($('#f-patient'), ''); openModal('m-patient'); return; }
    const f = $('#f-partner');
    f.reset();
    f.elements.reg_type.value = r.code;
    $('#partnerTitle').textContent = 'สมัคร: ' + r.label;
    $('#partnerDesc').textContent = (r.desc ? r.desc + ' · ' : '') + 'ทีมงานจะตรวจสอบข้อมูลและติดต่อกลับภายใน 2 วันทำการ';
    $('#licenseLabel').textContent = r.license_label || 'เลขที่ใบอนุญาต / ทะเบียน';
    msg(f, '');
    openModal('m-partner');
  }
  async function send(url, body, isForm) {
    const opts = { method: 'POST', headers: { 'X-CSRF-Token': CSRF }, body: isForm ? body : JSON.stringify(body) };
    if (!isForm) opts.headers['Content-Type'] = 'application/json';
    try {
      const res = await fetch(url, opts);
      return await res.json();
    } catch (e) {
      return { ok: false, message: 'เชื่อมต่อเซิร์ฟเวอร์ไม่ได้ กรุณาลองใหม่อีกครั้ง' };
    }
  }

  document.addEventListener('click', (e) => {
    if (!e.target.closest('#regDrop')) drop.classList.remove('open');
    const a = e.target.closest('a[href^="#"]');
    if (a) {
      const h = a.getAttribute('href');
      nav.classList.remove('open');
      if (h === '#login') { e.preventDefault(); openModal('m-login'); return; }
      if (h === '#register') { e.preventDefault(); openModal('m-choose'); return; }
      if (h.indexOf('#register:') === 0) { e.preventDefault(); selectReg(h.slice(10)); return; }
      return;
    }
    const reg = e.target.closest('[data-reg]');
    if (reg) { e.preventDefault(); selectReg(reg.dataset.reg); return; }
    const op = e.target.closest('[data-open]');
    if (op) { e.preventDefault(); openModal(op.dataset.open); return; }
    if (e.target.closest('[data-close]') || e.target.classList.contains('modal')) { closeAll(); return; }
    if (e.target.closest('[data-toggle-drop]')) { drop.classList.toggle('open'); return; }
    if (e.target.closest('[data-toggle-menu]')) { nav.classList.toggle('open'); return; }
    const tab = e.target.closest('[data-tab]');
    if (tab) {
      document.querySelectorAll('[data-tab]').forEach(t => t.classList.toggle('active', t === tab));
      document.querySelectorAll('.tab-panel').forEach(p => p.classList.toggle('active', p.id === tab.dataset.tab));
    }
  });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') { closeAll(); drop.classList.remove('open'); } });

  $('#f-login').addEventListener('submit', async (e) => {
    e.preventDefault();
    const f = e.target, b = f.querySelector('button[type=submit]');
    if (!f.username.value.trim() || !f.password.value) { msg(f, 'กรุณากรอก User และ Password'); return; }
    b.disabled = true; msg(f, 'กำลังตรวจสอบ...', true);
    const r = await send('/api/login', { username: f.username.value, password: f.password.value });
    if (r.ok) { msg(f, 'เข้าสู่ระบบสำเร็จ กำลังพาไปยังระบบ...', true); location.href = r.redirect; return; }
    b.disabled = false;
    if (r.code === 'NOT_REGISTERED') { msg(f, ''); alertBox('ยังไม่ได้ลงทะเบียน', r.message, true, false); return; }
    msg(f, r.message || 'เข้าสู่ระบบไม่สำเร็จ');
  });

  $('#f-patient').addEventListener('submit', async (e) => {
    e.preventDefault();
    const f = e.target, b = f.querySelector('button[type=submit]');
    if (f.password.value !== f.password2.value) { msg(f, 'รหัสผ่านทั้งสองช่องไม่ตรงกัน'); return; }
    b.disabled = true; msg(f, 'กำลังสมัครสมาชิก...', true);
    const r = await send('/api/register/patient', {
      full_name: f.full_name.value, email: f.email.value, password: f.password.value, consent: f.consent.checked });
    b.disabled = false;
    if (r.ok && r.redirect) { msg(f, r.message, true); location.href = r.redirect; return; }
    if (r.ok) { f.reset(); alertBox('สมัครสมาชิกสำเร็จ', r.message, false, true); return; }
    msg(f, r.message || 'สมัครไม่สำเร็จ');
  });

  $('#f-partner').addEventListener('submit', async (e) => {
    e.preventDefault();
    const f = e.target, b = f.querySelector('button[type=submit]');
    b.disabled = true; msg(f, 'กำลังส่งใบสมัคร...', true);
    const r = await send('/api/register/partner', new FormData(f), true);
    b.disabled = false;
    if (r.ok) { f.reset(); alertBox('ส่งใบสมัครเรียบร้อย', r.message, false, true); return; }
    msg(f, r.message || 'ส่งใบสมัครไม่สำเร็จ');
  });

  if (location.hash === '#login') openModal('m-login');
  else if (location.hash === '#register') openModal('m-choose');
})();
</script>
</body>
</html>