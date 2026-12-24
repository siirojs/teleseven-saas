# =============================================================================
# vdo_call.py — ระบบ VDO Call: ห้องพักคอย (Waiting Room) + ห้องตรวจ (Examination Room)
# ใช้ LiveKit แบบ Self-hosted (Apache-2.0 ฟรี 100%) · วิดีโอวิ่งผ่านเซิร์ฟเวอร์ของบริษัทเท่านั้น
#
#   /vdo?appt=<id>      ผู้ป่วย / แพทย์ / เจ้าหน้าที่คลินิก ที่มีสิทธิ์ในนัดนั้น
#   /vdo?invite=<code>  ญาติหรือล่ามที่ได้รับลิงก์เชิญ (ไม่ต้องมีบัญชี ต้องรอแพทย์กดรับ)
# ไฟล์นี้ไม่ import app.py — app.py ส่งทุกอย่างมาให้ผ่านตัวแปร core
# =============================================================================
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import jwt
import requests
import streamlit as st
import streamlit.components.v1 as components
from sqlalchemy import Boolean, Column, DateTime, Integer, String, UniqueConstraint, func, select, update
from sqlalchemy.orm import DeclarativeBase


def _flag(name: str, default: bool) -> bool:
    return os.getenv(name, '1' if default else '0').strip().lower() in ('1', 'true', 'yes', 'on')


LIVEKIT_URL = (os.getenv('LIVEKIT_URL') or '').strip().rstrip('/')
API_KEY = (os.getenv('LIVEKIT_API_KEY') or '').strip()
API_SECRET = (os.getenv('LIVEKIT_API_SECRET') or '').strip()
ENABLED = bool(LIVEKIT_URL and API_KEY and API_SECRET)
HTTP_URL = LIVEKIT_URL.replace('wss://', 'https://', 1).replace('ws://', 'http://', 1)
CALL_PAGE = (os.getenv('VDO_CALL_PAGE') or HTTP_URL + '/call').rstrip('/') + '/'
APP_PUBLIC_URL = (os.getenv('APP_PUBLIC_URL') or 'https://app.teleseven.org').rstrip('/')
EMBED = _flag('VDO_EMBED', True)
RECORDING = _flag('VDO_RECORDING', True)
OPEN_BEFORE = int(os.getenv('VDO_OPEN_BEFORE_MIN', '30'))
HOST_BEFORE = int(os.getenv('VDO_HOST_BEFORE_MIN', '60'))
CLOSE_AFTER = int(os.getenv('VDO_CLOSE_AFTER_MIN', '120'))
MAX_GUESTS = int(os.getenv('VDO_MAX_GUESTS', '4'))
TOKEN_TTL = 3 * 3600
POLL = 4
ONLINE_SEC = 15
ROOM_HEIGHT = 620

ROLES = {'DOCTOR': 'แพทย์', 'PATIENT': 'ผู้ป่วย', 'RELATIVE': 'ญาติ / ผู้ดูแล', 'INTERPRETER': 'ล่าม',
         'STAFF': 'เจ้าหน้าที่คลินิก'}
HOST_ROLES = ('DOCTOR', 'STAFF')
GUEST_ROLES = ('RELATIVE', 'INTERPRETER')
MODES = {'ONE_TO_ONE': 'ตัวต่อตัว (แพทย์ 1 : ผู้ป่วย 1)', 'GROUP': 'กลุ่ม (ญาติ ล่าม หรือเจ้าหน้าที่เข้าร่วมได้)'}
MEDIA = {'VIDEO': 'video', 'VOICE': 'audio', 'CHAT': 'chat'}


# =============================================================================
# 1. ตาราง (app.py สร้างให้ใน get_db())
# =============================================================================
def _uid() -> str:
    return uuid.uuid4().hex


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _hash(code: str) -> str:
    return hashlib.sha256((code or '').encode()).hexdigest()


def _clean(v, n: int = 60) -> str:
    return re.sub(r'[<>"`]', '', ' '.join(str(v or '').split()))[:n]


class VBase(DeclarativeBase):
    pass


class VcSession(VBase):
    __tablename__ = 'vc_sessions'
    id = Column(String(32), primary_key=True, default=_uid)
    appointment_id = Column(String(32), unique=True, index=True, nullable=False)
    tenant_id = Column(String(32), index=True)
    room_name = Column(String(64), unique=True, nullable=False)
    mode = Column(String(12), default='ONE_TO_ONE')
    max_guests = Column(Integer, default=2)
    status = Column(String(10), default='OPEN', index=True)
    opened_by = Column(String(32))
    started_at = Column(DateTime)
    ended_at = Column(DateTime)
    ended_by = Column(String(32))
    rec_status = Column(String(10), default='')
    egress_id = Column(String(64))
    rec_path = Column(String(255))
    rec_started_at = Column(DateTime)
    rec_stopped_at = Column(DateTime)
    created_at = Column(DateTime, default=_now)


class VcParticipant(VBase):
    __tablename__ = 'vc_participants'
    id = Column(String(32), primary_key=True, default=_uid)
    session_id = Column(String(32), index=True, nullable=False)
    identity = Column(String(64), nullable=False)
    user_id = Column(String(32))
    invite_id = Column(String(32))
    display_name = Column(String(120))
    role = Column(String(12), nullable=False)
    status = Column(String(10), default='WAITING', index=True)
    consent_at = Column(DateTime)
    record_consent = Column(Boolean, default=False)
    record_consent_at = Column(DateTime)
    joined_at = Column(DateTime, default=_now)
    admitted_at = Column(DateTime)
    admitted_by = Column(String(32))
    last_seen = Column(DateTime)
    __table_args__ = (UniqueConstraint('session_id', 'identity', name='uq_vc_participant'),)


class VcInvite(VBase):
    __tablename__ = 'vc_invites'
    id = Column(String(32), primary_key=True, default=_uid)
    session_id = Column(String(32), index=True, nullable=False)
    code_hash = Column(String(64), unique=True, nullable=False)
    role = Column(String(12), default='RELATIVE')
    note = Column(String(120))
    max_uses = Column(Integer, default=1)
    uses = Column(Integer, default=0)
    expires_at = Column(DateTime)
    revoked = Column(Boolean, default=False)
    created_by = Column(String(32))
    created_at = Column(DateTime, default=_now)


def _p(p: VcParticipant) -> dict:
    return {'id': p.id, 'identity': p.identity, 'name': p.display_name, 'role': p.role, 'status': p.status,
            'rec': bool(p.record_consent), 'last_seen': p.last_seen, 'user_id': p.user_id}


