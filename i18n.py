# =============================================================================
# i18n.py — ระบบหลายภาษา (Multilingual) สำหรับ Teleseven
#   ใช้ร่วมกันได้ทั้ง Streamlit (app.py) และ Flask (website/server.py)
#   ไม่มี dependency ภายนอก · รองรับ fallback อัตโนมัติ · ปลอดภัยเมื่อขาด key/placeholder
# =============================================================================
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

LOCALES_DIR = Path(__file__).resolve().parent / 'locales'
SUPPORTED_LANGS: dict[str, str] = {
    'th': 'ไทย',
    'en': 'English',
}
DEFAULT_LANG = 'th'
COOKIE_NAME = 't7_lang'
SESSION_KEY = 't7_lang'

_LOCK = threading.Lock()
_CACHE: dict[str, tuple[int, dict[str, Any]]] = {}


class _SafeFormatDict(dict):
    """ป้องกัน KeyError หากข้อความแปลขาดหรือเกินตัวแปร {var}"""

    def __missing__(self, key: str) -> str:
        return '{' + key + '}'


# =============================================================================
# 1. โหลดไฟล์คำแปล (แคชตามเวลาแก้ไขไฟล์ แก้ JSON แล้วเห็นผลทันที)
# =============================================================================
def normalize_lang(lang: str | None) -> str:
    code = (lang or '').strip().lower().split('-')[0].split('_')[0]
    return code if code in SUPPORTED_LANGS else DEFAULT_LANG


def _load_locale(lang: str) -> dict[str, Any]:
    code = normalize_lang(lang)
    path = LOCALES_DIR / f'{code}.json'
    if not path.exists():
        return {}
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return {}

    with _LOCK:
        cached = _CACHE.get(code)
        if cached and cached[0] == mtime:
            return cached[1]
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        _CACHE[code] = (mtime, data)
        return data


def reload_locales() -> None:
    """ล้างแคชไฟล์ภาษาทั้งหมด (ใช้กรณีบังคับโหลดใหม่)"""
    with _LOCK:
        _CACHE.clear()


def _lookup(data: dict[str, Any], key: str) -> Any:
    cur: Any = data
    for part in key.split('.'):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


# =============================================================================
# 2. อ่าน/ตั้งค่าภาษา (รองรับทั้ง Streamlit และ Flask)
# =============================================================================
def get_lang() -> str:
    """อ่านรหัสภาษาปัจจุบันของ Streamlit (?lang= -> session_state -> DEFAULT_LANG)"""
    try:
        import streamlit as st
        qp = (st.query_params.get('lang') or '').strip().lower()
        if qp in SUPPORTED_LANGS:
            st.session_state[SESSION_KEY] = qp
        cur = st.session_state.get(SESSION_KEY, DEFAULT_LANG)
        return normalize_lang(cur)
    except Exception:
        return DEFAULT_LANG


def set_lang(lang: str) -> str:
    """ตั้งค่าภาษาใน Streamlit session_state และ query_params"""
    code = normalize_lang(lang)
    try:
        import streamlit as st
        st.session_state[SESSION_KEY] = code
        st.query_params['lang'] = code
    except Exception:
        pass
    return code


def t(key: str, lang: str | None = None, default: str | None = None, **kwargs: Any) -> str:
    """
    แปลข้อความตาม key แบบจุด เช่น:
      t('nav.home')
      t('common.greeting', name='สมชาย')
      t('status.CONFIRMED', lang='en', default='ยืนยันแล้ว')
    """
    code = normalize_lang(lang) if lang else get_lang()
    val = _lookup(_load_locale(code), key)
    if val is None and code != DEFAULT_LANG:
        val = _lookup(_load_locale(DEFAULT_LANG), key)
    if not isinstance(val, str):
        val = default if default is not None else key
    if kwargs:
        return val.format_map(_SafeFormatDict(kwargs))
    return val


def label(group: str, code: str | None, fallback_map: dict[str, str] | None = None,
          lang: str | None = None) -> str:
    """
    ตัวช่วยแปลง Code ในฐานข้อมูล (เช่น STATUS_LABEL, ROLE_LABEL, MODE_LABEL)
    ให้ค่อยๆ ย้ายไปใช้ไฟล์ JSON ได้โดยไม่กระทบโค้ดเดิม
    """
    if not code:
        return '-'
    fallback = (fallback_map or {}).get(code, code)
    return t(f'{group}.{code}', lang=lang, default=fallback)


