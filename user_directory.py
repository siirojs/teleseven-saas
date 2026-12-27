# =============================================================================
# user_directory.py — ทะเบียนผู้ใช้และข้อมูลติดต่อ (Super Admin) + สิทธิ์การเข้าถึงตาม PDPA
#   ผู้ป่วย · แพทย์ · สถานพยาบาลและพาร์ทเนอร์ 8 ประเภท · เทนแนนต์ทั้งหมด
#   ค้นหา · กรองตามประเภทจากเมนูลงทะเบียน · ส่งออก Excel · ปิดบังข้อมูลโดยค่าเริ่มต้น
#   เปิดดูข้อมูลเต็ม / ส่งออก ต้องระบุวัตถุประสงค์ และถูกบันทึกทุกครั้ง
# ไฟล์นี้ไม่ import app.py — app.py ส่งทุกอย่างมาให้ผ่านตัวแปร core
# =============================================================================
from __future__ import annotations

import io
import json
import time
from datetime import date, datetime, timedelta

import pandas as pd
import streamlit as st
from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text, func, select, update
from sqlalchemy.orm import DeclarativeBase

import partner_finance as pf

SCOPES = {'PATIENT': '👤 ผู้ป่วย', 'DOCTOR': '🩺 แพทย์', 'FACILITY': '🏥 สถานพยาบาลและพาร์ทเนอร์',
          'TENANT': '🏢 เทนแนนต์ทั้งหมด'}
PDPA_ROLES = {'CONTROLLER_REP': 'ผู้แทนผู้ควบคุมข้อมูลส่วนบุคคล (Data Controller)',
              'DPO': 'เจ้าหน้าที่คุ้มครองข้อมูลส่วนบุคคล (DPO)',
              'STAFF': 'พนักงานผู้ได้รับมอบหมาย (ภายใต้ผู้ควบคุมข้อมูล)',
              'PROCESSOR': 'ผู้ประมวลผลข้อมูลส่วนบุคคลภายนอก (Data Processor)'}
PURPOSES = {'SUPPORT': 'แก้ไขปัญหาการให้บริการ / ติดต่อตามคำขอของเจ้าของข้อมูล',
            'CONTRACT': 'ปฏิบัติตามสัญญากับผู้ป่วย แพทย์ หรือพาร์ทเนอร์',
            'LEGAL': 'ปฏิบัติตามกฎหมาย / คำสั่งหน่วยงานรัฐ',
            'AUDIT': 'ตรวจสอบภายในและความปลอดภัยของระบบ',
            'MARKETING': 'การตลาด (เฉพาะผู้ที่ให้ความยินยอม)'}
ACTION_TH = {'VIEW_FULL': 'เปิดดูข้อมูลเต็ม', 'EXPORT': 'ส่งออก Excel', 'DETAIL': 'ดูรายละเอียด',
             'GRANT': 'มอบสิทธิ์', 'REVOKE': 'ยกเลิกสิทธิ์', 'ORG': 'แก้ข้อมูลผู้ควบคุมข้อมูล'}
APPT_STATUS = {'CONFIRMED': 'ยืนยันแล้ว', 'COMPLETED': 'ตรวจเสร็จ', 'CANCELLED': 'ยกเลิก', 'NO_SHOW': 'ไม่มาตามนัด'}
REVEAL_MIN = 15
MAX_VIEW = 5000
FACILITY_TYPES = {k: v for k, v in pf.PARTNER_TYPES.items() if k != 'solo_doctor'}
TYPE_LABEL = {v['tenant_type']: v['label'] for v in pf.PARTNER_TYPES.values()}
TYPE_LABEL.update({'PLATFORM': 'แพลตฟอร์ม', 'PATIENT': 'ผู้ป่วย'})
LICENSE_KEYS = {'clinic': ('facility_license', 'operator_license'), 'pharmacy': ('license_no', 'pharmacist_license'),
                'caregiver': ('license_no', ''), 'ambulance': ('registration_no', 'insurance_no'),
                'logistics': ('registration_no', ''), 'insurer': ('oic_license', ''),
                'sso': ('office_code', 'mou_no'), 'nhso': ('office_code', 'mou_no')}
CONSENT_FIELDS = ('marketing_consent', 'consent_marketing', 'accept_marketing', 'marketing_opt_in')

C_NAME, C_EMAIL, C_PHONE, C_ADDR = 'ชื่อ', 'อีเมล (User)', 'เบอร์โทร', 'ที่อยู่'
C_TAX, C_CID, C_BIRTH, C_CONSENT = 'เลขผู้เสียภาษี', 'เลขบัตรประชาชน', 'วันเกิด', 'ยินยอมรับข่าวสารการตลาด'


# =============================================================================
# 1. ตาราง (app.py สร้างให้ใน get_db())
# =============================================================================
class UBase(DeclarativeBase):
    pass


class DirGrant(UBase):
    __tablename__ = 'dir_grants'
    id = Column(String(32), primary_key=True, default=pf._uid)
    user_id = Column(String(32), index=True, nullable=False)
    email = Column(String(255))
    full_name = Column(String(255))
    pdpa_role = Column(String(20), default='STAFF')
    scopes_json = Column(Text, default='[]')
    purposes_json = Column(Text, default='[]')
    can_view_full = Column(Boolean, default=False)
    can_export = Column(Boolean, default=False)
    legal_ref = Column(String(255))
    expires_at = Column(DateTime)
    revoked = Column(Boolean, default=False)
    granted_by = Column(String(32))
    created_at = Column(DateTime, default=pf._now)
    revoked_at = Column(DateTime)
    revoked_by = Column(String(32))