def _s(s: VcSession) -> dict:
    return {'id': s.id, 'room': s.room_name, 'mode': s.mode, 'max_guests': s.max_guests, 'status': s.status,
            'rec_status': s.rec_status or '', 'rec_path': s.rec_path or '', 'appointment_id': s.appointment_id,
            'tenant_id': s.tenant_id}


def _online(p: dict) -> bool:
    return bool(p['last_seen']) and p['last_seen'] >= _now() - timedelta(seconds=ONLINE_SEC)


# =============================================================================
# 2. LiveKit: Access token และ Server API (Twirp)
# =============================================================================
def _jwt(identity: str, name: str, grants: dict, metadata: str = '', ttl: int = TOKEN_TTL) -> str:
    now = int(time.time())
    claims = {'iss': API_KEY, 'sub': identity, 'nbf': now - 10, 'exp': now + ttl, 'jti': secrets.token_hex(8),
              'video': grants}
    if name:
        claims['name'] = name
    if metadata:
        claims['metadata'] = metadata
    tok = jwt.encode(claims, API_SECRET, algorithm='HS256')
    return tok if isinstance(tok, str) else tok.decode()


def _join_token(room: str, p: dict) -> str:
    """เก็บ token ไว้ใน session ไม่ให้หน้าวิดีโอโหลดใหม่ทุกครั้งที่หน้าเว็บรีเฟรช"""
    key = 'vc_tok_' + p['id']
    hit = st.session_state.get(key)
    if hit and hit[2] == room and hit[1] - time.time() > 1800:
        return hit[0]
    grants = {'room': room, 'roomJoin': True, 'canPublish': True, 'canSubscribe': True, 'canPublishData': True,
              'canUpdateOwnMetadata': False}
    meta = json.dumps({'role': p['role'], 'label': ROLES.get(p['role'], '')}, ensure_ascii=False)
    tok = _jwt(p['identity'], p['name'], grants, meta)
    st.session_state[key] = (tok, time.time() + TOKEN_TTL, room)
    return tok


def _api(service: str, method: str, body: dict, room: str = '') -> tuple[dict | None, str]:
    if not ENABLED:
        return None, 'ยังไม่ได้ตั้งค่าเซิร์ฟเวอร์วิดีโอ'
    grants = {'roomAdmin': True, 'roomCreate': True, 'roomList': True, 'roomRecord': True}
    if room:
        grants['room'] = room
    try:
        r = requests.post(f'{HTTP_URL}/twirp/livekit.{service}/{method}', json=body, timeout=(3, 15),
                          headers={'Authorization': 'Bearer ' + _jwt('teleseven-backend', '', grants, ttl=600)})
    except requests.RequestException as exc:
        print('LiveKit API error:', method, exc.__class__.__name__)
        return None, 'เชื่อมต่อเซิร์ฟเวอร์วิดีโอไม่ได้'
    if r.status_code >= 400:
        print('LiveKit API', method, r.status_code, r.text[:300])
        return None, f'เซิร์ฟเวอร์วิดีโอตอบกลับข้อผิดพลาด (รหัส {r.status_code})'
    try:
        return r.json(), ''
    except ValueError:
        return {}, ''


@st.cache_data(ttl=30, show_spinner=False)
def server_online() -> bool:
    if not ENABLED:
        return False
    try:
        return requests.get(HTTP_URL, timeout=3).status_code < 500
    except requests.RequestException:
        return False


# =============================================================================
# 3. สิทธิ์และช่วงเวลาเข้าห้อง
# =============================================================================
def _appt_info(core, db, appt) -> dict:
    patient = db.get(core.Patient, appt.patient_id)
    pu = db.get(core.User, patient.user_id) if patient else None
    prov = db.get(core.Provider, appt.provider_id)
    du = db.get(core.User, prov.user_id) if prov else None
    tenant = db.get(core.Tenant, appt.tenant_id)
    return {'id': appt.id, 'starts_at': appt.starts_at, 'mode': appt.consult_mode, 'status': appt.status,
            'patient': (pu.full_name if pu else '') or '-', 'doctor': (du.full_name if du else '') or '-',
            'tenant': tenant.name if tenant else '-', 'symptoms': appt.symptoms or ''}


def _resolve_role(core, db, ctx: dict, appt) -> str | None:
    portal = core.ROLE_PORTAL.get(ctx['role'])
    if portal == 'PATIENT':
        pt = db.execute(select(core.Patient).where(core.Patient.user_id == ctx['user_id'])).scalars().first()
        return 'PATIENT' if pt is not None and pt.id == appt.patient_id else None
    if portal == 'DOCTOR':
        prov = db.execute(select(core.Provider).where(core.Provider.user_id == ctx['user_id'])).scalars().first()
        return 'DOCTOR' if prov is not None and prov.id == appt.provider_id else None
    if ctx['role'] == 'CLINIC_OWNER' and ctx['tenant_id'] == appt.tenant_id:
        return 'STAFF'
    return None


def _window(core, info: dict, role: str) -> tuple[bool, str]:
    if info['status'] != 'CONFIRMED':
        return False, 'นัดนี้ไม่อยู่ในสถานะที่เข้าห้องตรวจได้ (ตรวจเสร็จแล้ว ยกเลิก หรือบันทึกว่าไม่มาตามนัด)'
    now, start = core.utc_now(), info['starts_at']
    before = HOST_BEFORE if role in HOST_ROLES else OPEN_BEFORE
    if now < start - timedelta(minutes=before):
        return False, f'ห้องตรวจจะเปิดให้เข้าได้ตั้งแต่ {core.fmt_dt(start - timedelta(minutes=before))} น.'
    if now > start + timedelta(minutes=CLOSE_AFTER):
        return False, 'เลยช่วงเวลาเข้าห้องตรวจของนัดนี้แล้ว กรุณาติดต่อคลินิกเพื่อเลื่อนนัด'
    return True, ''


def _session(db, appt) -> VcSession:
    s = db.execute(select(VcSession).where(VcSession.appointment_id == appt.id)).scalar_one_or_none()
    if s is None:
        s = VcSession(appointment_id=appt.id, tenant_id=appt.tenant_id, room_name='t7-' + appt.id,
                      mode='ONE_TO_ONE', max_guests=min(2, MAX_GUESTS), status='OPEN')
        db.add(s)
        db.flush()
    return s


