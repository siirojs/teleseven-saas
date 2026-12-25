"""
Teleseven Persistent Session Gateway (gateway.py)
รองรับการเก็บและกู้คืนสถานะล็อกอินด้วย Signed Cookie (HMAC-SHA256)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Any, Optional
import partner_finance as pf
import brand
from sqlalchemy import text as sa_text
from sqlalchemy.orm import DeclarativeBase
class GBase(DeclarativeBase):
    pass
import streamlit as st
import streamlit.components.v1 as components

COOKIE_NAME = os.getenv("TELESEVEN_SESSION_COOKIE", "t7_session")
SESSION_TTL_SECONDS = int(os.getenv("TELESEVEN_SESSION_TTL", str(7 * 24 * 3600)))  # 7 วัน
_COOKIE_OPS_KEY = "_gw_cookie_ops"
_LOGGED_OUT_KEY = "_gw_logged_out"


def _get_secret(ns: Any = None) -> bytes:
    """ดึง secret key จาก environment variable หรือ namespace"""
    secret = (
        os.getenv("SESSION_SECRET")
        or os.getenv("SECRET_KEY")
        or os.getenv("SSO_SECRET")
        or "teleseven-default-session-secret-change-in-prod"
    )
    if ns is not None:
        if isinstance(ns, dict):
            secret = ns.get("SESSION_SECRET") or ns.get("SECRET_KEY") or secret
        else:
            secret = getattr(ns, "SESSION_SECRET", None) or getattr(ns, "SECRET_KEY", None) or secret
    return str(secret).encode("utf-8")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + padding).encode("ascii"))


def _sign_payload(payload: dict[str, Any], secret: bytes) -> str:
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    body = _b64url_encode(raw)
    sig = hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64url_encode(sig)}"


def _verify_token(token: str, secret: bytes) -> Optional[dict[str, Any]]:
    if not token or "." not in token:
        return None
    try:
        body, sig_b64 = token.split(".", 1)
        expected_sig = hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest()
        actual_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, actual_sig):
            return None
        payload = json.loads(_b64url_decode(body).decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        exp = payload.get("exp", 0)
        if exp and time.time() > float(exp):
            return None
        return payload
    except Exception:
        return None


def _read_cookie(name: str) -> Optional[str]:
    """อ่าน Cookie ผ่าน st.context.cookies (รองรับ Streamlit 1.37+)"""
    try:
        cookies = st.context.cookies
        if cookies and name in cookies:
            return cookies.get(name)
    except Exception:
        pass
    return None


def _queue_cookie_op(action: str, name: str, value: str = "", max_age: int = 0) -> None:
    ops = st.session_state.setdefault(_COOKIE_OPS_KEY, [])
    ops.append({
        "action": action,
        "name": name,
        "value": value,
        "max_age": max_age,
    })


def start_session(ns: Any, ctx: dict[str, Any]) -> None:
    """บันทึก ctx ลง session_state และเข้าคิวเขียน Signed Cookie"""
    if not isinstance(ctx, dict):
        return

    st.session_state["ctx"] = ctx
    st.session_state.pop(_LOGGED_OUT_KEY, None)

    now = int(time.time())
    payload = {
        "ctx": ctx,
        "iat": now,
        "exp": now + SESSION_TTL_SECONDS,
    }
    token = _sign_payload(payload, _get_secret(ns))
    _queue_cookie_op("set", COOKIE_NAME, value=token, max_age=SESSION_TTL_SECONDS)


def end_session(ns: Any) -> None:
    """ล้างสถานะล็อกอินใน session_state และเข้าคิวลบ Cookie"""
    st.session_state.pop("ctx", None)
    st.session_state[_LOGGED_OUT_KEY] = True
    _queue_cookie_op("delete", COOKIE_NAME, value="", max_age=0)


def restore_session(ns: Any) -> Optional[dict[str, Any]]:
    """กู้คืน ctx จาก Cookie หากยังไม่มีใน st.session_state"""
    if st.session_state.get("ctx"):
        return st.session_state["ctx"]

    if st.session_state.get(_LOGGED_OUT_KEY):
        return None

    token = _read_cookie(COOKIE_NAME)
    if not token:
        return None

    payload = _verify_token(token, _get_secret(ns))
    if not payload or not isinstance(payload.get("ctx"), dict):
        return None

    ctx = payload["ctx"]
    st.session_state["ctx"] = ctx
    return ctx


def flush_cookie_ops(on_render: bool = False) -> None:
    """ส่งคำสั่งเขียน/ลบ Cookie ที่ค้างอยู่ในคิวไปยังเบราว์เซอร์"""
    ops = st.session_state.pop(_COOKIE_OPS_KEY, None)
    if not ops:
        return

    secure_attr = "; Secure" if on_render else ""
    js_lines: list[str] = []

    for op in ops:
        name = op.get("name", COOKIE_NAME)
        if op.get("action") == "delete":
            cookie_str = f"{name}=; Path=/; Max-Age=0; SameSite=Lax{secure_attr}"
        else:
            val = op.get("value", "")
            max_age = int(op.get("max_age", SESSION_TTL_SECONDS))
            cookie_str = f"{name}={val}; Path=/; Max-Age={max_age}; SameSite=Lax{secure_attr}"

        js_lines.append(
            f"try {{ window.parent.document.cookie = {json.dumps(cookie_str)}; }} "
            f"catch(e) {{ document.cookie = {json.dumps(cookie_str)}; }}"
        )

    html = "<script>" + "\n".join(js_lines) + "</script>"
    components.html(html, height=0, width=0)

def _patient_form(core) -> None:
    """แบบฟอร์มลงทะเบียนผู้ป่วยทั่วไป"""
    with st.form("gw_patient_reg"):
        full_name = st.text_input("ชื่อ-นามสกุล *")
        email = st.text_input("อีเมล (ใช้เข้าสู่ระบบ) *")
        c1, c2 = st.columns(2)
        pw1 = c1.text_input("รหัสผ่าน (อย่างน้อย 8 ตัว) *", type="password")
        pw2 = c2.text_input("ยืนยันรหัสผ่าน *", type="password")
        submitted = st.form_submit_button("สร้างบัญชีผู้ป่วย", type="primary")

    if not submitted:
        return

    email = (email or "").strip().lower()
    if not full_name.strip() or "@" not in email:
        st.error("กรุณากรอกชื่อ-นามสกุลและอีเมลให้ถูกต้อง")
        return
    if len(pw1 or "") < 8 or pw1 != pw2:
        st.error("รหัสผ่านต้องมีอย่างน้อย 8 ตัวอักษร และพิมพ์ยืนยันให้ตรงกัน")
        return

    from sqlalchemy import select
    with core.db_session() as db:
        exists = db.execute(select(core.User).where(core.User.email == email)).scalar_one_or_none()
        if exists is not None:
            st.error("อีเมลนี้มีบัญชีอยู่แล้ว กรุณาเข้าสู่ระบบ")
            return
        user = core.User(email=email, full_name=full_name.strip(), password_hash=core.hash_password(pw1))
        db.add(user)
        db.flush()
        patient = core.Patient(user_id=user.id)
        db.add(patient)
        db.flush()
        ctx = core.build_ctx(db, user.id, "PATIENT")

    start_session(core, ctx)
    st.switch_page(core.PAGES["portal"])

REG_CLOSED_DEFAULT = 'กำลังปรับปรุงระบบ กรุณาลงทะเบียนภายหลัง'


def registration_status(core) -> tuple[bool, str]:
    """อ่านสวิตช์เปิด-ปิดการลงทะเบียนจากหลังบ้านเว็บไซต์ (ตาราง site_settings ในฐานข้อมูลเดียวกัน)"""
    try:
        with core.db_session() as db:
            row = db.execute(sa_text("SELECT value FROM site_settings WHERE key = 'content'")).first()
        rs = (json.loads(row[0]) if row and row[0] else {}).get('reg_status') or {}
        return bool(rs.get('open', True)), (rs.get('message') or '').strip() or REG_CLOSED_DEFAULT
    except Exception:
        return True, REG_CLOSED_DEFAULT

def _register_view(core) -> None:
    is_open, closed_msg = registration_status(core)
    if not is_open:
        st.warning('🔒 ' + closed_msg)
        _button('เข้าสู่ระบบ (สำหรับผู้มีบัญชีแล้ว)', key='gw_to_login_closed', on_click=_set_mode, args=('login',))
        return

    """หน้าลงทะเบียนผู้ป่วยและพาร์ทเนอร์ทั้ง 9 ประเภท"""
    type_options = {"patient": "ผู้ป่วยทั่วไป"} | {
        k: v["label"] for k, v in pf.PARTNER_TYPES.items()
    }
    qp_type = st.query_params.get("type", "patient")
    if qp_type not in type_options:
        qp_type = "patient"

    keys = list(type_options.keys())
    code = st.selectbox(
        "ประเภทบัญชีที่ต้องการลงทะเบียน",
        keys,
        index=keys.index(qp_type),
        format_func=type_options.get,
        key="gw_reg_type",
    )

    if code == "patient":
        _patient_form(core)
    else:
        ctx = pf.render_partner_registration(core, code)
        if ctx:
            start_session(core, ctx)
            st.switch_page(core.PAGES["account"])

# =============================================================================
# Password Reset (Self-Service Email + Admin One-Time Link, 15-min expiry)
# =============================================================================
import base64
import hashlib
import hmac
import os
import smtplib
import time
from email.message import EmailMessage

RESET_TOKEN_TTL = 900  # 15 นาที


def _reset_secret() -> str:
    return os.environ.get("SESSION_SECRET") or "teleseven-dev-secret-change-me"


def _app_base_url() -> str:
    return os.environ.get("APP_BASE_URL", "https://teleseven-app.onrender.com").rstrip("/")


def _sign_reset(user_id: str, pw_hash: str, exp: int) -> str:
    key = f"{_reset_secret()}:{pw_hash}".encode("utf-8")
    msg = f"{user_id}:{exp}".encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def make_reset_token(user_id: str, pw_hash: str, ttl: int = RESET_TOKEN_TTL) -> str:
    exp = int(time.time()) + ttl
    sig = _sign_reset(user_id, pw_hash, exp)
    raw = f"{user_id}|{exp}|{sig}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def make_reset_link(user_id: str, pw_hash: str) -> str:
    token = make_reset_token(user_id, pw_hash)
    return f"{_app_base_url()}/login?tab=reset&token={token}"


def verify_reset_token(core, token: str):
    """คืน (user_id, email) หากโทเคนถูกต้องและยังไม่หมดอายุ มิฉะนั้นคืน (None, None)"""
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
        user_id, exp_s, sig = raw.split("|", 2)
        exp = int(exp_s)
    except Exception:
        return None, None
    if exp < int(time.time()):
        return None, None

    from sqlalchemy import select
    with core.db_session() as db:
        user = db.execute(select(core.User).where(core.User.id == user_id)).scalar_one_or_none()
        if user is None:
            return None, None
        expected = _sign_reset(user.id, user.password_hash or "", exp)
        if not hmac.compare_digest(sig, expected):
            return None, None
        return user.id, user.email


def send_reset_email(to_email: str, reset_link: str) -> tuple[bool, str]:
    """ส่งอีเมลรีเซ็ตรหัสผ่านผ่าน SMTP (รองรับ Gmail App Password / Brevo / Resend)"""
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip()
    port = int(os.environ.get("SMTP_PORT", "587"))
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "").strip()
    sender = os.environ.get("SMTP_FROM", user).strip()

    if not user or not password:
        return False, "not_configured"

    msg = EmailMessage()
    msg["Subject"] = "ตั้งรหัสผ่านใหม่ — Teleseven"
    msg["From"] = sender
    msg["To"] = to_email
    msg.set_content(
        "สวัสดีครับ\n\n"
        "คุณได้ขอตั้งรหัสผ่านใหม่สำหรับบัญชี Teleseven กรุณาคลิกลิงก์ด้านล่างภายใน 15 นาที:\n"
        f"{reset_link}\n\n"
        "หากคุณไม่ได้เป็นผู้ร้องขอ สามารถเพิกเฉยอีเมลฉบับนี้ได้ครับ\n"
        "— ทีมงาน Teleseven"
    )
    try:
        with smtplib.SMTP(host, port, timeout=15) as server:
            server.starttls()
            server.login(user, password)
            server.send_message(msg)
        return True, "sent"
    except Exception as exc:
        print("SMTP reset email error:", exc)
        return False, str(exc)


def render_reset_password_view(core, token: str) -> None:
    """หน้าตั้งรหัสผ่านใหม่เมื่อผู้ใช้คลิกลิงก์ (?tab=reset&token=...)"""
    st.title("ตั้งรหัสผ่านใหม่")
    st.page_link(core.PAGES["login"], label="← กลับไปหน้าเข้าสู่ระบบ")

    if not token:
        st.error("ลิงก์ตั้งรหัสผ่านไม่ถูกต้อง กรุณาขอลิงก์ใหม่อีกครั้ง")
        return

    user_id, email = verify_reset_token(core, token)
    if not user_id:
        st.error("ลิงก์นี้หมดอายุแล้ว หรือถูกใช้งานไปแล้ว กรุณาขอลิงก์ตั้งรหัสผ่านใหม่อีกครั้ง")
        return

    st.info(f"กำลังตั้งรหัสผ่านใหม่สำหรับบัญชี: **{email}**")
    with st.form("gw_reset_pw_form"):
        pw1 = st.text_input("รหัสผ่านใหม่ (อย่างน้อย 8 ตัวอักษร) *", type="password")
        pw2 = st.text_input("ยืนยันรหัสผ่านใหม่ *", type="password")
        submitted = st.form_submit_button("บันทึกรหัสผ่านใหม่", type="primary")

    if not submitted:
        return
    if len(pw1 or "") < 8 or pw1 != pw2:
        st.error("รหัสผ่านต้องมีอย่างน้อย 8 ตัวอักษร และพิมพ์ยืนยันให้ตรงกัน")
        return

    from sqlalchemy import select
    with core.db_session() as db:
        user = db.execute(select(core.User).where(core.User.id == user_id)).scalar_one_or_none()
        if user is None:
            st.error("ไม่พบบัญชีผู้ใช้")
            return
        user.password_hash = core.hash_password(pw1)
        core.audit(db, user.id, None, "PASSWORD_RESET", "user", user.id, email)

    st.success("เปลี่ยนรหัสผ่านเรียบร้อยแล้ว กรุณาเข้าสู่ระบบด้วยรหัสผ่านใหม่ครับ")
    st.page_link(core.PAGES["login"], label="ไปที่หน้าเข้าสู่ระบบ")

def render_forgot_password_box(core) -> None:
    """กล่อง 'ลืมรหัสผ่าน?' แสดงใต้ฟอร์มล็อกอิน (Self-Service ทางอีเมล)"""
    msg_type, msg_text = None, None
    with st.expander("ลืมรหัสผ่าน?"):
        with st.form("gw_forgot_pw_form"):
            email = st.text_input("กรอกอีเมลที่ใช้สมัครสมาชิก")
            go = st.form_submit_button("ส่งลิงก์ตั้งรหัสผ่านใหม่ทางอีเมล")

        if go:
            email = (email or "").strip().lower()
            if "@" not in email:
                msg_type, msg_text = "error", "กรุณากรอกรูปแบบอีเมลให้ถูกต้อง"
            else:
                from sqlalchemy import select
                with core.db_session() as db:
                    user = db.execute(select(core.User).where(core.User.email == email)).scalar_one_or_none()
                    link = make_reset_link(user.id, user.password_hash or "") if user is not None else None

                if link:
                    ok, reason = send_reset_email(email, link)
                    if not ok and reason == "not_configured":
                        msg_type, msg_text = "warning", "ระบบส่งอีเมลอัตโนมัติยังไม่เปิดใช้งาน กรุณาติดต่อเจ้าหน้าที่เพื่อขอลิงก์ตั้งรหัสผ่านใหม่ครับ"

                if msg_type is None:
                    msg_type = "success"
                    msg_text = (
                        "📧 ระบบได้ส่งลิงก์สำหรับตั้งรหัสผ่านใหม่ไปยังอีเมลของท่านเรียบร้อยแล้ว "
                        "(หากอีเมลนี้ลงทะเบียนอยู่ในระบบ)\n\n"
                        "• กรุณาตรวจสอบกล่องจดหมายขาเข้า (Inbox) รวมถึงโฟลเดอร์จดหมายขยะ (Spam/Junk)\n"
                        "• ลิงก์มีอายุการใช้งาน **15 นาที** และใช้ได้เพียงครั้งเดียว\n"
                        "• หากไม่ได้รับอีเมลภายใน 5 นาที กรุณาติดต่อทีมงาน Teleseven เพื่อขอรับลิงก์ใหม่ครับ"
                    )

    if msg_type == "error":
        st.error(msg_text)
    elif msg_type == "warning":
        st.warning(msg_text)
    elif msg_type == "success":
        st.success(msg_text)

def render_admin_password_reset(core, ctx: dict) -> None:
    """เครื่องมือสร้างลิงก์ตั้งรหัสผ่านใหม่ (เฉพาะ Platform Admin)"""
    if ctx.get("role") != "SUPER_ADMIN":
        return

    with st.expander("🔑 สร้างลิงก์ตั้งรหัสผ่านใหม่ให้ผู้ใช้ (กรณีลืมรหัสผ่าน)"):
        st.caption("ลิงก์มีอายุ 15 นาที และใช้ได้ครั้งเดียว แอดมินจะไม่รู้รหัสผ่านใหม่ของผู้ใช้")
        with st.form("gw_admin_reset_form"):
            target_email = st.text_input("อีเมลผู้ใช้ที่ต้องการรีเซ็ต")
            also_email = st.checkbox("ส่งลิงก์ไปที่อีเมลผู้ใช้ด้วย (หากตั้งค่า SMTP แล้ว)", value=False)
            go = st.form_submit_button("สร้างลิงก์ตั้งรหัสผ่านใหม่", type="primary")

        if not go:
            return
        target_email = (target_email or "").strip().lower()
        if "@" not in target_email:
            st.error("กรุณากรอกอีเมลให้ถูกต้อง")
            return

        from sqlalchemy import select
        with core.db_session() as db:
            user = db.execute(select(core.User).where(core.User.email == target_email)).scalar_one_or_none()
            if user is None:
                st.error("ไม่พบบัญชีผู้ใช้ที่มีอีเมลนี้ในระบบ")
                return
            link = make_reset_link(user.id, user.password_hash or "")
            core.audit(db, ctx["user_id"], None, "ADMIN_RESET_LINK", "user", user.id, target_email)

        st.success(f"สร้างลิงก์สำหรับ **{target_email}** เรียบร้อย (หมดอายุใน 15 นาที) คัดลอกส่งให้ผู้ใช้ได้เลย:")
        st.code(link, language="text")
        if also_email:
            ok, reason = send_reset_email(target_email, link)
            if ok:
                st.info("ส่งอีเมลให้ผู้ใช้เรียบร้อยแล้ว")
            else:
                st.warning(f"ยังส่งอีเมลไม่ได้ ({reason}) กรุณาคัดลอกลิงก์ด้านบนส่งให้ผู้ใช้แทน")

# =============================================================================
# Production Super Admin Bootstrap (Render / AWS Thailand Ready)
# =============================================================================
import uuid


def ensure_super_admin(core) -> bool:
    """สร้างหรืออัปเกรดบัญชี SUPER_ADMIN จาก Environment Variables ตอนเปิดระบบ"""
    email = (os.environ.get("SUPER_ADMIN_EMAIL") or "").strip().lower()
    password = (os.environ.get("SUPER_ADMIN_PASSWORD") or "").strip()
    full_name = (os.environ.get("SUPER_ADMIN_NAME") or "Platform Super Admin").strip()
    force_reset = os.environ.get("SUPER_ADMIN_FORCE_RESET", "0").strip() == "1"

    if not email or not password:
        return False

    from sqlalchemy import select
    user_cols = {c.name for c in core.User.__table__.columns}

    with core.db_session() as db:
        user = db.execute(
            select(core.User).where(core.User.email == email)
        ).scalar_one_or_none()

        if user is None:
            kwargs = {
                "email": email,
                "password_hash": core.hash_password(password),
            }
            if "id" in user_cols:
                kwargs["id"] = str(uuid.uuid4())
            if "role" in user_cols:
                kwargs["role"] = "SUPER_ADMIN"
            if "full_name" in user_cols:
                kwargs["full_name"] = full_name
            elif "name" in user_cols:
                kwargs["name"] = full_name
            if "is_active" in user_cols:
                kwargs["is_active"] = True
            if "status" in user_cols:
                kwargs["status"] = "ACTIVE"

            user = core.User(**kwargs)
            db.add(user)
            return True

        # กรณีมีบัญชีอีเมลนี้อยู่แล้ว: อัปเกรดสิทธิ์ให้เป็น SUPER_ADMIN
        changed = False
        if "role" in user_cols and getattr(user, "role", None) != "SUPER_ADMIN":
            user.role = "SUPER_ADMIN"
            changed = True
        if "is_active" in user_cols and not getattr(user, "is_active", True):
            user.is_active = True
            changed = True
        if force_reset:
            user.password_hash = core.hash_password(password)
            changed = True
        return changed