class DirAccessLog(UBase):
    __tablename__ = 'dir_access_logs'
    id = Column(String(32), primary_key=True, default=pf._uid)
    user_id = Column(String(32), index=True)
    email = Column(String(255))
    action = Column(String(20), index=True)
    scope = Column(String(60))
    purpose = Column(String(60))
    rows = Column(Integer, default=0)
    detail = Column(Text)
    created_at = Column(DateTime, default=pf._now, index=True)


# =============================================================================
# 2. สิทธิ์และบันทึกการเข้าถึง
# =============================================================================
def access(core, ctx: dict | None) -> dict | None:
    if not ctx:
        return None
    if ctx.get('role') == 'SUPER_ADMIN':
        return {'admin': True, 'role': 'CONTROLLER_REP', 'scopes': list(SCOPES), 'purposes': list(PURPOSES),
                'full': True, 'export': True, 'expires': None}
    with core.db_session() as db:
        g = db.execute(select(DirGrant).where(DirGrant.user_id == ctx['user_id'], DirGrant.revoked.is_(False))
                       .order_by(DirGrant.created_at.desc())).scalars().first()
        if g is None or (g.expires_at is not None and g.expires_at < pf._now()):
            return None
        return {'admin': False, 'role': g.pdpa_role, 'scopes': json.loads(g.scopes_json or '[]'),
                'purposes': json.loads(g.purposes_json or '[]'), 'full': bool(g.can_view_full),
                'export': bool(g.can_export), 'expires': g.expires_at}


def _log(core, ctx, action, scope='', purpose='', rows=0, detail='') -> None:
    with core.db_session() as db:
        db.add(DirAccessLog(user_id=ctx['user_id'], email=ctx.get('email', ''), action=action, scope=scope,
                            purpose=purpose, rows=int(rows or 0), detail=str(detail or '')[:500]))
        core.audit(db, ctx['user_id'], None, 'DIR_' + action, 'directory', scope or '-',
                   f'{purpose} {rows} {detail}'[:300])


def grant(core, ctx, email, role, scopes, purposes, full, export, ref, exp) -> tuple[bool, str]:
    email = (email or '').strip().lower()
    if not scopes or not purposes:
        return False, 'กรุณาเลือกหมวดข้อมูลและวัตถุประสงค์อย่างน้อยอย่างละ 1 รายการ'
    if role == 'PROCESSOR' and len((ref or '').strip()) < 3:
        return False, 'ผู้ประมวลผลข้อมูลภายนอกต้องมีสัญญาประมวลผลข้อมูล (DPA) กรุณาระบุเลขที่สัญญา'
    with core.db_session() as db:
        u = db.execute(select(core.User).where(core.User.email == email)).scalar_one_or_none()
        if u is None:
            return False, 'ไม่พบผู้ใช้อีเมลนี้ ให้ผู้ใช้สร้างบัญชีในแอปก่อน แล้วจึงมอบสิทธิ์'
        if u.id == ctx['user_id']:
            return False, 'มอบสิทธิ์ให้ตัวเองไม่ได้'
        db.execute(update(DirGrant).where(DirGrant.user_id == u.id, DirGrant.revoked.is_(False))
                   .values(revoked=True, revoked_at=pf._now(), revoked_by=ctx['user_id']))
        db.add(DirGrant(user_id=u.id, email=u.email, full_name=u.full_name, pdpa_role=role,
                        scopes_json=json.dumps(scopes), purposes_json=json.dumps(purposes), can_view_full=bool(full),
                        can_export=bool(export), legal_ref=(ref or '').strip()[:255],
                        expires_at=core.th_to_utc(exp, '23:59'), granted_by=ctx['user_id']))
    _log(core, ctx, 'GRANT', ','.join(scopes), ','.join(purposes), 0,
         f'{email} · {role} · ดูเต็ม {bool(full)} · ส่งออก {bool(export)} · ถึง {exp}')
    return True, f'มอบสิทธิ์ให้ {email} แล้ว (หมดอายุ {exp.strftime("%d/%m/")}{exp.year + 543})'


def revoke(core, ctx, gid: str) -> tuple[bool, str]:
    with core.db_session() as db:
        g = db.get(DirGrant, gid)
        if g is None or g.revoked:
            return False, 'สิทธิ์นี้ถูกยกเลิกไปแล้ว'
        g.revoked, g.revoked_at, g.revoked_by = True, pf._now(), ctx['user_id']
        email = g.email
    _log(core, ctx, 'REVOKE', '', '', 0, email)
    return True, f'ยกเลิกสิทธิ์ของ {email} แล้ว'


# =============================================================================
# 3. ตัวช่วย: อ่านค่า ปิดบังข้อมูล ค้นหา ส่งออก
# =============================================================================
def _a(obj, *names):
    for n in names:
        v = getattr(obj, n, None) if obj is not None else None
        if v not in (None, ''):
            return v
    return ''


def _dt(core, v) -> str:
    if isinstance(v, datetime):
        return core.fmt_dt(v)
    if isinstance(v, date):
        return v.strftime('%d/%m/') + str(v.year + 543)
    return str(v or '')


def _consent(*objs) -> str:
    for o in objs:
        for n in CONSENT_FIELDS:
            if o is not None and hasattr(o, n):
                return 'ยินยอม' if getattr(o, n) else 'ไม่ยินยอม'
    return 'ไม่มีข้อมูล'