def _flow(core, ctx, appt_id: str, *actions: str) -> None:
    """อัปเดตสถานะในตารางนัด (เช็กอิน / เริ่มตรวจ) ถ้าทำไม่ได้ก็ไม่ให้การเข้าห้องล้มเหลว"""
    for action in actions:
        try:
            core.da.act_flow(core, ctx, appt_id, action)
        except Exception as exc:
            print('vdo act_flow', action, exc)


# =============================================================================
# 4. การทำรายการ
# =============================================================================
def enter_as_user(core, ctx: dict, appt_id: str, role: str) -> tuple[str, dict, bool]:
    with core.db_session() as db:
        appt = db.get(core.Appointment, appt_id)
        s = _session(db, appt)
        ident = 'u-' + ctx['user_id']
        p = db.execute(select(VcParticipant).where(VcParticipant.session_id == s.id,
                                                   VcParticipant.identity == ident)).scalar_one_or_none()
        new = p is None
        if new:
            p = VcParticipant(session_id=s.id, identity=ident, user_id=ctx['user_id'],
                              display_name=_clean(ctx['full_name'], 80), role=role, consent_at=_now(),
                              status='ADMITTED' if role in HOST_ROLES else 'WAITING')
            db.add(p)
            db.flush()
            core.audit(db, ctx['user_id'], appt.tenant_id, 'VC_ENTER_' + role, 'appointment', appt.id)
        elif role not in HOST_ROLES and p.status == 'LEFT':
            p.status = 'WAITING'
        if role in HOST_ROLES:
            p.status = 'ADMITTED'
            if role == 'DOCTOR' and not s.started_at:
                s.started_at, s.opened_by = _now(), ctx['user_id']
        p.last_seen = _now()
        return s.id, _p(p), new


def admit(core, ctx: dict, pid: str) -> tuple[bool, str]:
    with core.db_session() as db:
        p = db.get(VcParticipant, pid)
        s = db.get(VcSession, p.session_id) if p else None
        if p is None or p.status != 'WAITING' or s.status == 'ENDED':
            return False, 'สถานะเปลี่ยนไปแล้ว'
        if p.role in GUEST_ROLES:
            if s.mode != 'GROUP':
                return False, 'ห้องนี้เป็นแบบตัวต่อตัว เปลี่ยนเป็นแบบกลุ่มก่อนรับญาติหรือล่าม'
            n = db.execute(select(func.count()).select_from(VcParticipant).where(
                VcParticipant.session_id == s.id, VcParticipant.role.in_(GUEST_ROLES),
                VcParticipant.status == 'ADMITTED')).scalar_one()
            if n >= s.max_guests:
                return False, f'ห้องนี้รับญาติหรือล่ามได้สูงสุด {s.max_guests} คน'
        if s.rec_status == 'ACTIVE' and not p.record_consent:
            return False, 'กำลังบันทึกวิดีโออยู่ ผู้ร่วมรายนี้ไม่ยินยอมให้บันทึก กรุณาหยุดบันทึกก่อน'
        p.status, p.admitted_at, p.admitted_by = 'ADMITTED', _now(), ctx['user_id']
        appt_id, role, name = s.appointment_id, p.role, p.display_name
        core.audit(db, ctx['user_id'], s.tenant_id, 'VC_ADMIT_' + role, 'vc_session', s.id, name)
    if role == 'PATIENT':
        _flow(core, ctx, appt_id, 'CHECK_IN', 'START')
    return True, f'รับ {name} เข้าห้องตรวจแล้ว'


def deny_or_remove(core, ctx: dict, pid: str, remove: bool) -> tuple[bool, str]:
    with core.db_session() as db:
        p = db.get(VcParticipant, pid)
        s = db.get(VcSession, p.session_id)
        p.status = 'REMOVED' if remove else 'DENIED'
        room, ident, name = s.room_name, p.identity, p.display_name
        core.audit(db, ctx['user_id'], s.tenant_id, 'VC_' + p.status, 'vc_session', s.id, name)
    if remove:
        _api('RoomService', 'RemoveParticipant', {'room': room, 'identity': ident}, room)
    return True, ('นำ ' if remove else 'ไม่อนุญาต ') + name + (' ออกจากห้องแล้ว' if remove else ' แล้ว')


def request_again(core, pid: str) -> None:
    with core.db_session() as db:
        p = db.get(VcParticipant, pid)
        if p is not None and p.status in ('DENIED', 'REMOVED', 'LEFT'):
            p.status, p.last_seen = 'WAITING', _now()


def set_mode(core, ctx: dict, sid: str, mode: str, maxg: int) -> tuple[bool, str]:
    kick = []
    with core.db_session() as db:
        s = db.get(VcSession, sid)
        if s is None or s.status == 'ENDED':
            return False, 'ห้องนี้ปิดแล้ว'
        s.mode, s.max_guests = mode, max(1, min(int(maxg), MAX_GUESTS))
        room = s.room_name
        if mode == 'ONE_TO_ONE':
            for p in db.execute(select(VcParticipant).where(
                    VcParticipant.session_id == sid, VcParticipant.role.in_(GUEST_ROLES + ('STAFF',)),
                    VcParticipant.status.in_(['WAITING', 'ADMITTED']))).scalars():
                p.status = 'REMOVED'
                kick.append(p.identity)
            db.execute(update(VcInvite).where(VcInvite.session_id == sid).values(revoked=True))
        core.audit(db, ctx['user_id'], s.tenant_id, 'VC_MODE', 'vc_session', sid, f'{mode} max {s.max_guests}')
    for ident in kick:
        _api('RoomService', 'RemoveParticipant', {'room': room, 'identity': ident}, room)
    return True, 'บันทึกรูปแบบห้องแล้ว' + (f' · นำผู้ร่วม {len(kick)} คนออกจากห้อง' if kick else '')