def append_lang(url: str, lang: str | None = None) -> str:
    """แนบ ?lang=... เข้ากับลิงก์ข้ามโดเมน/SSO โดยไม่ทำลาย query เดิมหรือ #fragment"""
    if not url:
        return url
    code = normalize_lang(lang) if lang else get_lang()
    parsed = urlparse(url)
    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != 'lang']
    params.append(('lang', code))
    return urlunparse(parsed._replace(query=urlencode(params)))


# =============================================================================
# 3. ตัวช่วยฝั่ง Streamlit (app.py)
# =============================================================================
def render_lang_switcher(key: str = 't7_lang_sel', compact: bool = False) -> None:
    """ปุ่มสลับภาษาสำหรับวางใน Sidebar หรือส่วนหัวของ Streamlit"""
    import streamlit as st
    cur = get_lang()
    codes = list(SUPPORTED_LANGS.keys())
    chosen = st.selectbox(
        '🌐 Language / ภาษา',
        codes,
        index=codes.index(cur),
        format_func=SUPPORTED_LANGS.get,
        key=key,
        label_visibility='collapsed' if compact else 'visible',
    )
    if chosen != cur:
        set_lang(chosen)
        st.rerun()


# =============================================================================
# 4. ตัวช่วยฝั่ง Flask (website/server.py)
# =============================================================================
def flask_lang(req: Any) -> str:
    """อ่านภาษาสำหรับ Flask: ?lang= -> cookie t7_lang -> Accept-Language -> DEFAULT_LANG"""
    q = (req.args.get('lang') or '').strip().lower()
    if q in SUPPORTED_LANGS:
        return q
    c = (req.cookies.get(COOKIE_NAME) or '').strip().lower()
    if c in SUPPORTED_LANGS:
        return c
    try:
        best = req.accept_languages.best_match(list(SUPPORTED_LANGS.keys()))
        if best in SUPPORTED_LANGS:
            return best
    except Exception:
        pass
    return DEFAULT_LANG


def init_flask(app: Any) -> None:
    """
    ลงทะเบียนกับ Flask app ใน website/server.py เพียงบรรทัดเดียว:
        import i18n
        i18n.init_flask(app)
    จากนั้นในไฟล์ HTML (Jinja2) เรียกใช้ {{ t('nav.home') }} และ {{ lang }} ได้ทันที
    """
    from flask import g, request

    @app.before_request
    def _i18n_before_request():
        g.lang = flask_lang(request)

    @app.after_request
    def _i18n_after_request(resp):
        q = (request.args.get('lang') or '').strip().lower()
        if q in SUPPORTED_LANGS:
            resp.set_cookie(COOKIE_NAME, q, max_age=60 * 60 * 24 * 365, samesite='Lax')
        return resp

    @app.context_processor
    def _i18n_context():
        cur = getattr(g, 'lang', DEFAULT_LANG)
        return {
            'lang': cur,
            'SUPPORTED_LANGS': SUPPORTED_LANGS,
            't': lambda key, default=None, **kw: t(key, lang=cur, default=default, **kw),
            'append_lang': lambda url: append_lang(url, lang=cur),
        }


# =============================================================================
# 5. ทดสอบตรรกะพื้นฐาน (รันตรง: python3 i18n.py)
# =============================================================================
def _self_test() -> None:
    assert normalize_lang('EN-US') == 'en'
    assert normalize_lang('jp') == DEFAULT_LANG
    assert t('__missing__.key', lang='en', default='Fallback') == 'Fallback'
    assert t('__missing__.fmt', lang='en', default='Hello {name} {extra}', name='Teleseven') == 'Hello Teleseven {extra}'
    assert append_lang('https://www.teleseven.org/#partners:0', 'en') == 'https://www.teleseven.org/?lang=en#partners:0'
    assert append_lang('/login?tab=register&lang=th', 'en') == '/login?tab=register&lang=en'
    assert label('status', 'UNKNOWN_CODE', {'UNKNOWN_CODE': 'ไม่ทราบสถานะ'}, lang='th') == 'ไม่ทราบสถานะ'
    print('i18n._self_test() PASSED')


if __name__ == '__main__':
    _self_test()