def mask_email(v) -> str:
    s = str(v or '')
    if '@' not in s:
        return s
    u, d = s.split('@', 1)
    return u[:2] + '***@' + d


def mask_phone(v) -> str:
    d = pf.digits(v)
    return 'xxx-xxx-' + d[-4:] if len(d) >= 4 else str(v or '')


def mask_id(v) -> str:
    d = pf.digits(v)
    return 'x' * (len(d) - 4) + d[-4:] if len(d) > 4 else d


def mask_text(v) -> str:
    s = str(v or '')
    return s[:12] + '…' if len(s) > 12 else s


MASKERS = {C_EMAIL: mask_email, 'อีเมลผู้ติดต่อ': mask_email, C_PHONE: mask_phone, C_CID: mask_id, C_TAX: mask_id,
           C_ADDR: mask_text, C_BIRTH: lambda v: '••/••/••••' if v else ''}


def _masked(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for col, fn in MASKERS.items():
        if col in out.columns:
            out[col] = out[col].map(fn)
    return out


def _search(df: pd.DataFrame, q: str) -> pd.DataFrame:
    q = (q or '').strip()
    if not q or df.empty:
        return df
    vis = [c for c in df.columns if not c.startswith('_')]
    s = df[vis].astype(str)
    hit = s.apply(lambda c: c.str.contains(q, case=False, regex=False)).any(axis=1)
    d = pf.digits(q)
    if len(d) >= 3:
        hit |= s.apply(lambda c: c.str.replace(r'\D', '', regex=True).str.contains(d, regex=False)).any(axis=1)
    return df[hit]


def _xlsx(df: pd.DataFrame, meta: list[tuple]) -> bytes:
    from openpyxl.utils import get_column_letter
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine='openpyxl') as w:
        df.to_excel(w, sheet_name='ข้อมูล', index=False)
        pd.DataFrame(meta, columns=['รายการ', 'ค่า']).to_excel(w, sheet_name='บันทึกการส่งออก', index=False)
        ws = w.sheets['ข้อมูล']
        for i, col in enumerate(df.columns, 1):
            longest = int(df[col].astype(str).str.len().max()) if len(df) else 0
            ws.column_dimensions[get_column_letter(i)].width = min(45, max(10, longest + 2, len(str(col)) + 4))
        ws.freeze_panes = 'A2'
        w.sheets['บันทึกการส่งออก'].column_dimensions['A'].width = 28
        w.sheets['บันทึกการส่งออก'].column_dimensions['B'].width = 90
    return buf.getvalue()


# =============================================================================
# 4. ดึงข้อมูลแต่ละหมวด
# =============================================================================
def _profiles(db) -> dict:
    return {p.tenant_id: p for p in db.execute(select(pf.PartnerProfile)).scalars()}


def _details(prof) -> dict:
    try:
        return json.loads(prof.details_json or '{}') if prof else {}
    except ValueError:
        return {}


def _addr(prof) -> str:
    return ' '.join(str(x) for x in (prof.address, prof.province, prof.postcode) if x) if prof else ''


def _owners(core, db) -> dict:
    out: dict[str, list] = {}
    for m, u in db.execute(select(core.TenantMember, core.User)
                           .join(core.User, core.User.id == core.TenantMember.user_id)).all():
        out.setdefault(m.tenant_id, []).append((u, m.role_code))
    return out


def load_patients(core, db) -> pd.DataFrame:
    P, U, A = core.Patient, core.User, core.Appointment
    cnt = dict(db.execute(select(A.patient_id, func.count()).group_by(A.patient_id)).all())
    last = dict(db.execute(select(A.patient_id, func.max(A.starts_at)).group_by(A.patient_id)).all())
    rows = []
    for p, u in db.execute(select(P, U).join(U, U.id == P.user_id)).all():
        rows.append({'_id': p.id, C_NAME: u.full_name or '', C_EMAIL: u.email or '',
                     C_PHONE: str(_a(p, 'phone', 'mobile', 'tel') or _a(u, 'phone', 'mobile', 'tel')),
                     C_ADDR: str(_a(p, 'address') or _a(u, 'address')),
                     C_CID: str(_a(p, 'national_id', 'citizen_id', 'id_card', 'cid')),
                     C_BIRTH: _dt(core, _a(p, 'birth_date', 'dob', 'date_of_birth')),
                     C_CONSENT: _consent(p, u), 'จำนวนนัด': int(cnt.get(p.id, 0)),
                     'นัดล่าสุด': _dt(core, last.get(p.id)) or '-',
                     'สมัครเมื่อ': _dt(core, _a(u, 'created_at') or _a(p, 'created_at'))})
    return pd.DataFrame(rows)