def create_invite(core, ctx: dict, sid: str, role: str, note: str) -> tuple[bool, str]:
    code = secrets.token_urlsafe(18)
    with core.db_session() as db:
        s = db.get(VcSession, sid)
        if s is None or s.status == 'ENDED' or s.mode != 'GROUP':
            return False, 'สร้างลิงก์เชิญได้เฉพาะห้องแบบกลุ่มที่ยังเปิดอยู่'
        active = db.execute(select(func.count()).select_from(VcInvite).where(
            VcInvite.session_id == sid, VcInvite.revoked.is_(False), VcInvite.uses < VcInvite.max_uses)).scalar_one()
        if active >= 10:
            return False, 'มีลิงก์เชิญที่ยังไม่ถูกใช้มากเกินไป กรุณายกเลิกลิงก์เดิมก่อน'
        appt = db.get(core.Appointment, s.appointment_id)
        db.add(VcInvite(session_id=sid, code_hash=_hash(code), role=role if role in GUEST_ROLES else 'RELATIVE',
                        note=_clean(note), max_uses=1, created_by=ctx['user_id'],
                        expires_at=appt.starts_at + timedelta(minutes=CLOSE_AFTER)))
        core.audit(db, ctx['user_id'], s.tenant_id, 'VC_INVITE_CREATE', 'vc_session', sid, f'{role} {note}')
    return True, f'{APP_PUBLIC_URL}/vdo?invite={code}'


def revoke_invite(core, ctx: dict, iid: str) -> None:
    with core.db_session() as db:
        inv = db.get(VcInvite, iid)
        if inv is not None:
            inv.revoked = True
            core.audit(db, ctx['user_id'], None, 'VC_INVITE_REVOKE', 'vc_invite', iid)


def start_recording(core, ctx: dict, sid: str) -> tuple[bool, str]:
    if not RECORDING:
        return False, 'ระบบนี้ปิดการบันทึกวิดีโอ'
    with core.db_session() as db:
        s = db.get(VcSession, sid)
        parts = db.execute(select(VcParticipant).where(VcParticipant.session_id == sid,
                                                       VcParticipant.status == 'ADMITTED',
                                                       VcParticipant.role.notin_(HOST_ROLES))).scalars().all()
        if s.rec_status == 'ACTIVE':
            return False, 'กำลังบันทึกอยู่แล้ว'
        if not any(p.role == 'PATIENT' for p in parts):
            return False, 'ผู้ป่วยต้องอยู่ในห้องตรวจก่อนเริ่มบันทึก'
        missing = [p.display_name for p in parts if not p.record_consent]
        if missing:
            return False, 'ยังไม่ได้รับความยินยอมให้บันทึกจาก: ' + ', '.join(missing)
        room = s.room_name
    path = 'recordings/' + room + '/{time}.mp4'
    data, err = _api('Egress', 'StartRoomCompositeEgress',
                     {'room_name': room, 'layout': 'grid', 'file_outputs': [{'file_type': 'MP4', 'filepath': path}]},
                     room)
    if data is None:
        return False, 'เริ่มบันทึกไม่สำเร็จ: ' + err
    with core.db_session() as db:
        s = db.get(VcSession, sid)
        s.rec_status, s.rec_path, s.rec_started_at = 'ACTIVE', path, _now()
        s.egress_id = data.get('egress_id') or data.get('egressId') or ''
        core.audit(db, ctx['user_id'], s.tenant_id, 'VC_RECORD_START', 'vc_session', sid, s.egress_id)
    return True, 'เริ่มบันทึกแล้ว ทุกคนในห้องจะเห็นสัญลักษณ์ "กำลังบันทึก"'


def stop_recording(core, actor_id: str | None, sid: str, reason: str = '') -> tuple[bool, str]:
    with core.db_session() as db:
        s = db.get(VcSession, sid)
        if s.rec_status != 'ACTIVE':
            return False, 'ไม่ได้บันทึกอยู่'
        eid, room = s.egress_id, s.room_name
    if eid:
        _api('Egress', 'StopEgress', {'egress_id': eid}, room)
    with core.db_session() as db:
        s = db.get(VcSession, sid)
        s.rec_status, s.rec_stopped_at = 'STOPPED', _now()
        core.audit(db, actor_id, s.tenant_id, 'VC_RECORD_STOP', 'vc_session', sid, reason)
    return True, 'หยุดบันทึกแล้ว'


def set_record_consent(core, pid: str, value: bool) -> None:
    stop_sid = None
    with core.db_session() as db:
        p = db.get(VcParticipant, pid)
        s = db.get(VcSession, p.session_id)
        p.record_consent, p.record_consent_at = bool(value), _now()
        core.audit(db, p.user_id, s.tenant_id, 'VC_RECORD_CONSENT_' + ('YES' if value else 'NO'), 'vc_session',
                   s.id, p.display_name)
        if not value and s.rec_status == 'ACTIVE' and p.status == 'ADMITTED':
            stop_sid = s.id
    if stop_sid:
        stop_recording(core, None, stop_sid, 'ผู้ร่วมถอนความยินยอม')


def end_session(core, ctx: dict, sid: str) -> tuple[bool, str]:
    with core.db_session() as db:
        s = db.get(VcSession, sid)
        if s is None or s.status == 'ENDED':
            return False, 'ห้องนี้ปิดไปแล้ว'
        active_rec, room = s.rec_status == 'ACTIVE', s.room_name
    if active_rec:
        stop_recording(core, ctx['user_id'], sid, 'ปิดห้องตรวจ')
    _api('RoomService', 'DeleteRoom', {'room': room}, room)
    with core.db_session() as db:
        s = db.get(VcSession, sid)
        s.status, s.ended_at, s.ended_by = 'ENDED', _now(), ctx['user_id']
        db.execute(update(VcParticipant).where(VcParticipant.session_id == sid,
                                               VcParticipant.status.in_(['WAITING', 'ADMITTED'])).values(status='LEFT'))
        db.execute(update(VcInvite).where(VcInvite.session_id == sid).values(revoked=True))
        core.audit(db, ctx['user_id'], s.tenant_id, 'VC_END', 'vc_session', sid)
    return True, 'ปิดห้องตรวจแล้ว ผู้ร่วมทุกคนถูกตัดการเชื่อมต่อ'


def reopen(core, ctx: dict, sid: str) -> tuple[bool, str]:
    with core.db_session() as db:
        s = db.get(VcSession, sid)
        s.status, s.ended_at = 'OPEN', None
        core.audit(db, ctx['user_id'], s.tenant_id, 'VC_REOPEN', 'vc_session', sid)
    return True, 'เปิดห้องตรวจอีกครั้งแล้ว ผู้ป่วยต้องกดเข้าห้องพักคอยใหม่'


def close_for_appointment(core, ctx: dict, appt_id: str) -> None:
    """เรียกเมื่อแพทย์ปิดการปรึกษาในห้องตรวจของระบบเดิม"""
    with core.db_session() as db:
        s = db.execute(select(VcSession).where(VcSession.appointment_id == appt_id)).scalar_one_or_none()
        sid = s.id if s is not None and s.status != 'ENDED' else None
    if sid:
        end_session(core, ctx, sid)


