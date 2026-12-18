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


def _register_view(core) -> None:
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