def load_doctors(core, db) -> pd.DataFrame:
    Pr, U, PT, T = core.Provider, core.User, core.ProviderTenant, core.Tenant
    profs = _profiles(db)
    aff: dict[str, list] = {}
    for pt, t in db.execute(select(PT, T).join(T, T.id == PT.tenant_id)).all():
        aff.setdefault(pt.provider_id, []).append(t)
    rows = []
    for pr, u in db.execute(select(Pr, U).join(U, U.id == Pr.user_id)).all():
        ts = aff.get(pr.id, [])
        solo = next((t for t in ts if t.type == 'SOLO_DOCTOR'), None)
        home = solo or (ts[0] if ts else None)
        prof = profs.get(solo.id) if solo else None
        det = _details(prof)
        rows.append({'_id': pr.id, '_tid': home.id if home else '',
                     'ประเภทแพทย์': 'แพทย์อิสระ' if solo else 'แพทย์ในสังกัดคลินิก',
                     C_NAME: u.full_name or '', C_EMAIL: u.email or '',
                     C_PHONE: str((prof.contact_phone if prof else '') or _a(u, 'phone', 'mobile')),
                     C_ADDR: _addr(prof),
                     'เลขที่ใบอนุญาตประกอบวิชาชีพ (ว.)': pr.license_no or det.get('license_no', ''),
                     'ตรวจสอบใบอนุญาต': 'ตรวจแล้ว' if pr.license_verified else 'ยังไม่ตรวจ',
                     'สาขา': pr.specialty or det.get('specialty', ''), 'สังกัด': ', '.join(t.name for t in ts),
                     'สถานะ': pf.STATUS_TH.get(home.status, home.status) if home else '-'})
    return pd.DataFrame(rows)


def load_facilities(core, db) -> pd.DataFrame:
    profs, owners = _profiles(db), _owners(core, db)
    banks = {r[0] for r in db.execute(select(pf.BankAccount.tenant_id)
                                      .where(pf.BankAccount.status == 'VERIFIED')).all()}
    ph_addr = dict(db.execute(select(core.Pharmacy.tenant_id, core.Pharmacy.address)).all())
    types = {v['tenant_type']: k for k, v in FACILITY_TYPES.items()}
    rows = []
    for t in db.execute(select(core.Tenant).where(core.Tenant.type.in_(list(types)))
                        .order_by(core.Tenant.name)).scalars():
        code = types[t.type]
        prof, det = profs.get(t.id), _details(profs.get(t.id))
        k1, k2 = LICENSE_KEYS.get(code, ('', ''))
        ou = owners.get(t.id, [])
        owner = ou[0][0] if ou else None
        rows.append({'_id': t.id, '_code': code, 'ประเภท': FACILITY_TYPES[code]['label'], C_NAME: t.name,
                     'ชื่อตามทะเบียน': prof.legal_name if prof else '', C_TAX: prof.tax_id if prof else '',
                     C_ADDR: _addr(prof) or (ph_addr.get(t.id) or ''), C_EMAIL: owner.email if owner else '',
                     'ผู้ติดต่อ': (prof.contact_name if prof else '') or (owner.full_name if owner else ''),
                     'อีเมลผู้ติดต่อ': prof.contact_email if prof else '',
                     C_PHONE: prof.contact_phone if prof else '',
                     'ใบอนุญาตประกอบกิจการ / ทะเบียน': str(det.get(k1, '')) if k1 else '',
                     'ใบอนุญาตดำเนินการ / เลขอ้างอิง': str(det.get(k2, '')) if k2 else '',
                     'บัญชีธนาคาร': 'ตรวจแล้ว' if t.id in banks else 'ยังไม่ตรวจ',
                     'สถานะ': pf.STATUS_TH.get(t.status, t.status),
                     'สมัครเมื่อ': _dt(core, prof.created_at if prof else _a(t, 'created_at'))})
    return pd.DataFrame(rows)


def load_tenants(core, db) -> pd.DataFrame:
    profs, owners = _profiles(db), _owners(core, db)
    rows = []
    for t in db.execute(select(core.Tenant).order_by(core.Tenant.name)).scalars():
        prof = profs.get(t.id)
        ou = owners.get(t.id, [])
        owner = ou[0][0] if ou else None
        rows.append({'_id': t.id, 'ประเภท': TYPE_LABEL.get(t.type, t.type), C_NAME: t.name, 'รหัสเทนแนนต์': t.slug,
                     'เจ้าของ / ผู้ดูแล': owner.full_name if owner else '', C_EMAIL: owner.email if owner else '',
                     C_PHONE: str((prof.contact_phone if prof else '') or _a(owner, 'phone', 'mobile')),
                     C_ADDR: _addr(prof), C_TAX: prof.tax_id if prof else '', 'แพ็กเกจ': t.plan_code or '',
                     '% ส่วนแบ่งแพลตฟอร์ม': t.share_pct, 'จำนวนสมาชิก': len(ou),
                     'สถานะ': pf.STATUS_TH.get(t.status, t.status), 'สมัครเมื่อ': _dt(core, _a(t, 'created_at'))})
    return pd.DataFrame(rows)


LOADERS = {'PATIENT': load_patients, 'DOCTOR': load_doctors, 'FACILITY': load_facilities, 'TENANT': load_tenants}
HINTS = {'PATIENT': 'ชื่อ อีเมล เบอร์โทร หรือเลขบัตรประชาชน', 'DOCTOR': 'ชื่อ อีเมล เบอร์โทร หรือเลข ว.',
         'FACILITY': 'ชื่อ เลขผู้เสียภาษี เลขใบอนุญาต อีเมล หรือเบอร์โทร', 'TENANT': 'ชื่อ รหัส อีเมล หรือเบอร์โทร'}


# =============================================================================
# 5. หน้าจอ
# =============================================================================
def _allowed(acc: dict, scope: str) -> list[str]:
    return [p for p in acc['purposes'] if p in PURPOSES and not (p == 'MARKETING' and scope == 'DOCTOR')]