# =============================================================================
# 5. ส่วนแสดงผล
# =============================================================================
def entry_button(core, appt_id: str, starts_at, mode: str, key: str,
                 label: str = '🎥 เข้าห้องพักคอย / ห้องตรวจออนไลน์') -> None:
    """ปุ่มเข้าห้องตรวจ ใช้ในหน้านัดหมายของผู้ป่วย ตารางนัดรายวัน และห้องตรวจของแพทย์"""
    if not ENABLED or mode not in MEDIA or starts_at is None:
        return
    now = core.utc_now()
    if now < starts_at - timedelta(minutes=HOST_BEFORE):
        st.caption(f'🎥 ห้องตรวจออนไลน์เปิดให้เข้าก่อนเวลานัด {OPEN_BEFORE} นาที')
        return
    if now > starts_at + timedelta(minutes=CLOSE_AFTER):
        return
    if st.button(label, key=key, type='primary'):
        st.session_state['vdo_appt'] = appt_id
        st.switch_page(core.PAGES['vdo'])


def render_room(room: str, p: dict, media: str) -> None:
    src = CALL_PAGE + '#t=' + _join_token(room, p) + '&m=' + media
    if EMBED:
        components.html('<iframe src="' + html.escape(src, quote=True) + '" allow="camera; microphone; '
                        'display-capture; autoplay; fullscreen; clipboard-write" style="width:100%;height:'
                        + str(ROOM_HEIGHT) + 'px;border:0;border-radius:14px;background:#16113A"></iframe>',
                        height=ROOM_HEIGHT + 8)
    st.link_button('เปิดห้องตรวจในแท็บใหม่ (แนะนำบนมือถือ หรือเมื่อกล้องในหน้านี้ไม่ทำงาน)', src)
    st.caption('เปิดได้ทีละหน้าจอ ถ้าเปิดแท็บใหม่ หน้าจอวิดีโอด้านบนจะถูกตัดการเชื่อมต่อเอง')


def _consent_box(core, p: dict) -> None:
    if not RECORDING:
        return
    val = st.checkbox('ยินยอมให้แพทย์บันทึกวิดีโอการตรวจเพื่อเก็บเป็นส่วนหนึ่งของเวชระเบียน '
                      '(ไม่บังคับ ถอนความยินยอมได้ทุกเมื่อ ระบบจะหยุดบันทึกทันที)', value=p['rec'], key='vc_rc_' + p['id'])
    if val != p['rec']:
        set_record_consent(core, p['id'], val)
        st.rerun()


@st.fragment(run_every=POLL)
def _wait_status(core, sid: str, pid: str) -> None:
    with core.db_session() as db:
        p = db.get(VcParticipant, pid)
        s = db.get(VcSession, sid)
        p.last_seen = _now()
        status, sstatus = p.status, s.status
        doctor_on = db.execute(select(func.count()).select_from(VcParticipant).where(
            VcParticipant.session_id == sid, VcParticipant.role == 'DOCTOR',
            VcParticipant.last_seen >= _now() - timedelta(seconds=ONLINE_SEC))).scalar_one() > 0
    if status != 'WAITING' or sstatus == 'ENDED':
        st.rerun()
    st.info('⏳ กำลังรอแพทย์เรียกเข้าห้องตรวจ · เมื่อแพทย์กดรับ หน้านี้จะพาท่านเข้าห้องตรวจเอง ไม่ต้องรีเฟรช')
    st.caption(('🟢 แพทย์อยู่ในระบบแล้ว' if doctor_on else '⚪ แพทย์ยังไม่เข้าระบบ') + f' · ตรวจสถานะทุก {POLL} วินาที')


@st.fragment(run_every=8)
def _room_watch(core, sid: str, pid: str) -> None:
    with core.db_session() as db:
        p = db.get(VcParticipant, pid)
        s = db.get(VcSession, sid)
        p.last_seen = _now()
        status, sstatus, rec = p.status, s.status, s.rec_status
    if status != 'ADMITTED' or sstatus == 'ENDED':
        st.rerun()
    if rec == 'ACTIVE':
        st.warning('● กำลังบันทึกวิดีโอการตรวจ ตามที่ผู้ร่วมทุกคนในห้องให้ความยินยอม')


def _invite_box(core, ctx: dict, sid: str, mode: str, host: bool) -> None:
    with st.expander('👪 เชิญญาติหรือล่ามเข้าร่วม'):
        if mode != 'GROUP':
            st.info('ห้องนี้เป็นแบบตัวต่อตัว ' + ('เปลี่ยนรูปแบบห้องเป็น "กลุ่ม" ที่ส่วนตั้งค่าก่อน' if host else
                                                'หากต้องการให้ญาติหรือล่ามเข้าร่วม กรุณาแจ้งแพทย์ให้เปลี่ยนเป็นห้องแบบกลุ่ม'))
            return
        with st.form('vc_inv_' + sid + ('_h' if host else '_p')):
            a, b = st.columns([1, 2])
            role = a.selectbox('บทบาท', GUEST_ROLES, format_func=ROLES.get)
            note = b.text_input('ชื่อหรือหมายเหตุ (เช่น บุตรสาว, ล่ามภาษาเมียนมา)', max_chars=60)
            go = st.form_submit_button('สร้างลิงก์เชิญ (ใช้ได้ 1 คน)')
        if go:
            ok, res = create_invite(core, ctx, sid, role, note)
            if ok:
                st.session_state['vc_inv_link_' + sid] = res
            else:
                st.error(res)
        link = st.session_state.get('vc_inv_link_' + sid)
        if link:
            st.success('ส่งลิงก์นี้ให้ผู้ร่วม ใช้ได้ 1 คน หมดอายุหลังเวลานัด และอย่าโพสต์ในที่สาธารณะ')
            st.code(link, language=None)
            st.link_button('ส่งทาง LINE', 'https://line.me/R/share?text=' +
                           quote('ลิงก์เข้าร่วมห้องตรวจออนไลน์ Teleseven: ' + link))
        st.caption('ผู้ร่วมต้องรอในห้องพักคอยจนกว่าแพทย์จะกดรับเข้าห้อง')
        if host:
            with core.db_session() as db:
                invs = db.execute(select(VcInvite).where(VcInvite.session_id == sid, VcInvite.revoked.is_(False),
                                                         VcInvite.uses < VcInvite.max_uses)).scalars().all()
                invs = [(i.id, ROLES.get(i.role, ''), i.note or '') for i in invs]
            for iid, rl, nt in invs:
                c1, c2 = st.columns([3, 1])
                c1.caption(f'ลิงก์ที่ยังไม่ถูกใช้ · {rl} · {nt}')
                if c2.button('ยกเลิก', key='vc_rv_' + iid):
                    revoke_invite(core, ctx, iid)
                    st.rerun()