def _reveal_box(core, ctx, acc, scope) -> str | None:
    key = 'dir_rev_' + scope
    r = st.session_state.get(key)
    if r and r['until'] > time.time():
        c1, c2 = st.columns([5, 1])
        c1.success(f'🔓 แสดงข้อมูลเต็ม · วัตถุประสงค์: {PURPOSES[r["purpose"]]} · '
                   f'ปิดอัตโนมัติในอีก {int((r["until"] - time.time()) // 60) + 1} นาที')
        if c2.button('🔒 ปิด', key=key + '_off'):
            st.session_state.pop(key, None)
            st.rerun()
        return r['purpose']
    st.session_state.pop(key, None)
    if not acc['full']:
        st.caption('🔒 ข้อมูลติดต่อแสดงบางส่วน · สิทธิ์ของท่านไม่รวมการดูข้อมูลเต็ม')
        return None
    allowed = _allowed(acc, scope)
    with st.expander('🔓 แสดงข้อมูลเต็ม (ต้องระบุวัตถุประสงค์ · ระบบบันทึกทุกครั้ง)'):
        if not allowed:
            st.caption('ไม่มีวัตถุประสงค์ที่ได้รับอนุญาตสำหรับหมวดนี้')
            return None
        with st.form(key + '_f'):
            p = st.selectbox('วัตถุประสงค์', allowed, format_func=PURPOSES.get)
            why = st.text_input('รายละเอียด / เลขที่เรื่อง (เช่น Ticket #123 ผู้ป่วยแจ้งชำระเงินไม่สำเร็จ) *',
                                max_chars=200)
            go = st.form_submit_button('แสดงข้อมูลเต็ม', type='primary')
        if go:
            if len(why.strip()) < 5:
                st.error('กรุณาระบุรายละเอียดอย่างน้อย 5 ตัวอักษร')
            else:
                st.session_state[key] = {'purpose': p, 'until': time.time() + REVEAL_MIN * 60}
                _log(core, ctx, 'VIEW_FULL', scope, p, 0, why.strip())
                st.rerun()
    return None


def _consented(df: pd.DataFrame, scope: str, purpose: str | None) -> pd.DataFrame:
    if purpose == 'MARKETING' and scope == 'PATIENT' and not df.empty:
        return df[df[C_CONSENT] == 'ยินยอม']
    return df


def _export_box(core, ctx, acc, scope, df, purpose) -> None:
    if not acc['export']:
        st.caption('สิทธิ์ของท่านไม่รวมการส่งออกไฟล์')
        return
    with st.expander('📥 ส่งออกผลการค้นหาเป็น Excel'):
        allowed = _allowed(acc, scope)
        if not allowed:
            st.caption('ไม่มีวัตถุประสงค์ที่ได้รับอนุญาต')
            return
        p = purpose or st.selectbox('วัตถุประสงค์ของการส่งออก', allowed, format_func=PURPOSES.get,
                                    key='dir_xp_' + scope)
        data = _consented(df, scope, p)
        masked = purpose is None
        out = (_masked(data) if masked else data)[[c for c in data.columns if not c.startswith('_')]]
        st.caption(f'{len(out):,} รายการ · ' + ('ข้อมูลปิดบังบางส่วน (เปิด "แสดงข้อมูลเต็ม" ก่อน หากต้องการไฟล์ข้อมูลเต็ม)'
                                              if masked else 'ข้อมูลเต็ม'))
        if p == 'MARKETING' and scope == 'PATIENT':
            st.caption('วัตถุประสงค์การตลาด: ไฟล์มีเฉพาะผู้ป่วยที่ยินยอมรับข่าวสาร')
        fkey = 'dir_file_' + scope
        if st.button('เตรียมไฟล์ Excel', key=fkey + '_mk', disabled=out.empty):
            with core.db_session() as db:
                s = pf.get_settings(db)
            meta = [('ผู้ส่งออก', f'{ctx.get("full_name", "")} ({ctx.get("email", "")})'),
                    ('วันเวลาที่ส่งออก', core.fmt_dt(core.utc_now())), ('หมวดข้อมูล', SCOPES[scope]),
                    ('วัตถุประสงค์', PURPOSES[p]), ('จำนวนรายการ', len(out)),
                    ('รูปแบบข้อมูล', 'ปิดบังบางส่วน' if masked else 'ข้อมูลเต็ม'),
                    ('ผู้ควบคุมข้อมูลส่วนบุคคล', s.get('company_name') or '-'),
                    ('เจ้าหน้าที่คุ้มครองข้อมูล (DPO)', f'{s.get("pdpa_dpo_name", "")} {s.get("pdpa_dpo_email", "")}'.strip() or '-'),
                    ('คำเตือน', 'ไฟล์นี้มีข้อมูลส่วนบุคคลตาม พ.ร.บ.คุ้มครองข้อมูลส่วนบุคคล พ.ศ. 2562 ใช้ตามวัตถุประสงค์ที่ระบุเท่านั้น '
                                'ห้ามส่งต่อบุคคลอื่น เก็บในที่ปลอดภัย และลบเมื่อใช้งานเสร็จ')]
            st.session_state[fkey] = (_xlsx(out, meta), p, len(out), masked)
        f = st.session_state.get(fkey)
        if f:
            name = f'teleseven_{scope.lower()}_{core.today_th().isoformat()}.xlsx'
            st.download_button('ดาวน์โหลด Excel (.xlsx)', f[0], file_name=name, key=fkey + '_dl', type='primary',
                               mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                               on_click=_log, args=(core, ctx, 'EXPORT', scope, f[1], f[2],
                                                    'ปิดบังบางส่วน' if f[3] else 'ข้อมูลเต็ม'))