@st.fragment(run_every=POLL)
def _host_panel(core, ctx: dict, sid: str, hpid: str) -> None:
    with core.db_session() as db:
        hp = db.get(VcParticipant, hpid)
        hp.last_seen = _now()
        rows = [_p(p) for p in db.execute(select(VcParticipant).where(VcParticipant.session_id == sid)
                                          .order_by(VcParticipant.joined_at)).scalars()]
    waiting = [p for p in rows if p['status'] == 'WAITING']
    inroom = [p for p in rows if p['status'] == 'ADMITTED' and p['id'] != hpid]
    st.markdown(f'**ห้องพักคอย ({len(waiting)})**')
    if not waiting:
        st.caption('ยังไม่มีผู้รอ')
    for p in waiting:
        with st.container(border=True):
            st.markdown(f'{"🟢" if _online(p) else "⚪"} **{html.escape(p["name"])}** · {ROLES.get(p["role"])}')
            if RECORDING:
                st.caption('ยินยอมให้บันทึก' if p['rec'] else 'ไม่ยินยอมให้บันทึก')
            c1, c2 = st.columns(2)
            if c1.button('รับเข้าห้อง', key='vc_ad_' + p['id'], type='primary'):
                ok, msg = admit(core, ctx, p['id'])
                st.toast(msg)
                st.rerun(scope='fragment')
            if c2.button('ไม่อนุญาต', key='vc_dn_' + p['id']):
                st.toast(deny_or_remove(core, ctx, p['id'], False)[1])
                st.rerun(scope='fragment')
    st.markdown(f'**ในห้องตรวจ ({len(inroom)})**')
    if not inroom:
        st.caption('ยังไม่มีผู้ร่วม')
    for p in inroom:
        c1, c2 = st.columns([3, 1])
        c1.write(f'{"🟢" if _online(p) else "⚪"} {p["name"]} · {ROLES.get(p["role"])}')
        if c2.button('นำออก', key='vc_rm_' + p['id']):
            st.toast(deny_or_remove(core, ctx, p['id'], True)[1])
            st.rerun(scope='fragment')
    st.caption('🟢 = เปิดหน้าระบบอยู่ · ข้อมูลอัปเดตทุก 4 วินาที')


def _recording_box(core, ctx: dict, sid: str) -> None:
    with core.db_session() as db:
        s = _s(db.get(VcSession, sid))
        parts = [_p(p) for p in db.execute(select(VcParticipant).where(
            VcParticipant.session_id == sid, VcParticipant.status == 'ADMITTED',
            VcParticipant.role.notin_(HOST_ROLES))).scalars()]
    active = s['rec_status'] == 'ACTIVE'
    with st.expander('⏺ บันทึกวิดีโอการตรวจ' + (' · กำลังบันทึก' if active else '')):
        st.caption('บันทึกได้เมื่อผู้ป่วยและผู้ร่วมทุกคนในห้องยินยอม · ไฟล์เก็บใน MinIO บนเซิร์ฟเวอร์ของบริษัท '
                   'เข้ารหัส และลบอัตโนมัติตามนโยบายการเก็บรักษา')
        if parts:
            st.dataframe([{'ผู้ร่วม': p['name'], 'บทบาท': ROLES.get(p['role']),
                           'การบันทึก': 'ยินยอม' if p['rec'] else 'ไม่ยินยอม'} for p in parts], hide_index=True)
        else:
            st.caption('ยังไม่มีผู้ร่วมในห้อง')
        if active:
            st.error('● กำลังบันทึก')
            if st.button('หยุดบันทึก', key='vc_rs_' + sid):
                core.flash(*stop_recording(core, ctx['user_id'], sid, 'แพทย์กดหยุด'))
        elif st.button('เริ่มบันทึก', type='primary', key='vc_rb_' + sid):
            core.flash(*start_recording(core, ctx, sid))
        if s['rec_path']:
            st.caption('ตำแหน่งไฟล์ล่าสุด: bucket telemed-recordings / ' + s['rec_path'])


def _render_host(core, ctx: dict, info: dict, sid: str, hp: dict, role: str) -> None:
    with core.db_session() as db:
        s = _s(db.get(VcSession, sid))
        appt = db.get(core.Appointment, info['id'])
        if role == 'DOCTOR' and not st.session_state.get('vc_room_ok_' + sid):
            pass
    if role == 'DOCTOR' and not st.session_state.get('vc_room_ok_' + sid):
        _api('RoomService', 'CreateRoom', {'name': s['room'], 'empty_timeout': 900,
                                           'max_participants': 2 + MAX_GUESTS + 1}, s['room'])
        st.session_state['vc_room_ok_' + sid] = True
    st.markdown(f'**ผู้ป่วย:** {html.escape(info["patient"])} · **นัด:** {core.fmt_dt(info["starts_at"])} น. · '
                f'**ช่องทาง:** {core.MODE_LABEL.get(info["mode"], info["mode"])} · **รูปแบบห้อง:** {MODES[s["mode"]]}')
    if s['status'] == 'ENDED':
        st.success('ปิดห้องตรวจนี้แล้ว')
        c1, c2 = st.columns(2)
        if role == 'DOCTOR' and c1.button('เปิดห้องตรวจอีกครั้ง', key='vc_reopen_' + sid):
            core.flash(*reopen(core, ctx, sid))
        c2.page_link(core.PAGES['portal'], label='บันทึกการวินิจฉัยและสั่งยา', icon='📝')
        return
    if info['symptoms']:
        st.info('อาการที่ผู้ป่วยแจ้ง: ' + info['symptoms'])
    st.caption('กรุณายืนยันตัวตนผู้ป่วย (ชื่อ-นามสกุล วันเกิด หรือบัตรประชาชน) ก่อนเริ่มให้คำปรึกษา')
    left, right = st.columns([2.3, 1], gap='medium')
    with left:
        render_room(s['room'], hp, MEDIA.get(info['mode'], 'video'))
    with right:
        _host_panel(core, ctx, sid, hp['id'])
    if role == 'DOCTOR':
        with st.expander('🩺 ประวัติแพ้ยาและเวชระเบียน (OpenMRS)'):
            core.emr_doctor_panel(ctx, appt)
        with st.expander('⚙️ รูปแบบห้องตรวจ'):
            with st.form('vc_mode_' + sid):
                modes = list(MODES)
                mode = st.radio('รูปแบบ', modes, index=modes.index(s['mode']), format_func=MODES.get)
                maxg = st.number_input('จำนวนญาติหรือล่ามสูงสุด (ห้องแบบกลุ่ม)', 1, MAX_GUESTS,
                                       min(max(s['max_guests'], 1), MAX_GUESTS))
                save = st.form_submit_button('บันทึก')
            if save:
                core.flash(*set_mode(core, ctx, sid, mode, maxg))
            st.caption('เปลี่ยนเป็นตัวต่อตัวแล้ว ญาติ ล่าม และเจ้าหน้าที่จะถูกนำออก และลิงก์เชิญทั้งหมดจะใช้ไม่ได้')
    _invite_box(core, ctx, sid, s['mode'], True)
    if RECORDING:
        _recording_box(core, ctx, sid)
    st.divider()
    c1, c2 = st.columns(2)
    sure = c1.checkbox('ยืนยันจบการตรวจและปิดห้องตรวจ', key='vc_end_ok_' + sid)
    if c1.button('⏹ จบการตรวจและปิดห้อง', type='primary', disabled=not sure, key='vc_end_' + sid):
        core.flash(*end_session(core, ctx, sid))
    c2.page_link(core.PAGES['portal'], label='ไปบันทึกการวินิจฉัยและสั่งยา', icon='📝')


def _render_participant(core, ctx: dict | None, info: dict, sid: str, pid: str, guest: bool) -> None:
    with core.db_session() as db:
        p = _p(db.get(VcParticipant, pid))
        s = _s(db.get(VcSession, sid))
    st.markdown(f'**แพทย์:** {html.escape(info["doctor"])} · **{html.escape(info["tenant"])}** · '
                f'**นัด:** {core.fmt_dt(info["starts_at"])} น. · **ท่านเข้าร่วมในฐานะ:** {ROLES.get(p["role"])}')
    if s['status'] == 'ENDED':
        st.success('การตรวจสิ้นสุดแล้ว ขอบคุณที่ใช้บริการ Teleseven')
        if not guest:
            st.page_link(core.PAGES['portal'], label='ดูใบสั่งยาและนัดหมายของฉัน', icon='🧭')
        return
    if p['status'] == 'ADMITTED':
        _room_watch(core, sid, pid)
        render_room(s['room'], p, MEDIA.get(info['mode'], 'video'))
        _consent_box(core, p)
        if not guest:
            _invite_box(core, ctx, sid, s['mode'], False)
        return
    if p['status'] == 'WAITING':
        st.markdown('### 🛋 ห้องพักคอย')
        c1, c2 = st.columns([1.4, 1])
        c1.markdown('**ก่อนพบแพทย์**\n'
                    '- อยู่ในที่เงียบ มีแสงสว่างพอ และสัญญาณอินเทอร์เน็ตดี\n'
                    '- เตรียมบัตรประชาชน รายการยาที่ใช้อยู่ และประวัติแพ้ยา\n'
                    '- แพทย์จะยืนยันตัวตนผู้ป่วยก่อนเริ่มตรวจ\n'
                    '- หากมีอาการฉุกเฉิน เช่น เจ็บหน้าอก หายใจลำบาก ให้โทร 1669 ทันที ไม่ต้องรอ')
        with c2:
            st.link_button('🎧 ทดสอบกล้องและไมโครโฟน', CALL_PAGE + '#test=1')
            st.caption('เปิดในแท็บใหม่ ทดสอบเสร็จแล้วปิดแท็บนั้นแล้วกลับมาที่หน้านี้')
        _consent_box(core, p)
        _wait_status(core, sid, pid)
        if not guest:
            _invite_box(core, ctx, sid, s['mode'], False)
        return
    st.warning('แพทย์ยังไม่อนุญาตให้เข้าห้องตรวจ' if p['status'] == 'DENIED' else 'ท่านออกจากห้องตรวจหรือถูกนำออกจากห้องแล้ว')
    if st.button('ขอเข้าห้องอีกครั้ง', type='primary', key='vc_again_' + pid):
        request_again(core, pid)
        st.rerun()


def _render_guest(core, code: str) -> None:
    st.title('เข้าร่วมห้องตรวจออนไลน์')
    gp = st.query_params.get('gp')
    with core.db_session() as db:
        inv = db.execute(select(VcInvite).where(VcInvite.code_hash == _hash(code))).scalar_one_or_none()
        if inv is None or inv.revoked:
            st.error('ลิงก์เชิญไม่ถูกต้อง ถูกยกเลิก หรือห้องตรวจปิดแล้ว')
            return
        s = db.get(VcSession, inv.session_id)
        info = _appt_info(core, db, db.get(core.Appointment, s.appointment_id))
        sid, smode, sstatus = s.id, s.mode, s.status
        irole, iid, used, maxu, exp = inv.role, inv.id, inv.uses, inv.max_uses, inv.expires_at
        own = db.get(VcParticipant, gp) if gp else None
        pid = own.id if own is not None and own.invite_id == iid else None
    if pid:
        _render_participant(core, None, info, sid, pid, True)
        return
    now = core.utc_now()
    if sstatus == 'ENDED' or smode != 'GROUP':
        st.error('ห้องตรวจนี้ไม่เปิดรับผู้ร่วมแล้ว')
        return
    if used >= maxu or (exp and now > exp):
        st.error('ลิงก์นี้ถูกใช้ไปแล้วหรือหมดอายุ กรุณาขอลิงก์ใหม่จากผู้ป่วยหรือแพทย์')
        return
    if now < info['starts_at'] - timedelta(minutes=OPEN_BEFORE):
        st.warning(f'ห้องพักคอยจะเปิดตั้งแต่ {core.fmt_dt(info["starts_at"] - timedelta(minutes=OPEN_BEFORE))} น.')
        return
    st.markdown(f'ท่านได้รับเชิญเข้าร่วมการตรวจกับ **{html.escape(info["doctor"])}** ({html.escape(info["tenant"])}) '
                f'ในฐานะ **{ROLES.get(irole)}** · เวลานัด {core.fmt_dt(info["starts_at"])} น.')
    with st.form('vc_guest_form'):
        name = st.text_input('ชื่อ-นามสกุลของท่าน *', max_chars=60)
        relation = st.text_input('ความสัมพันธ์กับผู้ป่วย หรือภาษาที่แปล', max_chars=40)
        c_pdpa = st.checkbox('ข้าพเจ้าจะเก็บข้อมูลสุขภาพของผู้ป่วยที่รับรู้ระหว่างการตรวจเป็นความลับ '
                             'และยินยอมให้ระบบบันทึกชื่อและเวลาเข้าร่วม (PDPA) *')
        c_rec = st.checkbox('ยินยอมให้บันทึกวิดีโอการตรวจ (ไม่บังคับ)') if RECORDING else False
        go = st.form_submit_button('เข้าห้องพักคอย', type='primary')
    if not go:
        return
    if len(_clean(name)) < 2 or not c_pdpa:
        st.error('กรุณากรอกชื่อและยอมรับเงื่อนไขการรักษาความลับ')
        return
    with core.db_session() as db:
        inv = db.get(VcInvite, iid)
        if inv.revoked or inv.uses >= inv.max_uses:
            st.error('ลิงก์นี้ถูกใช้ไปแล้ว')
            return
        inv.uses += 1
        label = _clean(name) + (f' ({_clean(relation, 40)})' if relation.strip() else '')
        p = VcParticipant(session_id=sid, identity='g-' + secrets.token_hex(8), invite_id=iid, display_name=label,
                          role=irole, status='WAITING', consent_at=_now(), record_consent=bool(c_rec),
                          record_consent_at=_now() if c_rec else None, last_seen=_now())
        db.add(p)
        db.flush()
        core.audit(db, None, info and None, 'VC_GUEST_JOIN', 'vc_session', sid, f'{irole} {label}')
        new_pid = p.id
    st.query_params['gp'] = new_pid
    st.rerun()