def _detail(core, scope, row, masked) -> None:
    mm = (lambda fn, v: fn(v)) if masked else (lambda fn, v: v or '')
    appts, mem, bk, dc = [], [], [], []
    with core.db_session() as db:
        if scope in ('PATIENT', 'DOCTOR'):
            A = core.Appointment
            col = A.patient_id if scope == 'PATIENT' else A.provider_id
            for a in db.execute(select(A).where(col == row['_id']).order_by(A.starts_at.desc()).limit(10)).scalars():
                pt = db.get(core.Patient, a.patient_id)
                pu = db.get(core.User, pt.user_id) if pt else None
                pr = db.get(core.Provider, a.provider_id)
                du = db.get(core.User, pr.user_id) if pr else None
                t = db.get(core.Tenant, a.tenant_id)
                appts.append({'วันเวลานัด': core.fmt_dt(a.starts_at), 'ผู้ป่วย': pu.full_name if pu else '-',
                              'แพทย์': du.full_name if du else '-', 'สถานพยาบาล': t.name if t else '-',
                              'ช่องทาง': core.MODE_LABEL.get(a.consult_mode, a.consult_mode),
                              'สถานะ': APPT_STATUS.get(a.status, a.status)})
        tid = row.get('_tid') if scope == 'DOCTOR' else (row['_id'] if scope in ('FACILITY', 'TENANT') else None)
        if tid:
            for u, r in db.execute(select(core.User, core.TenantMember.role_code)
                                   .join(core.TenantMember, core.TenantMember.user_id == core.User.id)
                                   .where(core.TenantMember.tenant_id == tid)).all():
                mem.append({'ชื่อ': u.full_name, 'อีเมล': mm(mask_email, u.email),
                            'บทบาท': core.ROLE_LABEL.get(r, r)})
            for b in db.execute(select(pf.BankAccount).where(pf.BankAccount.tenant_id == tid)
                                .order_by(pf.BankAccount.created_at.desc())).scalars():
                bk.append({'ธนาคาร': pf.BANKS.get(b.bank_code, b.bank_code), 'ชื่อบัญชี': b.account_name,
                           'เลขที่บัญชี': pf.mask_account(b.account_number) if masked else b.account_number,
                           'สถานะ': pf.STATUS_TH.get(b.status, b.status)})
            for d in db.execute(select(pf.PartnerDocument.label, pf.PartnerDocument.filename,
                                       pf.PartnerDocument.status, pf.PartnerDocument.created_at)
                                .where(pf.PartnerDocument.tenant_id == tid)).all():
                dc.append({'เอกสาร': d[0], 'ไฟล์': d[1], 'สถานะ': pf.STATUS_TH.get(d[2], d[2]),
                           'ส่งเมื่อ': core.fmt_dt(d[3])})
    if scope in ('PATIENT', 'DOCTOR'):
        st.markdown('**นัดหมายล่าสุด 10 รายการ**')
        st.dataframe(appts or [{'นัดหมาย': 'ยังไม่มี'}], hide_index=True)
    if mem:
        st.markdown('**สมาชิกในบัญชี**')
        st.dataframe(mem, hide_index=True)
    if bk:
        st.markdown('**บัญชีธนาคาร**')
        st.dataframe(bk, hide_index=True)
    if dc:
        st.markdown('**เอกสารที่ส่งมา**')
        st.dataframe(dc, hide_index=True)


def _detail_box(core, ctx, scope, df, view, purpose) -> None:
    if df.empty:
        return
    names = dict(zip(df['_id'], df[C_NAME]))
    with st.expander('🔍 ดูรายละเอียดรายบุคคล / รายองค์กร'):
        sel = st.selectbox('เลือกรายการจากผลการค้นหา', [''] + df['_id'].tolist()[:500], key='dir_sel_' + scope,
                           format_func=lambda i: '— เลือก —' if not i else str(names.get(i, i)))
        if not sel:
            return
        lk = 'dir_logged_' + scope
        if st.session_state.get(lk) != sel:
            st.session_state[lk] = sel
            _log(core, ctx, 'DETAIL', scope, purpose or '', 1, str(names.get(sel, sel))[:100])
        vrow = view[view['_id'] == sel].iloc[0].to_dict()
        st.dataframe([{'รายการ': k, 'ข้อมูล': str(v)} for k, v in vrow.items() if not k.startswith('_')],
                     hide_index=True)
        _detail(core, scope, df[df['_id'] == sel].iloc[0].to_dict(), purpose is None)