def _my_rooms(core, ctx: dict) -> None:
    st.subheader('นัดที่เข้าห้องตรวจออนไลน์ได้')
    now = core.utc_now()
    A = core.Appointment
    portal = core.ROLE_PORTAL.get(ctx['role'])
    with core.db_session() as db:
        q = (select(A).where(A.status == 'CONFIRMED', A.starts_at >= now - timedelta(minutes=CLOSE_AFTER),
                             A.starts_at <= now + timedelta(days=1)).order_by(A.starts_at))
        if portal == 'PATIENT':
            owner = db.execute(select(core.Patient).where(core.Patient.user_id == ctx['user_id'])).scalars().first()
            q = q.where(A.patient_id == (owner.id if owner else ''))
        elif portal == 'DOCTOR':
            owner = db.execute(select(core.Provider).where(core.Provider.user_id == ctx['user_id'])).scalars().first()
            q = q.where(A.provider_id == (owner.id if owner else ''))
        elif ctx['role'] == 'CLINIC_OWNER':
            q = q.where(A.tenant_id == ctx['tenant_id'])
        else:
            st.info('บทบาทนี้ไม่มีห้องตรวจออนไลน์')
            return
        rows = [_appt_info(core, db, a) for a in db.execute(q).scalars().all()]
    if not rows:
        st.info('ยังไม่มีนัดในช่วง 24 ชั่วโมงข้างหน้า')
        return
    for r in rows:
        with st.container(border=True):
            who = r['doctor'] if portal == 'PATIENT' else r['patient']
            st.markdown(f'**{core.fmt_dt(r["starts_at"])} น.** · {html.escape(who)} · {html.escape(r["tenant"])} · '
                        f'{core.MODE_LABEL.get(r["mode"], r["mode"])}')
            entry_button(core, r['id'], r['starts_at'], r['mode'], 'vc_my_' + r['id'])


def render_page(core) -> None:
    code = st.query_params.get('invite')
    if not ENABLED:
        st.title('ห้องตรวจออนไลน์')
        st.error('ระบบวิดีโอคอลยังไม่ได้ตั้งค่า (LIVEKIT_URL / LIVEKIT_API_KEY / LIVEKIT_API_SECRET)')
        return
    if code:
        _render_guest(core, code)
        return
    st.title('ห้องตรวจออนไลน์')
    core.show_flash()
    ctx = st.session_state.get('ctx')
    if not ctx:
        st.info('กรุณาเข้าสู่ระบบก่อนเข้าห้องตรวจ')
        st.page_link(core.PAGES['login'], label='เข้าสู่ระบบ', icon='🔐')
        return
    appt_id = st.session_state.pop('vdo_appt', None) or st.query_params.get('appt')
    if not appt_id:
        _my_rooms(core, ctx)
        return
    st.query_params['appt'] = appt_id
    with core.db_session() as db:
        appt = db.get(core.Appointment, appt_id)
        if appt is None:
            st.error('ไม่พบนัดหมาย')
            return
        role = _resolve_role(core, db, ctx, appt)
        info = _appt_info(core, db, appt)
        s = db.execute(select(VcSession).where(VcSession.appointment_id == appt_id)).scalar_one_or_none()
        smode = s.mode if s else 'ONE_TO_ONE'
    if role is None:
        st.error('ท่านไม่มีสิทธิ์เข้าห้องตรวจของนัดนี้ (ตรวจว่าเลือกบัญชีหรือเทนแนนต์ถูกต้องที่แถบด้านซ้าย)')
        return
    ok, msg = _window(core, info, role)
    if not ok:
        st.warning(msg)
        return
    if not server_online():
        st.error('เซิร์ฟเวอร์วิดีโอยังไม่พร้อมใช้งาน กรุณาลองใหม่ในอีกสักครู่ หรือติดต่อคลินิก')
        if st.button('ตรวจสถานะใหม่'):
            server_online.clear()
            st.rerun()
        return
    if role == 'STAFF' and smode != 'GROUP':
        st.warning('เจ้าหน้าที่คลินิกเข้าร่วมได้เฉพาะห้องแบบกลุ่ม กรุณาให้แพทย์เปลี่ยนรูปแบบห้องก่อน')
        return
    sid, p, new = enter_as_user(core, ctx, appt_id, role)
    if new and role == 'PATIENT':
        _flow(core, ctx, appt_id, 'CHECK_IN')
    if role in HOST_ROLES:
        _render_host(core, ctx, info, sid, p, role)
    else:
        _render_participant(core, ctx, info, sid, p['id'], False)