def _render_scope(core, ctx, acc, scope) -> None:
    with core.db_session() as db:
        df = LOADERS[scope](core, db)
    if df.empty:
        st.info('ยังไม่มีข้อมูลในหมวดนี้')
        return
    c1, c2, c3 = st.columns([2.2, 1.3, 1])
    q = c1.text_input('🔎 ค้นหา', placeholder=HINTS[scope], key='dir_q_' + scope)
    if scope == 'PATIENT':
        v = c2.selectbox('การยินยอมรับข่าวสาร', ['ทั้งหมด', 'ยินยอม', 'ไม่ยินยอม', 'ไม่มีข้อมูล'], key='dir_pc')
        df = df if v == 'ทั้งหมด' else df[df[C_CONSENT] == v]
    elif scope == 'DOCTOR':
        v = c2.selectbox('ประเภทแพทย์', ['แพทย์อิสระ', 'แพทย์ในสังกัดคลินิก', 'ทั้งหมด'], key='dir_dk')
        df = df if v == 'ทั้งหมด' else df[df['ประเภทแพทย์'] == v]
    elif scope == 'FACILITY':
        v = c2.selectbox('ประเภทพาร์ทเนอร์', ['ALL'] + list(FACILITY_TYPES), key='dir_fk',
                         format_func=lambda k: 'ทุกประเภท' if k == 'ALL' else FACILITY_TYPES[k]['label'])
        df = df if v == 'ALL' else df[df['_code'] == v]
    else:
        v = c2.selectbox('ประเภท', ['ทุกประเภท'] + sorted(df['ประเภท'].astype(str).unique()), key='dir_tk')
        df = df if v == 'ทุกประเภท' else df[df['ประเภท'] == v]
    if 'สถานะ' in df.columns and not df.empty:
        v = c3.selectbox('สถานะ', ['ทั้งหมด'] + sorted(df['สถานะ'].astype(str).unique()), key='dir_st_' + scope)
        df = df if v == 'ทั้งหมด' else df[df['สถานะ'] == v]
    df = _search(df, q)
    purpose = _reveal_box(core, ctx, acc, scope)
    df = _consented(df, scope, purpose)
    if purpose == 'MARKETING' and scope == 'PATIENT':
        st.warning('วัตถุประสงค์การตลาด: แสดงเฉพาะผู้ป่วยที่ยินยอมรับข่าวสารเท่านั้น')
    view = df if purpose else _masked(df)
    vis = [c for c in df.columns if not c.startswith('_')]
    st.caption(f'พบ {len(df):,} รายการ' + (f' · แสดง {MAX_VIEW:,} รายการแรก (ส่งออก Excel ได้ครบ)'
                                           if len(df) > MAX_VIEW else ''))
    if df.empty:
        st.info('ไม่พบข้อมูลตามเงื่อนไข')
        return
    st.dataframe(view[vis].head(MAX_VIEW), hide_index=True)
    _export_box(core, ctx, acc, scope, df, purpose)
    _detail_box(core, ctx, scope, df, view, purpose)


def _render_pdpa(core, ctx) -> None:
    with core.db_session() as db:
        s = pf.get_settings(db)
    st.markdown('#### 1 · ผู้ควบคุมข้อมูลส่วนบุคคลและเจ้าหน้าที่คุ้มครองข้อมูล')
    with st.form('dir_pdpa_org'):
        a, b = st.columns(2)
        ctrl = a.text_input('ผู้ควบคุมข้อมูลส่วนบุคคล (ชื่อนิติบุคคล)', value=s.get('company_name', ''))
        rep = b.text_input('ผู้แทนผู้ควบคุมข้อมูล (ผู้มีอำนาจลงนาม)', value=s.get('pdpa_controller_rep', ''))
        a, b, c = st.columns(3)
        dn = a.text_input('ชื่อเจ้าหน้าที่คุ้มครองข้อมูล (DPO)', value=s.get('pdpa_dpo_name', ''))
        de = b.text_input('อีเมล DPO', value=s.get('pdpa_dpo_email', ''))
        dp = c.text_input('โทรศัพท์ DPO', value=s.get('pdpa_dpo_phone', ''))
        ret = st.text_input('ระยะเวลาเก็บรักษาข้อมูล (ตามนโยบายความเป็นส่วนตัว)', value=s.get('pdpa_retention', ''))
        go = st.form_submit_button('บันทึก', type='primary')
    if go:
        if de.strip() and not pf.EMAIL_RE.fullmatch(de.strip()):
            st.error('อีเมล DPO ไม่ถูกต้อง')
        else:
            with core.db_session() as db:
                pf.save_settings(db, {'company_name': ctrl.strip(), 'pdpa_controller_rep': rep.strip(),
                                      'pdpa_dpo_name': dn.strip(), 'pdpa_dpo_email': de.strip(),
                                      'pdpa_dpo_phone': dp.strip(), 'pdpa_retention': ret.strip()})
            _log(core, ctx, 'ORG', '', '', 0, f'{ctrl} / DPO {dn}')
            core.flash(True, 'บันทึกข้อมูลผู้ควบคุมข้อมูลแล้ว')
    st.caption('ชื่อนิติบุคคลช่องนี้ใช้ร่วมกับระบบบัญชี (ข้อมูลบริษัทในหนังสือรับรอง 50 ทวิ)')

    st.markdown('#### 2 · มอบสิทธิ์เข้าถึงทะเบียนผู้ใช้ (Managed users)')
    with st.form('dir_grant'):
        email = st.text_input('อีเมลผู้ใช้ที่ได้รับสิทธิ์ (ต้องมีบัญชีในแอปแล้ว) *')
        a, b = st.columns(2)
        role = a.selectbox('บทบาทตาม PDPA', list(PDPA_ROLES), index=2, format_func=PDPA_ROLES.get)
        exp = b.date_input('สิทธิ์หมดอายุ', value=core.today_th() + timedelta(days=90), min_value=core.today_th())
        scopes = st.multiselect('หมวดข้อมูลที่เข้าถึงได้', list(SCOPES), default=['PATIENT'], format_func=SCOPES.get)
        purposes = st.multiselect('วัตถุประสงค์ที่อนุญาต', list(PURPOSES), default=['SUPPORT'],
                                  format_func=PURPOSES.get)
        a, b = st.columns(2)
        full = a.checkbox('ดูข้อมูลเต็มได้ (ต้องระบุวัตถุประสงค์ทุกครั้ง)')
        export = b.checkbox('ส่งออก Excel ได้')
        ref = st.text_input('เอกสารอ้างอิง (คำสั่งแต่งตั้ง / สัญญาประมวลผลข้อมูล DPA / สัญญารักษาความลับ)')
        go = st.form_submit_button('มอบสิทธิ์', type='primary')
    if go:
        core.flash(*grant(core, ctx, email, role, scopes, purposes, full, export, ref, exp))
    with core.db_session() as db:
        gs = [(g.id, g.email, g.full_name, g.pdpa_role, json.loads(g.scopes_json or '[]'),
               json.loads(g.purposes_json or '[]'), g.can_view_full, g.can_export, g.expires_at, g.revoked,
               g.legal_ref) for g in db.execute(select(DirGrant).order_by(DirGrant.created_at.desc())
                                                .limit(300)).scalars()]
    now = pf._now()
    if gs:
        st.dataframe([{'ผู้ได้รับสิทธิ์': f'{g[2]} ({g[1]})', 'บทบาท': PDPA_ROLES.get(g[3], g[3]),
                       'หมวดข้อมูล': ', '.join(SCOPES.get(x, x) for x in g[4]),
                       'วัตถุประสงค์': ', '.join(PURPOSES.get(x, x).split(' (')[0] for x in g[5]),
                       'ดูเต็ม': 'ได้' if g[6] else '-', 'ส่งออก': 'ได้' if g[7] else '-',
                       'หมดอายุ': core.fmt_dt(g[8]) if g[8] else '-', 'เอกสารอ้างอิง': g[10] or '',
                       'สถานะ': 'ยกเลิกแล้ว' if g[9] else ('หมดอายุ' if g[8] and g[8] < now else 'ใช้งาน')}
                      for g in gs], hide_index=True)
        active = {g[0]: g for g in gs if not g[9] and not (g[8] and g[8] < now)}
        if active:
            c1, c2 = st.columns([3, 1])
            gid = c1.selectbox('ยกเลิกสิทธิ์ของ', list(active), key='dir_rv_sel',
                               format_func=lambda i: f'{active[i][2]} ({active[i][1]})')
            if c2.button('ยกเลิกสิทธิ์', key='dir_rv_go'):
                core.flash(*revoke(core, ctx, gid))
    else:
        st.caption('ยังไม่มีการมอบสิทธิ์ · ปัจจุบันเข้าถึงได้เฉพาะ Super Admin')

    st.markdown('#### 3 · บันทึกการเข้าถึงข้อมูล (Access log)')
    with core.db_session() as db:
        logs = [{'วันเวลา': core.fmt_dt(l.created_at), 'ผู้ใช้': l.email, 'การกระทำ': ACTION_TH.get(l.action, l.action),
                 'หมวด': ', '.join(SCOPES.get(x, x) for x in (l.scope or '').split(',') if x),
                 'วัตถุประสงค์': ', '.join(PURPOSES.get(x, x).split(' (')[0] for x in (l.purpose or '').split(',') if x),
                 'จำนวนรายการ': l.rows, 'รายละเอียด': l.detail or ''}
                for l in db.execute(select(DirAccessLog).order_by(DirAccessLog.created_at.desc())
                                    .limit(2000)).scalars()]
    if logs:
        st.dataframe(logs, hide_index=True)
        st.download_button('ดาวน์โหลดบันทึกการเข้าถึง (Excel)',
                           _xlsx(pd.DataFrame(logs), [('ส่งออกโดย', ctx.get('email', '')),
                                                      ('วันเวลา', core.fmt_dt(core.utc_now()))]),
                           file_name=f'pdpa_access_log_{core.today_th().isoformat()}.xlsx', key='dir_log_dl',
                           mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    else:
        st.caption('ยังไม่มีบันทึก')


def render_directory(core, ctx) -> None:
    acc = access(core, ctx)
    if acc is None:
        st.error('ท่านไม่มีสิทธิ์เข้าถึงทะเบียนผู้ใช้ กรุณาติดต่อผู้ควบคุมข้อมูลส่วนบุคคลของบริษัท')
        return
    st.caption(f'สิทธิ์ของท่าน: {PDPA_ROLES.get(acc["role"], acc["role"])}'
               + (' · ดูข้อมูลเต็มได้เมื่อระบุวัตถุประสงค์' if acc['full'] else ' · ดูข้อมูลแบบปิดบังบางส่วน')
               + (f' · สิทธิ์หมดอายุ {core.fmt_dt(acc["expires"])}' if acc['expires'] else ''))
    labels = {**SCOPES, 'PDPA': '🛡️ สิทธิ์การเข้าถึงข้อมูล (PDPA)'}
    opts = [s for s in SCOPES if s in acc['scopes']] + (['PDPA'] if acc['admin'] else [])
    sel = st.radio('หมวดข้อมูล', opts, horizontal=True, format_func=labels.get, key='dir_scope')
    if sel == 'PDPA':
        _render_pdpa(core, ctx)
    else:
        _render_scope(core, ctx, acc, sel)


def render_page(core, ctx) -> None:
    st.title('ทะเบียนผู้ใช้และข้อมูลติดต่อ')
    core.show_flash()
    render_directory(core, ctx)