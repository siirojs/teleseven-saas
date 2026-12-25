# =============================================================================
# Doctor_appointment.py — ระบบตารางนัดหมายแพทย์ (One system · One stop service)
#
# ทำงานร่วมกับ app.py: ใช้ฐานข้อมูล ผู้ใช้ สิทธิ์ การชำระเงิน (Split Engine)
# กระเป๋าเงิน และเลข HN จาก OpenMRS ชุดเดียวกัน
# ไฟล์นี้ไม่ import app.py — app.py ส่งทุกอย่างมาให้ผ่านตัวแปร core
#
# ผู้ป่วย  : จองนัดแบบปฏิทิน · ดูนัด · เลื่อนนัด · ยกเลิก (คืนเงินตามนโยบาย)
# แพทย์    : ตารางรายวัน · รายสัปดาห์ · เช็กอิน/เริ่มตรวจ · ตั้งเวลาทำงานและปิดเวลา
# คลินิก   : ทุกอย่างของแพทย์สำหรับแพทย์ทุกคนในคลินิก + จองนัดแทนผู้ป่วย
# แพลตฟอร์ม: ภาพรวมการนัดทั้งระบบ
#
# ตารางที่เพิ่ม: appt_details, appt_history, doctor_schedules, doctor_blocks
# (app.py สร้างตารางเหล่านี้ให้ใน get_db() และลบให้เมื่อรีเซ็ต)
# =============================================================================
from __future__ import annotations

import calendar
import csv
import html
import io
import uuid
from datetime import date, datetime, time, timedelta, timezone

import altair as alt
import streamlit as st
from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text, UniqueConstraint, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, aliased
from stripe_payment import create_booking_checkout, is_stripe_enabled, verify_checkout_session

# =============================================================================
# 1. ตั้งค่าและนโยบาย
# =============================================================================
STRICT_TIME_RULES = False   # True = เช็กอินได้เฉพาะวันนัด และบันทึกไม่มาได้หลังเวลานัด 15 นาที
REFUND_HOURS = 24
RESCHEDULE_MIN_HOURS = 2
MAX_RESCHEDULE = 2
BOOK_AHEAD_DAYS = 60
LEAD_MINUTES = 30
DEFAULT_START, DEFAULT_END, DEFAULT_STEP = '09:00', '17:00', 15
DEFAULT_WORKDAYS = range(0, 6)  # จันทร์–เสาร์

WEEKDAYS_TH = ['จันทร์', 'อังคาร', 'พุธ', 'พฤหัสบดี', 'ศุกร์', 'เสาร์', 'อาทิตย์']
WEEKDAYS_SHORT = ['จ.', 'อ.', 'พ.', 'พฤ.', 'ศ.', 'ส.', 'อา.']
CAL_HEAD = ['อา.', 'จ.', 'อ.', 'พ.', 'พฤ.', 'ศ.', 'ส.']
MONTHS_TH = ['มกราคม', 'กุมภาพันธ์', 'มีนาคม', 'เมษายน', 'พฤษภาคม', 'มิถุนายน',
             'กรกฎาคม', 'สิงหาคม', 'กันยายน', 'ตุลาคม', 'พฤศจิกายน', 'ธันวาคม']
MONTHS_SHORT = ['ม.ค.', 'ก.พ.', 'มี.ค.', 'เม.ย.', 'พ.ค.', 'มิ.ย.', 'ก.ค.', 'ส.ค.', 'ก.ย.', 'ต.ค.', 'พ.ย.', 'ธ.ค.']

VISIT_TYPES = {
    'NEW': 'ผู้ป่วยใหม่',
    'FOLLOW_UP': 'ติดตามอาการ',
    'URGENT': 'อาการเร่งด่วน',
    'REFILL': 'ต่อยา / รับยาเดิม',
    'CHECKUP': 'ตรวจสุขภาพ',
    'VACCINE': 'ปรึกษาวัคซีน',
}
# code: (ชื่อ, สีพื้น, สีตัวอักษร, ไอคอน, สีกราฟ)
STATUS = {
    'CONFIRMED': ('นัดแล้ว', '#DBEAFE', '#1E40AF', '●', '#3B82F6'),
    'CHECKED_IN': ('มาแล้ว · รอตรวจ', '#FEF3C7', '#92400E', '◆', '#F59E0B'),
    'IN_CONSULT': ('กำลังตรวจ', '#EDE9FE', '#5B21B6', '▶', '#8B5CF6'),
    'COMPLETED': ('ตรวจเสร็จ', '#DCFCE7', '#166534', '✓', '#22C55E'),
    'NO_SHOW': ('ไม่มา', '#FEE2E2', '#991B1B', '✕', '#EF4444'),
    'CANCELLED': ('ยกเลิก', '#F3F4F6', '#6B7280', '–', '#9CA3AF'),
}
STATUS_ORDER = list(STATUS)
ACTIVE = {'CONFIRMED', 'CHECKED_IN', 'IN_CONSULT'}
BLOCK_REASONS = ['พักกลางวัน', 'ประชุม', 'ลา', 'ออกหน่วย / ไม่อยู่', 'อื่น ๆ']
OFF_BG = 'repeating-linear-gradient(45deg,#F9FAFB,#F9FAFB 6px,#EEF2F7 6px,#EEF2F7 12px)'

CSS = """
<style>
.da-wrap {overflow-x:auto;}
.da-table {border-collapse:collapse; width:100%; font-size:0.88rem;}
.da-table th {background:#1B2A4A; color:#FFFFFF; padding:8px 6px; text-align:center; font-weight:600; border:1px solid #1B2A4A;}
.da-table td {border:1px solid #E5E7EB; padding:6px 8px; vertical-align:middle;}
.da-time {background:#F3F4F6; font-weight:700; text-align:center; white-space:nowrap; width:64px;}
.da-pill {display:inline-block; padding:2px 10px; border-radius:999px; font-size:0.78rem; font-weight:600; white-space:nowrap;}
.da-cell {border-radius:6px; padding:4px 6px; font-size:0.8rem; line-height:1.3;}
.da-muted {color:#9CA3AF;}
.da-card {border:1px solid #E5E7EB; border-radius:14px; padding:16px 18px; background:#FFFFFF; line-height:1.7;}
.da-head {display:flex; gap:24px; flex-wrap:wrap; align-items:baseline; margin:4px 0 8px 0;}
.da-title {font-size:1.25rem; font-weight:800; color:#1B2A4A;}
.da-today {background:#FDE68A !important; color:#1B2A4A !important;}
</style>
"""


# =============================================================================
# 2. ตารางฐานข้อมูลเพิ่มเติม (ใช้ฐานข้อมูลเดียวกับ app.py)
# =============================================================================
def _uid() -> str:
    return uuid.uuid4().hex


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class DBase(DeclarativeBase):
    pass


class ApptDetail(DBase):
    __tablename__ = 'appt_details'
    id = Column(String(32), primary_key=True, default=_uid)
    appointment_id = Column(String(32), unique=True, index=True, nullable=False)
    visit_type = Column(String(16), default='NEW')
    contact_phone = Column(String(32))
    flow_status = Column(String(16), default='')        # '', CHECKED_IN, IN_CONSULT
    patient_confirmed = Column(Boolean, default=False)
    checked_in_at = Column(DateTime)
    consult_started_at = Column(DateTime)
    note = Column(Text)
    reschedule_count = Column(Integer, default=0)
    cancel_reason = Column(Text)
    booked_by = Column(String(32))
    created_at = Column(DateTime, default=_now)
    booked_by = Column(String(32))                              # บรรทัด 119 (เดิม)
    created_at = Column(DateTime, default=_now)                 # บรรทัด 120 (เดิม)
    receipt_url = Column(Text)                                  # ← เพิ่มบรรทัด 121 (ลิงก์ e-Slip จาก Stripe)
    stripe_session_id = Column(String(128), index=True)         # ← เพิ่มบรรทัด 122 (รหัสอ้างอิง Stripe)
    receipt_no = Column(String(32), unique=True, index=True)    # ← เพิ่มบรรทัด 123 (เลขที่ใบเสร็จทางการ ห้ามซ้ำ)
    receipt_issued_at = Column(DateTime)                        # ← เพิ่มบรรทัด 124 (วันเวลาที่ออกใบเสร็จ PDF)


class ApptHistory(DBase):
    __tablename__ = 'appt_history'
    id = Column(String(32), primary_key=True, default=_uid)
    appointment_id = Column(String(32), index=True, nullable=False)
    action = Column(String(32), nullable=False)
    from_value = Column(String(64))
    to_value = Column(String(64))
    actor_id = Column(String(32))
    created_at = Column(DateTime, default=_now)


class DoctorSchedule(DBase):
    __tablename__ = 'doctor_schedules'
    id = Column(String(32), primary_key=True, default=_uid)
    provider_id = Column(String(32), index=True, nullable=False)
    tenant_id = Column(String(32), index=True, nullable=False)
    weekday = Column(Integer, nullable=False)           # 0 = จันทร์
    start_time = Column(String(5), nullable=False)
    end_time = Column(String(5), nullable=False)
    slot_minutes = Column(Integer, default=15)
    is_active = Column(Boolean, default=True)
    __table_args__ = (UniqueConstraint('provider_id', 'tenant_id', 'weekday', name='uq_doctor_schedule'),)


class DoctorBlock(DBase):
    # ปิดเวลาของแพทย์ มีผลทุกเทนแนนต์ เพราะแพทย์อยู่ได้ที่เดียวในเวลาเดียวกัน
    __tablename__ = 'doctor_blocks'
    id = Column(String(32), primary_key=True, default=_uid)
    provider_id = Column(String(32), index=True, nullable=False)
    tenant_id = Column(String(32))
    starts_at = Column(DateTime, nullable=False)        # UTC
    ends_at = Column(DateTime, nullable=False)
    reason = Column(String(255))
    created_by = Column(String(32))
    created_at = Column(DateTime, default=_now)

class ReceiptCounter(DBase):
    """ตารางคุมเลขรันใบเสร็จแยกตามเดือน (YYYYMM) ป้องกันเลขซ้ำเมื่อมีผู้ใช้พร้อมกัน"""
    __tablename__ = 'receipt_counters'
    period = Column(String(6), primary_key=True)          # เช่น '202612'
    last_seq = Column(Integer, nullable=False, default=0)


def issue_receipt_no(db, appt_id: str, prefix: str = 'RCP') -> str:
    """
    ออกเลขที่ใบเสร็จแบบ Running Number รูปแบบ RCP-YYYYMM-0001 (ตามเวลาไทย UTC+7)
    - ถ้าเคสนี้ออกเลขไปแล้ว จะคืนเลขเดิมทันที (ไม่รันเลขซ้ำ)
    - ใช้ Row Lock + Savepoint กัน Race Condition ทั้งบน PostgreSQL และ SQLite
    """
    detail = get_detail(db, appt_id)
    if detail.receipt_no:
        return detail.receipt_no

    th_now = datetime.now(timezone(timedelta(hours=7)))
    period = th_now.strftime('%Y%m')  # หากต้องการปี พ.ศ. เปลี่ยนเป็น f'{th_now.year + 543}{th_now.month:02d}'

    counter = db.execute(
        select(ReceiptCounter).where(ReceiptCounter.period == period).with_for_update()
    ).scalar_one_or_none()

    if counter is None:
        try:
            with db.begin_nested():
                counter = ReceiptCounter(period=period, last_seq=0)
                db.add(counter)
                db.flush()
        except IntegrityError:
            pass
        counter = db.execute(
            select(ReceiptCounter).where(ReceiptCounter.period == period).with_for_update()
        ).scalar_one()

    counter.last_seq += 1
    receipt_no = f'{prefix}-{period}-{counter.last_seq:04d}'

    detail.receipt_no = receipt_no
    detail.receipt_issued_at = _now()
    db.flush()
    return receipt_no

_SCHEMA_MIGRATED = False


def ensure_tables(core) -> None:
    global _SCHEMA_MIGRATED
    core.get_db()
    if _SCHEMA_MIGRATED:
        return
    from sqlalchemy import inspect, text
    with core.db_session() as db:
        bind = db.get_bind()
        cols = {c['name'] for c in inspect(bind).get_columns('appt_details')}
        alters = [
            ('receipt_url', 'ALTER TABLE appt_details ADD COLUMN receipt_url TEXT'),
            ('stripe_session_id', 'ALTER TABLE appt_details ADD COLUMN stripe_session_id VARCHAR(128)'),
            ('receipt_no', 'ALTER TABLE appt_details ADD COLUMN receipt_no VARCHAR(32)'),
            ('receipt_issued_at', 'ALTER TABLE appt_details ADD COLUMN receipt_issued_at TIMESTAMP'),
        ]
        for col_name, sql in alters:
            if col_name not in cols:
                db.execute(text(sql))
        if 'receipt_no' not in cols:
            db.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS uq_appt_details_receipt_no ON appt_details(receipt_no)'))
    _SCHEMA_MIGRATED = True


# =============================================================================
# 3. ตัวช่วย
# =============================================================================
def _btn(container, label: str, **kwargs):
    # ปุ่มเต็มความกว้าง ใช้ได้ทั้ง Streamlit รุ่นเก่า (use_container_width) และรุ่นใหม่ (width)
    try:
        return container.button(label, width='stretch', **kwargs)
    except TypeError:
        return container.button(label, use_container_width=True, **kwargs)


def _chart(container, chart) -> None:
    try:
        container.altair_chart(chart, width='stretch')
    except TypeError:
        container.altair_chart(chart, use_container_width=True)


def esc(value) -> str:
    return '' if value in (None, '') else html.escape(str(value))


def th_date(d: date) -> str:
    return f'{WEEKDAYS_SHORT[d.weekday()]} {d.day} {MONTHS_SHORT[d.month - 1]} {d.year + 543}'


def parse_hhmm(text: str) -> time:
    return datetime.strptime(text, '%H:%M').time()


def pill(code: str) -> str:
    label, bg, fg, icon, _ = STATUS[code]
    return f'<span class="da-pill" style="background:{bg};color:{fg}">{icon} {label}</span>'


def day_range_utc(core, d1: date, d2: date) -> tuple[datetime, datetime]:
    return core.th_to_utc(d1, '00:00'), core.th_to_utc(d2, '00:00') + timedelta(days=1)


def mask_phone(phone: str | None) -> str:
    if not phone:
        return ''
    return phone[:3] + 'xxx' + phone[-4:] if len(phone) >= 7 else 'xxx'


def derive_status(appt_status: str, flow: str | None) -> str:
    if appt_status == 'CONFIRMED':
        return flow or 'CONFIRMED'
    return appt_status if appt_status in STATUS else 'CONFIRMED'


def to_csv(rows: list[dict]) -> bytes:
    if not rows:
        return b''
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().encode('utf-8-sig')   # utf-8-sig ให้ Excel อ่านภาษาไทยได้


def _set_state(key: str, value) -> None:
    st.session_state[key] = value


def _reset_pick(key: str) -> None:
    st.session_state[key + '_day'] = None
    st.session_state[key + '_time'] = None
    st.session_state.pop(key + '_stripe_url', None)


def _pick_day(key: str, d: date) -> None:
    st.session_state[key + '_day'] = d
    st.session_state[key + '_time'] = None
    st.session_state.pop(key + '_stripe_url', None)


def _pick_time(key: str, t: str) -> None:
    st.session_state[key + '_time'] = t
    st.session_state.pop(key + '_stripe_url', None)


def _shift_month(mkey: str, step: int) -> None:
    m = st.session_state[mkey]
    st.session_state[mkey] = ((m + timedelta(days=32)).replace(day=1) if step > 0
                              else (m - timedelta(days=1)).replace(day=1))


def _shift_week(wkey: str, days: int) -> None:
    st.session_state[wkey] = st.session_state[wkey] + timedelta(days=days)


def get_detail(db, appt_id: str) -> ApptDetail:
    d = db.execute(select(ApptDetail).where(ApptDetail.appointment_id == appt_id)).scalar_one_or_none()
    if d is None:
        d = ApptDetail(appointment_id=appt_id, flow_status='', patient_confirmed=False, reschedule_count=0)
        db.add(d)
        db.flush()
    return d


def add_history(db, appt_id: str, action: str, from_value, to_value, actor_id) -> None:
    db.add(ApptHistory(appointment_id=appt_id, action=action[:32], from_value=str(from_value or '')[:64],
                       to_value=str(to_value or '')[:64], actor_id=actor_id))


# =============================================================================
# 4. ตารางเวลาทำงานและช่องว่าง
# =============================================================================
def get_schedule(db, provider_id: str, tenant_id: str | None) -> dict[int, tuple[str, str, int]]:
    rows = db.execute(select(DoctorSchedule).where(DoctorSchedule.provider_id == provider_id,
                                                   DoctorSchedule.tenant_id == tenant_id)).scalars().all()
    if not rows:
        return {w: (DEFAULT_START, DEFAULT_END, DEFAULT_STEP) for w in DEFAULT_WORKDAYS}
    return {r.weekday: (r.start_time, r.end_time, r.slot_minutes or DEFAULT_STEP) for r in rows if r.is_active}


def day_slots(sched: dict, day: date) -> list[str]:
    cfg = sched.get(day.weekday())
    if not cfg:
        return []
    start, end, step = cfg
    cur = datetime.combine(day, parse_hhmm(start))
    stop = datetime.combine(day, parse_hhmm(end))
    out = []
    while cur + timedelta(minutes=step) <= stop:
        out.append(cur.strftime('%H:%M'))
        cur += timedelta(minutes=step)
    return out


def availability(db, core, provider_id: str, tenant_id: str | None, d1: date, d2: date) -> dict[date, list[dict]]:
    """สถานะทุกช่วงเวลา: FREE ว่าง · BOOKED มีนัด (ทุกเทนแนนต์) · BLOCKED ปิดเวลา · PAST เลยเวลาจองแล้ว"""
    out: dict[date, list[dict]] = {}
    if d1 > d2:
        return out
    sched = get_schedule(db, provider_id, tenant_id)
    start_utc, end_utc = day_range_utc(core, d1, d2)
    booked = {core.to_th(r[0]).strftime('%Y-%m-%d %H:%M') for r in db.execute(
        select(core.Appointment.starts_at).where(
            core.Appointment.provider_id == provider_id, core.Appointment.status != 'CANCELLED',
            core.Appointment.starts_at >= start_utc, core.Appointment.starts_at < end_utc)).all()}
    blocks = db.execute(select(DoctorBlock).where(DoctorBlock.provider_id == provider_id,
                                                  DoctorBlock.starts_at < end_utc,
                                                  DoctorBlock.ends_at > start_utc)).scalars().all()
    cutoff = core.utc_now() + timedelta(minutes=LEAD_MINUTES)
    day = d1
    while day <= d2:
        items = []
        for t in day_slots(sched, day):
            slot_utc = core.th_to_utc(day, t)
            block = next((b for b in blocks if b.starts_at <= slot_utc < b.ends_at), None)
            if f'{day.isoformat()} {t}' in booked:
                state = 'BOOKED'
            elif block is not None:
                state = 'BLOCKED'
            elif slot_utc <= cutoff:
                state = 'PAST'
            else:
                state = 'FREE'
            items.append({'time': t, 'state': state, 'reason': block.reason if block else ''})
        out[day] = items
        day += timedelta(days=1)
    return out


# =============================================================================
# 5. ดึงข้อมูลนัดหมาย
# =============================================================================
def load_rows(db, core, start_utc: datetime, end_utc: datetime, tenant_id: str | None = None,
              provider_ids: list[str] | None = None, patient_id: str | None = None) -> list[dict]:
    a_model = core.Appointment
    pu = aliased(core.User)
    du = aliased(core.User)
    q = (select(a_model, pu.full_name.label('patient_name'), du.full_name.label('doctor_name'),
                                core.Tenant.name.label('tenant_name'),
                core.Provider.license_no.label('doctor_license'))
         .join(core.Patient, core.Patient.id == a_model.patient_id)
         .join(pu, pu.id == core.Patient.user_id)
         .join(core.Provider, core.Provider.id == a_model.provider_id)
         .join(du, du.id == core.Provider.user_id)
         .join(core.Tenant, core.Tenant.id == a_model.tenant_id)
         .where(a_model.starts_at >= start_utc, a_model.starts_at < end_utc)
         .order_by(a_model.starts_at))
    if tenant_id:
        q = q.where(a_model.tenant_id == tenant_id)
    if provider_ids is not None:
        if not provider_ids:
            return []
        q = q.where(a_model.provider_id.in_(provider_ids))
    if patient_id:
        q = q.where(a_model.patient_id == patient_id)
    result = db.execute(q).all()
    appt_ids = [row[0].id for row in result]
    patient_ids = list({row[0].patient_id for row in result})
    details, hns = {}, {}
    if appt_ids:
        details = {d.appointment_id: d for d in db.execute(
            select(ApptDetail).where(ApptDetail.appointment_id.in_(appt_ids))).scalars()}
        hns = {lk.patient_id: lk.openmrs_identifier for lk in db.execute(
            select(core.EmrPatientLink).where(core.EmrPatientLink.patient_id.in_(patient_ids))).scalars()
            if lk.openmrs_identifier}
    rows = []
    for appt, patient_name, doctor_name, tenant_name, doctor_license in result:
        d = details.get(appt.id)
        local = core.to_th(appt.starts_at)
        visit = d.visit_type if d else None
        rows.append({
            'id': appt.id, 'date': local.date(), 'time': local.strftime('%H:%M'), 'starts_at': appt.starts_at,
            'code': derive_status(appt.status, d.flow_status if d else ''),
            'patient_id': appt.patient_id, 'patient_name': patient_name or '-',
            'hn': hns.get(appt.patient_id) or 'TM-' + appt.patient_id[:6].upper(),
            'phone': (d.contact_phone if d else '') or '',
            'visit_type': visit, 'visit_label': VISIT_TYPES.get(visit, '-'),
            'mode': appt.consult_mode, 'mode_label': core.MODE_LABEL.get(appt.consult_mode, appt.consult_mode),
            'doctor_name': doctor_name or '-', 'provider_id': appt.provider_id,
            'tenant_id': appt.tenant_id, 'tenant_name': tenant_name or '-',
            'price': appt.price or 0.0, 'symptoms': appt.symptoms or '', 'diagnosis': appt.diagnosis or '',
            'note': (d.note if d else '') or '', 'reschedule_count': (d.reschedule_count if d else 0) or 0,
            'confirmed': bool(d.patient_confirmed) if d else False,
            'doctor_license': doctor_license or '-',
            'receipt_url': (d.receipt_url if d else '') or '',
            'stripe_session_id': (d.stripe_session_id if d else '') or '',
            'receipt_no': (d.receipt_no if d else '') or '',
            'receipt_issued_at': d.receipt_issued_at if d else None,
        })

    
    return rows


def build_scope(db, core, ctx: dict) -> dict:
    portal = core.ROLE_PORTAL.get(ctx['role'])
    scope = {'kind': portal, 'tenant_id': ctx['tenant_id'], 'tenant_name': ctx['tenant_name'],
             'tenant_status': ctx.get('tenant_status'), 'provider_ids': [], 'labels': {}, 'can_manage': False}
    if portal == 'PATIENT':
        scope['patient_id'] = core.get_patient(db, ctx['user_id']).id
        return scope
    q = (select(core.Provider.id, core.User.full_name, core.Provider.specialty)
         .join(core.User, core.User.id == core.Provider.user_id))
    if portal == 'DOCTOR':
        q = q.where(core.Provider.user_id == ctx['user_id'])
        scope['can_manage'] = True
    elif portal == 'CLINIC':
        q = (q.join(core.ProviderTenant, core.ProviderTenant.provider_id == core.Provider.id)
             .where(core.ProviderTenant.tenant_id == ctx['tenant_id']))
        scope['can_manage'] = True
    elif portal == 'PLATFORM':
        scope['tenant_id'] = None
    else:
        return scope
    for pid, name, spec in db.execute(q).all():
        scope['provider_ids'].append(pid)
        scope['labels'][pid] = f'{name} · {spec or "-"}'
    return scope


# =============================================================================
# 6. การทำรายการ (เชื่อมกับการชำระเงินและกระเป๋าเงินใน app.py)
# =============================================================================
def _take(core, db, wallet, amount: float, txn: str, note: str, src: str) -> None:
    # หักจาก Pending ก่อน ถ้าปลดยอดไปแล้วจึงหักจาก Available (ติดลบได้ = หนี้ที่หักจากรายได้รอบถัดไป)
    amount = round(amount, 2)
    if amount <= 0:
        return
    from_pending = round(min(amount, max(wallet.pending or 0.0, 0.0)), 2)
    rest = round(amount - from_pending, 2)
    if from_pending > 0:
        core.wallet_move(db, wallet, 'pending', -from_pending, txn, note, src)
    if rest > 0:
        core.wallet_move(db, wallet, 'available', -rest, txn, note + ' (หักจากยอดพร้อมโอน)', src)


def refund_consult(db, core, appt) -> float:
    pay = db.execute(select(core.Payment).where(core.Payment.appointment_id == appt.id,
                                                core.Payment.kind == 'CONSULT',
                                                core.Payment.status == 'PAID')).scalar_one_or_none()
    if pay is None:
        return 0.0
    pay.status = 'REFUNDED'
    note = 'คืนค่าปรึกษา นัด ' + appt.id[:8]
    wallet = core.get_wallet(db, 'PROVIDER', appt.provider_id, appt.tenant_id)
    _take(core, db, wallet, (pay.doctor_amount or 0.0) - (pay.tax_withheld or 0.0), 'REFUND_CONSULT', note, appt.id)
    if pay.tax_withheld:
        core.wallet_move(db, wallet, 'withheld', -pay.tax_withheld, 'TAX_REVERSED', 'คืนภาษีที่หักไว้', appt.id)
    if pay.clinic_amount:
        clinic_wallet = core.get_wallet(db, 'TENANT', appt.tenant_id, appt.tenant_id)
        _take(core, db, clinic_wallet, pay.clinic_amount, 'REFUND_CONSULT', note, appt.id)
    return pay.gross_amount or 0.0


def book(core, ctx, patient_user_id: str, pt_id: str, day: date, hhmm: str, mode: str,
         visit_type: str, symptoms: str, phone: str,
         receipt_url: str | None = None, stripe_session_id: str | None = None) -> tuple[bool, str]:
    try:
        with core.db_session() as db:
            pt = db.get(core.ProviderTenant, pt_id)
            if pt is None:
                return False, 'ไม่พบแพทย์ที่เลือก'

            slots = availability(db, core, pt.provider_id, pt.tenant_id, day, day).get(day, [])
            if not any(s['time'] == hhmm and s['state'] == 'FREE' for s in slots):
                return False, 'ช่วงเวลานี้ไม่ว่างแล้ว กรุณาเลือกเวลาใหม่'
            starts = core.th_to_utc(day, hhmm)
            ok, msg, appt_id = core.book_and_pay(db, {'user_id': patient_user_id}, pt_id, starts, mode, symptoms)
            if not ok:
                return False, msg
            db.add(ApptDetail(
                appointment_id=appt_id,
                visit_type=visit_type,
                contact_phone=(phone or '')[:32],
                flow_status='',
                patient_confirmed=False,
                reschedule_count=0,
                booked_by=ctx['user_id'],
                receipt_url=receipt_url,
                stripe_session_id=stripe_session_id,
            ))
            add_history(db, appt_id, 'BOOKED', '', 'CONFIRMED', ctx['user_id'])
            if ctx['user_id'] != patient_user_id:
                core.audit(db, ctx['user_id'], pt.tenant_id, 'BOOK_ON_BEHALF', 'appointment', appt_id)
    except IntegrityError:
        return False, 'ช่วงเวลานี้เพิ่งถูกจองไปเมื่อสักครู่ กรุณาเลือกเวลาใหม่'
    return True, msg



def act_flow(core, ctx, appt_id: str, action: str) -> tuple[bool, str]:
    now = core.utc_now()
    with core.db_session() as db:
        appt = db.get(core.Appointment, appt_id)
        if appt is None or appt.status != 'CONFIRMED':
            return False, 'นัดนี้ไม่อยู่ในสถานะที่ทำรายการได้ กรุณารีเฟรช'
        d = get_detail(db, appt_id)
        flow = d.flow_status or ''
        before = flow or appt.status
        local_day = core.to_th(appt.starts_at).date()
        if action == 'CONFIRM_CALL':
            d.patient_confirmed = True
            after, msg = 'PATIENT_CONFIRMED', 'บันทึกแล้วว่าผู้ป่วยยืนยันจะมาตามนัด'
        elif action == 'CHECK_IN':
            if flow:
                return False, 'ผู้ป่วยเช็กอินแล้ว'
            if STRICT_TIME_RULES and local_day != core.today_th():
                return False, 'เช็กอินได้เฉพาะวันนัด'
            d.flow_status, d.checked_in_at = 'CHECKED_IN', now
            after, msg = 'CHECKED_IN', 'เช็กอินแล้ว ผู้ป่วยรอตรวจ'
        elif action == 'UNDO_CHECK_IN':
            if flow != 'CHECKED_IN':
                return False, 'ยกเลิกเช็กอินได้เฉพาะผู้ป่วยที่ยังไม่เริ่มตรวจ'
            d.flow_status, d.checked_in_at = '', None
            after, msg = 'CONFIRMED', 'ยกเลิกการเช็กอินแล้ว'
        elif action == 'START':
            if flow != 'CHECKED_IN':
                return False, 'ต้องเช็กอินผู้ป่วยก่อนเริ่มตรวจ'
            d.flow_status, d.consult_started_at = 'IN_CONSULT', now
            after, msg = 'IN_CONSULT', 'เริ่มตรวจแล้ว ปิดการปรึกษาและสั่งยาได้ที่ "พื้นที่ทำงานของฉัน" → ห้องตรวจ'
        elif action == 'NO_SHOW':
            if flow:
                return False, 'ผู้ป่วยเช็กอินแล้ว บันทึกว่าไม่มาไม่ได้'
            if STRICT_TIME_RULES and now < appt.starts_at + timedelta(minutes=15):
                return False, 'บันทึกไม่มาได้หลังเวลานัด 15 นาที'
            appt.status = 'NO_SHOW'
            after, msg = 'NO_SHOW', 'บันทึกว่าผู้ป่วยไม่มาตามนัดแล้ว (ไม่คืนค่าปรึกษาตามนโยบาย)'
        else:
            return False, 'ไม่รู้จักคำสั่งนี้'
        add_history(db, appt_id, action, before, after, ctx['user_id'])
        core.audit(db, ctx['user_id'], appt.tenant_id, 'APPT_' + action, 'appointment', appt_id)
    return True, msg


def act_cancel(core, ctx, appt_id: str, reason: str, by_patient: bool) -> tuple[bool, str]:
    with core.db_session() as db:
        appt = db.get(core.Appointment, appt_id)
        if appt is None or appt.status != 'CONFIRMED':
            return False, 'นัดนี้ยกเลิกไม่ได้แล้ว'
        d = get_detail(db, appt_id)
        if (d.flow_status or '') == 'IN_CONSULT':
            return False, 'แพทย์เริ่มตรวจแล้ว ยกเลิกไม่ได้'
        hours = (appt.starts_at - core.utc_now()).total_seconds() / 3600
        refund = (not by_patient) or hours >= REFUND_HOURS
        appt.status = 'CANCELLED'
        d.flow_status = ''
        d.cancel_reason = (reason or '').strip() or 'ไม่ระบุ'
        amount = refund_consult(db, core, appt) if refund else 0.0
        add_history(db, appt_id, 'CANCEL', 'CONFIRMED', 'CANCELLED', ctx['user_id'])
        core.audit(db, ctx['user_id'], appt.tenant_id, 'APPT_CANCEL', 'appointment', appt_id, d.cancel_reason)
    if refund:
        return True, f'ยกเลิกนัดแล้ว คืนค่าปรึกษา {core.baht(amount)}'
    return True, f'ยกเลิกนัดแล้ว (ยกเลิกน้อยกว่า {REFUND_HOURS} ชั่วโมงก่อนนัด จึงไม่คืนค่าปรึกษาตามนโยบาย)'


def act_reschedule(core, ctx, appt_id: str, new_day: date, new_time: str, by_patient: bool) -> tuple[bool, str]:
    try:
        with core.db_session() as db:
            appt = db.get(core.Appointment, appt_id)
            if appt is None or appt.status != 'CONFIRMED':
                return False, 'นัดนี้เลื่อนไม่ได้แล้ว'
            d = get_detail(db, appt_id)
            if d.flow_status:
                return False, 'ผู้ป่วยเช็กอินแล้ว เลื่อนนัดไม่ได้'
            if by_patient:
                hours = (appt.starts_at - core.utc_now()).total_seconds() / 3600
                if hours < RESCHEDULE_MIN_HOURS:
                    return False, f'เลื่อนนัดได้ก่อนเวลานัดอย่างน้อย {RESCHEDULE_MIN_HOURS} ชั่วโมง'
                if (d.reschedule_count or 0) >= MAX_RESCHEDULE:
                    return False, f'เลื่อนนัดครบ {MAX_RESCHEDULE} ครั้งแล้ว กรุณาติดต่อคลินิก'
            slots = availability(db, core, appt.provider_id, appt.tenant_id, new_day, new_day).get(new_day, [])
            if not any(s['time'] == new_time and s['state'] == 'FREE' for s in slots):
                return False, 'ช่วงเวลานี้ไม่ว่างแล้ว'
            old = appt.starts_at
            appt.starts_at = core.th_to_utc(new_day, new_time)
            d.reschedule_count = (d.reschedule_count or 0) + 1
            d.patient_confirmed = False
            add_history(db, appt_id, 'RESCHEDULE', core.fmt_dt(old), core.fmt_dt(appt.starts_at), ctx['user_id'])
            core.audit(db, ctx['user_id'], appt.tenant_id, 'APPT_RESCHEDULE', 'appointment', appt_id,
                       core.fmt_dt(old) + ' → ' + core.fmt_dt(appt.starts_at))
            db.flush()
    except IntegrityError:
        return False, 'ช่วงเวลานี้เพิ่งถูกจองไปเมื่อสักครู่ กรุณาเลือกเวลาใหม่'
    return True, f'เลื่อนนัดเป็น {th_date(new_day)} เวลา {new_time} น. แล้ว'


def act_note(core, ctx, appt_id: str, note: str) -> tuple[bool, str]:
    with core.db_session() as db:
        appt = db.get(core.Appointment, appt_id)
        if appt is None:
            return False, 'ไม่พบนัด'
        d = get_detail(db, appt_id)
        d.note = (note or '').strip()
        add_history(db, appt_id, 'NOTE', '', d.note[:60], ctx['user_id'])
    return True, 'บันทึกหมายเหตุแล้ว'


def save_schedule(core, ctx, pid: str, tid: str, step: int, values: list) -> tuple[bool, str]:
    for w, on, s, e in values:
        if on and s >= e:
            return False, f'วัน{WEEKDAYS_TH[w]}: เวลาเริ่มต้องก่อนเวลาสิ้นสุด'
    with core.db_session() as db:
        for row in db.execute(select(DoctorSchedule).where(DoctorSchedule.provider_id == pid,
                                                           DoctorSchedule.tenant_id == tid)).scalars().all():
            db.delete(row)
        db.flush()
        for w, on, s, e in values:
            db.add(DoctorSchedule(provider_id=pid, tenant_id=tid, weekday=w, start_time=s.strftime('%H:%M'),
                                  end_time=e.strftime('%H:%M'), slot_minutes=step, is_active=on))
        core.audit(db, ctx['user_id'], tid, 'UPDATE_DOCTOR_SCHEDULE', 'provider', pid)
    return True, 'บันทึกเวลาทำงานแล้ว (นัดที่จองไว้เดิมยังคงอยู่)'


def add_blocks(core, ctx, pid: str, tid: str, d1: date, d2: date, all_day: bool, s: time, e: time,
               reason: str, workdays_only: bool) -> tuple[bool, str]:
    if d2 < d1:
        return False, 'วันที่สิ้นสุดต้องไม่ก่อนวันที่เริ่ม'
    if (d2 - d1).days > 62:
        return False, 'ปิดเวลาได้ครั้งละไม่เกิน 62 วัน'
    if not all_day and s >= e:
        return False, 'เวลาเริ่มต้องก่อนเวลาสิ้นสุด'
    reason = (reason or '')[:255]
    count, overlaps = 0, 0
    with core.db_session() as db:
        sched = get_schedule(db, pid, tid)
        day = d1
        while day <= d2:
            if not (workdays_only and day.weekday() not in sched):
                if all_day:
                    bs = core.th_to_utc(day, '00:00')
                    be = bs + timedelta(days=1)
                else:
                    bs = core.th_to_utc(day, s.strftime('%H:%M'))
                    be = core.th_to_utc(day, e.strftime('%H:%M'))
                db.add(DoctorBlock(provider_id=pid, tenant_id=tid, starts_at=bs, ends_at=be, reason=reason,
                                   created_by=ctx['user_id']))
                count += 1
                overlaps += db.execute(select(func.count()).select_from(core.Appointment).where(
                    core.Appointment.provider_id == pid, core.Appointment.status == 'CONFIRMED',
                    core.Appointment.starts_at >= bs, core.Appointment.starts_at < be)).scalar_one()
            day += timedelta(days=1)
        if count:
            core.audit(db, ctx['user_id'], tid, 'ADD_DOCTOR_BLOCK', 'provider', pid, f'{count} วัน · {reason}')
    if not count:
        return False, 'ไม่มีวันทำงานในช่วงที่เลือก'
    msg = f'ปิดเวลาแล้ว {count} วัน'
    if overlaps:
        msg += f' · มีนัดเดิมทับ {overlaps} รายการ กรุณาเลื่อนนัดที่แท็บตารางรายวัน'
    return True, msg


def _delete_block(core, ctx, block_id: str) -> None:
    with core.db_session() as db:
        b = db.get(DoctorBlock, block_id)
        if b is not None:
            core.audit(db, ctx['user_id'], b.tenant_id, 'DELETE_DOCTOR_BLOCK', 'doctor_block', block_id)
            db.delete(b)
    st.session_state['_flash'] = (True, 'ลบการปิดเวลาแล้ว')


# =============================================================================
# 7. ส่วนแสดงผล: จองนัด (ปฏิทิน)
# =============================================================================
def _staff_patients(core, scope) -> list:
    # PDPA: เจ้าหน้าที่เห็นเฉพาะผู้ป่วยที่เคยนัดกับเทนแนนต์ของตัวเอง
    with core.db_session() as db:
        return db.execute(
            select(core.Patient.id, core.Patient.user_id, core.User.full_name, core.User.email)
            .join(core.User, core.User.id == core.Patient.user_id)
            .join(core.Appointment, core.Appointment.patient_id == core.Patient.id)
            .where(core.Appointment.tenant_id == scope['tenant_id'])
            .distinct().order_by(core.User.full_name)).all()


def render_booking(core, ctx, scope, key: str) -> None:
    ss = st.session_state
    staff = scope['kind'] != 'PATIENT'
    today = core.today_th()
    pt_model = core.ProviderTenant
    with core.db_session() as db:
        q = (select(pt_model.id, pt_model.price, pt_model.provider_id, pt_model.tenant_id,
                    core.Tenant.name.label('tenant_name'), core.User.full_name, core.Provider.specialty,
                    core.Provider.license_verified, core.Provider.license_no)
             .join(core.Tenant, core.Tenant.id == pt_model.tenant_id)
             .join(core.Provider, core.Provider.id == pt_model.provider_id)
             .join(core.User, core.User.id == core.Provider.user_id)
             .where(core.Tenant.status == 'ACTIVE', pt_model.status == 'ACTIVE'))
        if staff:
            q = q.where(pt_model.tenant_id == scope['tenant_id'], pt_model.provider_id.in_(scope['provider_ids']))
        offers = db.execute(q).all()
    if not offers:
        st.info('ยังไม่มีแพทย์เปิดรับนัด (ผู้ให้บริการต้องผ่านการอนุมัติ KYC ก่อน)')
        return

    if staff:
        patients = list(_staff_patients(core, scope))
        search = st.text_input('ผู้ป่วยใหม่: ค้นหาด้วยอีเมล (พิมพ์ให้ครบทั้งอีเมล)',
                               key=key + '_find').strip().lower()
        if search:
            with core.db_session() as db:
                found = db.execute(
                    select(core.Patient.id, core.Patient.user_id, core.User.full_name, core.User.email)
                    .join(core.User, core.User.id == core.Patient.user_id)
                    .where(core.User.email == search)).all()
            if found:
                patients = list(found) + [p for p in patients if p.user_id != found[0].user_id]
            else:
                st.warning('ไม่พบผู้ป่วยที่ใช้อีเมลนี้')
        if not patients:
            st.info('ยังไม่มีผู้ป่วยที่เคยนัดกับที่นี่ ค้นหาผู้ป่วยด้วยอีเมลด้านบน')
            return
        pmap = {p.user_id: p for p in patients}
        patient_user_id = st.selectbox('ผู้ป่วย', list(pmap), key=key + '_patient',
                                       format_func=lambda u: f'{pmap[u].full_name} · T7-{str(pmap[u].id)[:6].upper()}')
        patient_id = pmap[patient_user_id].id
        st.caption('การเข้าถึงข้อมูลผู้ป่วยถูกบันทึกใน Audit log (PDPA)')
    else:
        patient_user_id, patient_id = ctx['user_id'], scope['patient_id']

    if getattr(core, 'REQUIRE_EMR', False):
        name = pmap[patient_user_id].full_name if staff else ctx['full_name']
        if staff:
            st.caption('ผู้ป่วยรายนี้ต้องมีเวชระเบียน OpenMRS ก่อนจองนัด เจ้าหน้าที่ลงทะเบียนให้ได้เมื่อผู้ป่วยให้ความยินยอมแล้ว')
        if not core.emr_gate(ctx, patient_id, key + '_gate', name):
            st.info('ขั้นตอนที่ 2 · เลือกแพทย์ วัน และเวลา จะเปิดให้ใช้งานหลังลงทะเบียนเวชระเบียนสำเร็จ')
            return
    omap = {o.id: o for o in offers}
    left, right = st.columns([1, 1.6], gap='large')
    with left:
        st.markdown('#### 1 · เลือกแพทย์')
        pt_id = st.selectbox('แพทย์ / ผู้ให้บริการ', list(omap), key=key + '_pt', on_change=_reset_pick, args=(key,),
                             format_func=lambda i: f'{omap[i].full_name} · {omap[i].tenant_name}')
        o = omap[pt_id]
        with core.db_session() as db:
            sched = get_schedule(db, o.provider_id, o.tenant_id)
            had_visit = db.execute(select(core.Appointment.id).where(
                core.Appointment.patient_id == patient_id, core.Appointment.provider_id == o.provider_id,
                core.Appointment.status == 'COMPLETED').limit(1)).first() is not None
            emr = db.execute(select(core.EmrPatientLink).where(
                core.EmrPatientLink.patient_id == patient_id)).scalar_one_or_none()
            prev_phone = db.execute(select(ApptDetail.contact_phone)
                                    .join(core.Appointment, core.Appointment.id == ApptDetail.appointment_id)
                                    .where(core.Appointment.patient_id == patient_id,
                                           ApptDetail.contact_phone.isnot(None))
                                    .order_by(ApptDetail.created_at.desc()).limit(1)).scalars().first()
        step = next(iter(sched.values()))[2] if sched else DEFAULT_STEP
        workdays = ', '.join(WEEKDAYS_SHORT[w] for w in sorted(sched)) or 'ยังไม่เปิดตาราง'
        verified = ('<span class="da-pill" style="background:#DCFCE7;color:#166534">✓ ตรวจสอบใบอนุญาตแล้ว</span>'
                    if o.license_verified else '')
        st.markdown(
            f'<div class="da-card"><div style="font-size:1.1rem;font-weight:700">{esc(o.full_name)}</div>'
            f'<div class="da-muted">{esc(o.specialty)} · {esc(o.license_no)}</div><div>{verified}</div>'
            f'<div>🏥 {esc(o.tenant_name)}</div><div>⏱ ครั้งละ {step} นาที</div><div>📅 วันทำงาน: {workdays}</div>'
            f'<div style="margin-top:6px;font-size:1.3rem;font-weight:800">{core.baht(o.price)}</div></div>',
            unsafe_allow_html=True)
        vt_keys = list(VISIT_TYPES)
        default_vt = 'FOLLOW_UP' if had_visit else 'NEW'
        visit_type = st.selectbox('ประเภทการนัด', vt_keys, index=vt_keys.index(default_vt),
                                  format_func=VISIT_TYPES.get, key=key + '_vt')
        mode = st.radio('ช่องทาง', list(core.MODE_LABEL), format_func=core.MODE_LABEL.get, horizontal=True,
                        key=key + '_mode')
        if visit_type == 'URGENT':
            st.warning('หากมีอาการฉุกเฉิน เช่น เจ็บหน้าอก หายใจลำบาก หมดสติ ให้โทร 1669 ทันที')

    with right:
        st.markdown('#### 2 · เลือกวัน')
        mkey = key + '_month'
        first_month = today.replace(day=1)
        last_day = today + timedelta(days=BOOK_AHEAD_DAYS)
        last_month = last_day.replace(day=1)
        if mkey not in ss or not first_month <= ss[mkey] <= last_month:
            ss[mkey] = first_month
        month = ss[mkey]
        n1, n2, n3 = st.columns([1, 3, 1])
        _btn(n1, '‹', key=key + '_mprev', on_click=_shift_month, args=(mkey, -1), disabled=month <= first_month)
        n2.markdown(f"<div style='text-align:center;font-weight:700;font-size:1.05rem;padding-top:6px'>"
                    f"{MONTHS_TH[month.month - 1]} {month.year + 543}</div>", unsafe_allow_html=True)
        _btn(n3, '›', key=key + '_mnext', on_click=_shift_month, args=(mkey, 1), disabled=month >= last_month)
        weeks = calendar.Calendar(firstweekday=6).monthdatescalendar(month.year, month.month)
        with core.db_session() as db:
            avail = availability(db, core, o.provider_id, o.tenant_id, max(weeks[0][0], today),
                                 min(weeks[-1][-1], last_day))
        head = st.columns(7)
        for i, name in enumerate(CAL_HEAD):
            head[i].markdown(f"<div style='text-align:center' class='da-muted'>{name}</div>", unsafe_allow_html=True)
        sel_day = ss.get(key + '_day')
        for week in weeks:
            cols = st.columns(7)
            for i, d in enumerate(week):
                if d.month != month.month:
                    cols[i].write('')
                    continue
                free = sum(1 for s in avail.get(d, []) if s['state'] == 'FREE')
                _btn(cols[i], str(d.day), key=f'{key}_d_{d.isoformat()}', disabled=free == 0,
                     type='primary' if d == sel_day else 'secondary',
                     on_click=_pick_day, args=(key, d), help=f'ว่าง {free} ช่วงเวลา' if free else None)
        st.caption('กดได้เฉพาะวันที่มีเวลาว่าง · วันที่แพทย์ไม่ออกตรวจหรือปิดเวลาไว้จะกดไม่ได้')

    sel_day = ss.get(key + '_day')
    st.markdown('#### 3 · เลือกเวลา')
    if not sel_day:
        st.info('เลือกวันจากปฏิทินด้านบน')
        return
    with core.db_session() as db:
        day_av = availability(db, core, o.provider_id, o.tenant_id, sel_day, sel_day).get(sel_day, [])
    free = [s['time'] for s in day_av if s['state'] == 'FREE']
    st.caption(f'{th_date(sel_day)} · ว่าง {len(free)} ช่วงเวลา')
    if not free:
        st.warning('วันนี้ไม่มีเวลาว่างแล้ว กรุณาเลือกวันอื่น')
        return
    sel_time = ss.get(key + '_time')
    groups = [('ช่วงเช้า', [t for t in free if t < '12:00']),
              ('ช่วงบ่าย', [t for t in free if '12:00' <= t < '17:00']),
              ('ช่วงเย็น', [t for t in free if t >= '17:00'])]
    for label, items in groups:
        if not items:
            continue
        st.markdown(f'**{label}**')
        for i in range(0, len(items), 8):
            cols = st.columns(8)
            for j, t in enumerate(items[i:i + 8]):
                _btn(cols[j], t, key=f'{key}_t_{t}', type='primary' if t == sel_time else 'secondary',
                     on_click=_pick_time, args=(key, t))
    if not sel_time or sel_time not in free:
        return

    st.markdown('#### 4 · ยืนยันและชำระเงิน')
    hn = emr.openmrs_identifier if emr is not None and emr.openmrs_identifier else 'ยังไม่มี'
    st.markdown(
        f'<div class="da-card"><b>{th_date(sel_day)} · {sel_time} น.</b> ({step} นาที)<br>'
        f'แพทย์: {esc(o.full_name)} · {esc(o.tenant_name)}<br>'
        f'ช่องทาง: {esc(core.MODE_LABEL.get(mode))} · ประเภท: {esc(VISIT_TYPES[visit_type])} · HN: {esc(hn)}<br>'
        f'<span style="font-size:1.2rem;font-weight:800">ยอดชำระ {core.baht(o.price)}</span></div>',
        unsafe_allow_html=True)
    if emr is None or not emr.openmrs_identifier:
        st.info('ผู้ป่วยยังไม่มีเวชระเบียน OpenMRS — ลงทะเบียนได้ที่ "พื้นที่ทำงานของฉัน" → เวชระเบียน (แนะนำทำก่อนวันนัด)')
    use_stripe = is_stripe_enabled()
    btn_label = (
        f'ไปหน้าชำระเงิน {core.baht(o.price)} (PromptPay / บัตรเครดิต)'
        if use_stripe
        else f'ชำระ {core.baht(o.price)} (จำลอง PromptPay) และยืนยันนัด'
    )

    with st.form(key + '_form'):
        phone = st.text_input('เบอร์โทรติดต่อ', value=prev_phone or '', max_chars=20)
        symptoms = st.text_area('อาการหรือเหตุผลที่นัด', placeholder='เช่น ไข้ ไอ เจ็บคอ มา 2 วัน', max_chars=480)
        agree = st.checkbox(f'รับทราบนโยบาย: ยกเลิกล่วงหน้าอย่างน้อย {REFUND_HOURS} ชั่วโมงคืนเงินเต็มจำนวน · '
                            f'เลื่อนนัดได้ {MAX_RESCHEDULE} ครั้ง (ก่อนนัดอย่างน้อย {RESCHEDULE_MIN_HOURS} ชั่วโมง) · '
                            'ไม่มาตามนัดไม่คืนเงิน')
        submitted = st.form_submit_button(btn_label, type='primary')

    pay_url_key = key + '_stripe_url'

    if submitted:
        digits = ''.join(ch for ch in phone if ch.isdigit())
        if not agree:
            st.error('กรุณายอมรับนโยบายการนัดหมาย')
        elif len(digits) not in (9, 10):
            st.error('กรุณากรอกเบอร์โทร 9–10 หลัก')
        elif not use_stripe:
            ok, msg = book(core, ctx, patient_user_id, pt_id, sel_day, sel_time, mode, visit_type,
                           symptoms, phone.strip())
            if ok:
                _reset_pick(key)
            core.flash(ok, msg)
        else:
            # ดึงอีเมลผู้ป่วยเพื่อให้ Stripe ส่งใบเสร็จอัตโนมัติ
            with core.db_session() as db:
                u = db.get(core.User, patient_user_id)
                patient_email = u.email if u else None
            try:
                checkout_url = create_booking_checkout(
                    service_name=f'ค่าปรึกษาแพทย์: {o.full_name} ({th_date(sel_day)} {sel_time} น.)',
                    amount_thb=o.price,
                    patient_email=patient_email,
                    metadata={
                        'patient_user_id': patient_user_id,
                        'booked_by': ctx['user_id'],
                        'pt_id': pt_id,
                        'day': sel_day.isoformat(),
                        'hhmm': sel_time,
                        'mode': mode,
                        'visit_type': visit_type,
                        'symptoms': symptoms.strip(),
                        'phone': phone.strip(),
                    },
                )
                ss[pay_url_key] = checkout_url
            except Exception as exc:
                st.error(f'ไม่สามารถสร้างหน้าชำระเงิน Stripe ได้: {exc}')

    
    if ss.get(pay_url_key):
        st.success('สร้างรายการชำระเงินแล้ว กดปุ่มด้านล่างเพื่อสแกน PromptPay หรือชำระด้วยบัตร')
        st.link_button(f'💳 ชำระเงิน {core.baht(o.price)} ผ่าน Stripe', ss[pay_url_key], type='primary')
        st.caption('ชำระเสร็จแล้ว ระบบจะพากลับมาที่ตารางนัดหมายและยืนยันนัดให้อัตโนมัติ (ไม่ต้องเข้าสู่ระบบใหม่)')

def reschedule_widget(core, ctx, r: dict, by_patient: bool, key: str) -> None:
    today = core.today_th()
    max_day = today + timedelta(days=BOOK_AHEAD_DAYS)
    value = min(max(r['date'], today), max_day)
    new_day = st.date_input('วันใหม่', value=value, min_value=today, max_value=max_day, key=key + '_d')
    with core.db_session() as db:
        slots = availability(db, core, r['provider_id'], r['tenant_id'], new_day, new_day).get(new_day, [])
    free = [s['time'] for s in slots if s['state'] == 'FREE']
    if not free:
        st.warning('วันนี้ไม่มีเวลาว่าง กรุณาเลือกวันอื่น')
        return
    new_time = st.selectbox('เวลาใหม่', free, key=key + '_t')
    if st.button('ยืนยันเลื่อนนัด', key=key + '_go', type='primary'):
        ok, msg = act_reschedule(core, ctx, r['id'], new_day, new_time, by_patient)
        core.flash(ok, msg)


def render_my_appointments(core, ctx, scope, key: str) -> None:
    with core.db_session() as db:
        rows = load_rows(db, core, datetime(2000, 1, 1), datetime(2100, 1, 1), patient_id=scope['patient_id'])
    upcoming = [r for r in rows if r['code'] in ACTIVE]
    past = [r for r in reversed(rows) if r['code'] not in ACTIVE]
    st.subheader(f'นัดที่กำลังจะถึง ({len(upcoming)})')
    if not upcoming:
        st.info('ยังไม่มีนัดที่กำลังจะถึง จองนัดได้ที่แท็บ "จองนัดแพทย์"')
    now = core.utc_now()
    for r in upcoming:
        with st.container(border=True):
            st.markdown(f'**{th_date(r["date"])} · {r["time"]} น.** &nbsp; {pill(r["code"])}', unsafe_allow_html=True)
            st.caption(f'{r["doctor_name"]} · {r["tenant_name"]} · {r["mode_label"]} · {r["visit_label"]} · '
                       f'HN {r["hn"]} · ค่าปรึกษา {core.baht(r["price"])}'
                       + (f' · เลื่อนนัดแล้ว {r["reschedule_count"]} ครั้ง' if r['reschedule_count'] else ''))
            if r.get('receipt_url'):
                st.link_button('📄 พิมพ์หลักฐานการชำระเงิน (e-Slip)', r['receipt_url'])
                core.vc.entry_button(core, r['id'], r['starts_at'], r['mode'], f'{key}_vc_{r["id"]}')
            if r['code'] != 'CONFIRMED':
                st.info('คลินิกเช็กอินแล้ว กรุณารอแพทย์เรียกเข้าห้องตรวจ')
                continue
            hours = (r['starts_at'] - now).total_seconds() / 3600
            c1, c2 = st.columns(2)
            with c1.expander('เลื่อนนัด'):
                if hours < RESCHEDULE_MIN_HOURS:
                    st.info(f'เหลือเวลาน้อยกว่า {RESCHEDULE_MIN_HOURS} ชั่วโมง กรุณาติดต่อคลินิก')
                elif r['reschedule_count'] >= MAX_RESCHEDULE:
                    st.info(f'เลื่อนนัดครบ {MAX_RESCHEDULE} ครั้งแล้ว กรุณาติดต่อคลินิก')
                else:
                    reschedule_widget(core, ctx, r, True, f'{key}_rs_{r["id"]}')
            with c2.expander('ยกเลิกนัด'):
                if hours >= REFUND_HOURS:
                    st.success(f'ยกเลิกตอนนี้ได้รับเงินคืนเต็มจำนวน {core.baht(r["price"])}')
                else:
                    st.warning(f'เหลือเวลาน้อยกว่า {REFUND_HOURS} ชั่วโมง ยกเลิกตอนนี้จะไม่ได้รับเงินคืน')
                reason = st.text_input('เหตุผล', key=f'{key}_cr_{r["id"]}')
                if st.button('ยืนยันยกเลิกนัด', key=f'{key}_cx_{r["id"]}'):
                    ok, msg = act_cancel(core, ctx, r['id'], reason, True)
                    core.flash(ok, msg)
    st.subheader('ประวัติการนัด')
    if past:
        st.dataframe([{'วันที่': th_date(r['date']), 'เวลา': r['time'], 'แพทย์': r['doctor_name'],
                       'ผู้ให้บริการ': r['tenant_name'], 'ประเภท': r['visit_label'],
                       'สถานะ': STATUS[r['code']][3] + ' ' + STATUS[r['code']][0],
                       'ผลวินิจฉัย': r['diagnosis'] or '-'} for r in past], hide_index=True)
        completed_docs = [r for r in past if r['code'] == 'COMPLETED' and (r.get('receipt_no') or r.get('receipt_url'))]
        if completed_docs:
            try:
                from receipt_pdf import generate_medical_receipt_pdf
            except ImportError:
                generate_medical_receipt_pdf = None
            st.markdown('#### เอกสารการเงิน / ใบเสร็จรับเงิน (สำหรับเบิกประกันหรือประกันสังคม)')
            for r in completed_docs:
                with st.container(border=True):
                    c_info, c_btn1, c_btn2 = st.columns([3, 1.5, 1.8])
                    c_info.markdown(
                        f"**{th_date(r['date'])} · {r['time']} น.** — {r['doctor_name']}<br>"
                        f"ยอดชำระ {core.baht(r['price'])} · เลขที่ใบเสร็จ: `{r['receipt_no'] or 'รอออกเอกสาร'}`",
                        unsafe_allow_html=True,
                    )
                    if r.get('receipt_url'):
                        c_btn1.link_button('📄 e-Slip (Stripe)', r['receipt_url'])
                    if r.get('receipt_no') and generate_medical_receipt_pdf is not None:
                        pdf_bytes = generate_medical_receipt_pdf(r)
                        c_btn2.download_button(
                            '📥 ใบเสร็จ PDF',
                            data=pdf_bytes,
                            file_name=f"Receipt_{r['receipt_no']}.pdf",
                            mime='application/pdf',
                            key=f"{key}_pdf_{r['id']}",
                        )
    else:
        st.caption('ยังไม่มีประวัติ')


# =============================================================================
# 8. ส่วนแสดงผล: ตารางรายวัน
# =============================================================================
DAILY_HEAD = ['เวลา', 'ชื่อผู้ป่วย', 'HN', 'เบอร์โทร', 'บริการ', 'ช่องทาง', 'แพทย์', 'สถานะ', 'หมายเหตุ']


def _daily_tr(r: dict) -> str:
    notes = []
    if r['note']:
        notes.append(esc(r['note']))
    if r['symptoms']:
        notes.append('อาการ: ' + esc(r['symptoms'][:60]))
    if r['reschedule_count']:
        notes.append(f'เลื่อนนัด ×{r["reschedule_count"]}')
    if r['confirmed'] and r['code'] == 'CONFIRMED':
        notes.append('☎ ยืนยันแล้ว')
    strike = ' style="color:#9CA3AF;text-decoration:line-through"' if r['code'] == 'CANCELLED' else ''
    return (f'<tr><td class="da-time">{r["time"]}</td><td{strike}>{esc(r["patient_name"])}</td>'
            f'<td style="text-align:center">{esc(r["hn"])}</td><td style="text-align:center">{esc(r["phone"])}</td>'
            f'<td>{esc(r["visit_label"])}</td><td>{esc(r["mode_label"])}</td><td>{esc(r["doctor_name"])}</td>'
            f'<td style="text-align:center">{pill(r["code"])}</td><td>{" · ".join(notes)}</td></tr>')


def _empty_tr(t: str, slot: dict) -> str:
    span = len(DAILY_HEAD) - 1
    if slot['state'] == 'BLOCKED':
        cell = f'<td colspan="{span}" style="background:#E5E7EB;color:#374151">○ ปิดเวลา · {esc(slot["reason"])}</td>'
    elif slot['state'] == 'BOOKED':
        cell = f'<td colspan="{span}" style="background:#F3F4F6;color:#6B7280">ไม่ว่าง (มีนัดในเทนแนนต์อื่น)</td>'
    elif slot['state'] == 'PAST':
        cell = f'<td colspan="{span}" class="da-muted" style="background:#FAFAFA">—</td>'
    else:
        cell = f'<td colspan="{span}" class="da-muted">ว่าง</td>'
    return f'<tr><td class="da-time">{t}</td>{cell}</tr>'


def render_daily(core, ctx, scope, key: str) -> None:
    pids = scope['provider_ids']
    c1, c2 = st.columns([1, 2])
    day = c1.date_input('วันที่', value=core.today_th(), key=key + '_date')
    options = (['ALL'] + pids) if len(pids) > 1 else list(pids)
    pid = c2.selectbox('แพทย์', options, key=key + '_pid',
                       format_func=lambda p: 'แพทย์ทุกคน' if p == 'ALL' else scope['labels'][p])
    start, end = day_range_utc(core, day, day)
    with core.db_session() as db:
        rows = load_rows(db, core, start, end, tenant_id=scope['tenant_id'],
                         provider_ids=pids if pid == 'ALL' else [pid])
        slots = [] if pid == 'ALL' else availability(db, core, pid, scope['tenant_id'], day, day).get(day, [])

    summary = {c: sum(1 for r in rows if r['code'] == c) for c in STATUS_ORDER}
    st.markdown(f'<div class="da-head"><span class="da-title">ตารางนัดผู้ป่วยรายวัน</span>'
                f'<span>วันที่ <b>{th_date(day)}</b></span><span>คลินิก <b>{esc(scope["tenant_name"])}</b></span></div>',
                unsafe_allow_html=True)
    chips = ' '.join(pill(c) + f' {summary[c]}' for c in STATUS_ORDER if summary[c])
    st.markdown(chips or '<span class="da-muted">ยังไม่มีนัดในวันนี้</span>', unsafe_allow_html=True)

    body = []
    if pid == 'ALL':
        body = [_daily_tr(r) for r in rows]
    else:
        by_time: dict[str, list[dict]] = {}
        for r in rows:
            by_time.setdefault(r['time'], []).append(r)
        slot_map = {s['time']: s for s in slots}
        for t in sorted(set(slot_map) | set(by_time)):
            items = by_time.get(t, [])
            body.extend(_daily_tr(r) for r in items)
            if not any(r['code'] != 'CANCELLED' for r in items) and t in slot_map:
                body.append(_empty_tr(t, slot_map[t]))
    if not body:
        body = [f'<tr><td colspan="{len(DAILY_HEAD)}" class="da-muted" style="text-align:center">'
                'แพทย์ไม่ออกตรวจในวันนี้</td></tr>']
    head = ''.join(f'<th>{h}</th>' for h in DAILY_HEAD)
    st.markdown(f'<div class="da-wrap"><table class="da-table"><tr>{head}</tr>{"".join(body)}</table></div>',
                unsafe_allow_html=True)

    if rows:
        export = [{'วันที่': th_date(r['date']), 'เวลา': r['time'], 'ชื่อผู้ป่วย': r['patient_name'], 'HN': r['hn'],
                   'เบอร์โทร': r['phone'], 'บริการ': r['visit_label'], 'ช่องทาง': r['mode_label'],
                   'แพทย์': r['doctor_name'], 'สถานะ': STATUS[r['code']][0], 'หมายเหตุ': r['note']} for r in rows]
        st.download_button('ดาวน์โหลดตารางวันนี้ (CSV เปิดด้วย Excel ได้)', to_csv(export),
                           file_name=f'appointments_{day.isoformat()}.csv', mime='text/csv', key=key + '_csv')
    _action_panel(core, ctx, scope, rows, key)


def _action_panel(core, ctx, scope, rows: list[dict], key: str) -> None:
    if not scope['can_manage']:
        return
    st.subheader('จัดการนัด')
    items = [r for r in rows if r['code'] in ACTIVE]
    if not items:
        st.success('ไม่มีนัดที่ต้องดำเนินการในวันนี้')
        return
    labels = {r['id']: f'{r["time"]} · {r["patient_name"]} · HN {r["hn"]} · {STATUS[r["code"]][0]}' for r in items}
    sel = st.selectbox('เลือกนัด', list(labels), format_func=labels.get, key=key + '_sel')
    r = next(x for x in items if x['id'] == sel)
    st.markdown(f'<div class="da-card">{pill(r["code"])} &nbsp; <b>{esc(r["patient_name"])}</b> · HN {esc(r["hn"])} · '        
                f'☎ {esc(r["phone"]) or "-"}<br>{esc(r["visit_label"])} · {esc(r["mode_label"])} · '
                f'{esc(r["doctor_name"])}<br>อาการ: {esc(r["symptoms"]) or "-"}</div>', unsafe_allow_html=True)
    core.vc.entry_button(core, r['id'], r['starts_at'], r['mode'], f'{key}_vc_{r["id"]}', '🎥 เปิดห้องตรวจออนไลน์')
    if scope['kind'] == 'DOCTOR' and r['provider_id'] in scope['provider_ids']:
        with core.db_session() as db:
            pay = db.execute(select(core.Payment).where(
                core.Payment.appointment_id == r['id'],
                core.Payment.kind == 'CONSULT',
            )).scalar_one_or_none()
        if pay:
            pending_amt = (pay.doctor_amount or 0.0) - (pay.tax_withheld or 0.0)
            st.info(
                f"💰 รายได้แพทย์สำหรับนัดนี้: {core.baht(pay.doctor_amount or 0.0)} "
                f"(หัก ณ ที่จ่าย {core.baht(pay.tax_withheld or 0.0)} · เข้า Pending {core.baht(pending_amt)})"
            )

    buttons = []
    if r['code'] == 'CONFIRMED':
        if not r['confirmed']:
            buttons.append(('CONFIRM_CALL', '☎ ผู้ป่วยยืนยันจะมา'))
        buttons += [('CHECK_IN', '◆ เช็กอิน (มาแล้ว)'), ('NO_SHOW', '✕ ไม่มาตามนัด')]
    elif r['code'] == 'CHECKED_IN':
        buttons += [('START', '▶ เริ่มตรวจ'), ('UNDO_CHECK_IN', 'ยกเลิกเช็กอิน')]
    else:
        st.info('กำลังตรวจ — ปิดการปรึกษา สั่งยา และบันทึกเวชระเบียนได้ที่ "พื้นที่ทำงานของฉัน" → ห้องตรวจ')
    if buttons:
        cols = st.columns(len(buttons))
        for col, (act, label) in zip(cols, buttons):
            if _btn(col, label, key=f'{key}_{act}_{r["id"]}',
                    type='primary' if act in ('CHECK_IN', 'START') else 'secondary'):
                ok, msg = act_flow(core, ctx, r['id'], act)
                core.flash(ok, msg)
    if r['code'] == 'CONFIRMED':
        c1, c2 = st.columns(2)
        with c1.expander('เลื่อนนัด'):
            reschedule_widget(core, ctx, r, False, f'{key}_rs_{r["id"]}')
        with c2.expander('ยกเลิกนัด (คืนค่าปรึกษาเต็มจำนวน)'):
            reason = st.text_input('เหตุผล', key=f'{key}_cr_{r["id"]}')
            if st.button('ยืนยันยกเลิกนัด', key=f'{key}_cx_{r["id"]}'):
                ok, msg = act_cancel(core, ctx, r['id'], reason, False)
                core.flash(ok, msg)
    with st.expander('บันทึกหมายเหตุ'):
        note = st.text_input('หมายเหตุ', value=r['note'], key=f'{key}_note_{r["id"]}')
        if st.button('บันทึกหมายเหตุ', key=f'{key}_ns_{r["id"]}'):
            ok, msg = act_note(core, ctx, r['id'], note)
            core.flash(ok, msg)


# =============================================================================
# 9. ส่วนแสดงผล: ตารางรายสัปดาห์
# =============================================================================
def render_weekly(core, ctx, scope, key: str) -> None:
    pids = scope['provider_ids']
    pid = st.selectbox('แพทย์', pids, format_func=scope['labels'].get, key=key + '_pid')
    today = core.today_th()
    this_week = today - timedelta(days=today.weekday())
    wkey = key + '_week'
    if wkey not in st.session_state:
        st.session_state[wkey] = this_week
    c1, c2, c3, c4 = st.columns([1, 1, 1, 3])
    _btn(c1, '‹ สัปดาห์ก่อน', key=key + '_prev', on_click=_shift_week, args=(wkey, -7))
    _btn(c2, 'สัปดาห์นี้', key=key + '_now', on_click=_set_state, args=(wkey, this_week))
    _btn(c3, 'สัปดาห์ถัดไป ›', key=key + '_next', on_click=_shift_week, args=(wkey, 7))
    days = [st.session_state[wkey] + timedelta(days=i) for i in range(7)]
    c4.markdown(f"<div style='padding-top:6px;font-weight:700'>{th_date(days[0])} – {th_date(days[-1])}</div>",
                unsafe_allow_html=True)
    start, end = day_range_utc(core, days[0], days[-1])
    with core.db_session() as db:
        avail = availability(db, core, pid, scope['tenant_id'], days[0], days[-1])
        rows = [r for r in load_rows(db, core, start, end, provider_ids=[pid]) if r['code'] != 'CANCELLED']
    cell_map = {(r['date'], r['time']): r for r in rows}
    slot_map = {(d, s['time']): s for d in days for s in avail.get(d, [])}
    times = sorted({t for _, t in slot_map} | {t for _, t in cell_map})
    if not times:
        st.info('แพทย์ไม่มีเวลาออกตรวจในสัปดาห์นี้')
        return

    head = '<tr><th>เวลา</th>' + ''.join(
        f'<th class="{"da-today" if d == today else ""}">{WEEKDAYS_TH[d.weekday()]}<br>'
        f'{d.day} {MONTHS_SHORT[d.month - 1]}</th>' for d in days) + '</tr>'
    body = []
    for t in times:
        cells = [f'<td class="da-time">{t}</td>']
        for d in days:
            r = cell_map.get((d, t))
            s = slot_map.get((d, t))
            if r is not None and r['tenant_id'] != scope['tenant_id']:
                label_txt = f'ติดนัด · {esc(r["tenant_name"])}' if scope['kind'] == 'DOCTOR' else 'ไม่ว่าง'
                cells.append(f'<td><div class="da-cell" style="background:#F3F4F6;color:#6B7280">{label_txt}</div></td>')
            elif r is not None:
                label, bg, fg, icon, _ = STATUS[r['code']]
                cells.append(f'<td><div class="da-cell" style="background:{bg};color:{fg}">{icon} '
                             f'{esc(r["patient_name"][:18])}<br><span style="opacity:.75">{esc(r["visit_label"])}'
                             f' · {label}</span></div></td>')
            elif s is None:
                cells.append(f'<td style="background:{OFF_BG}"></td>')
            elif s['state'] == 'BLOCKED':
                cells.append(f'<td style="background:#E5E7EB;color:#374151;font-size:0.8rem">○ {esc(s["reason"])}</td>')
            elif s['state'] == 'PAST':
                cells.append('<td style="background:#FAFAFA"></td>')
            else:
                cells.append('<td></td>')
        body.append('<tr>' + ''.join(cells) + '</tr>')
    st.markdown(f'<div class="da-wrap"><table class="da-table">{head}{"".join(body)}</table></div>',
                unsafe_allow_html=True)
    legend = ' '.join(pill(c) for c in STATUS_ORDER if c != 'CANCELLED')
    legend += (' <span class="da-pill" style="background:#E5E7EB;color:#374151">○ ปิดเวลา</span>'
               f' <span class="da-pill" style="background:{OFF_BG};color:#6B7280">นอกเวลาทำงาน</span>')
    st.markdown(legend, unsafe_allow_html=True)


# =============================================================================
# 10. ส่วนแสดงผล: ภาพรวมและติดตามสถานะ
# =============================================================================
def render_overview(core, ctx, scope, key: str) -> None:
    today = core.today_th()
    c1, c2, c3 = st.columns([1, 1, 2])
    d1 = c1.date_input('ตั้งแต่', value=today - timedelta(days=7), key=key + '_d1')
    d2 = c2.date_input('ถึง', value=today + timedelta(days=30), key=key + '_d2')
    query = c3.text_input('ค้นหา ชื่อผู้ป่วย / HN / แพทย์', key=key + '_q').strip().lower()
    if d2 < d1:
        st.error('ช่วงวันที่ไม่ถูกต้อง')
        return
    start, end = day_range_utc(core, d1, d2)
    provider_ids = None if scope['kind'] == 'PLATFORM' else scope['provider_ids']
    with core.db_session() as db:
        rows = load_rows(db, core, start, end, tenant_id=scope['tenant_id'], provider_ids=provider_ids)
    if query:
        rows = [r for r in rows if query in r['patient_name'].lower() or query in r['hn'].lower()
                or query in r['doctor_name'].lower()]

    counts = {c: sum(1 for r in rows if r['code'] == c) for c in STATUS_ORDER}
    finished = counts['COMPLETED'] + counts['NO_SHOW']
    k = st.columns(5)
    k[0].metric('นัดทั้งหมด', len(rows))
    k[1].metric('กำลังดำเนินการ', sum(counts[c] for c in ACTIVE))
    k[2].metric('ตรวจเสร็จ', counts['COMPLETED'])
    k[3].metric('อัตราไม่มาตามนัด', f'{(counts["NO_SHOW"] / finished * 100) if finished else 0:.0f}%')
    k[4].metric('อัตรายกเลิก', f'{(counts["CANCELLED"] / len(rows) * 100) if rows else 0:.0f}%')

    if rows:
        g1, g2 = st.columns(2)
        data = [{'status': STATUS[c][0], 'count': n} for c, n in counts.items() if n]
        donut = alt.Chart(alt.Data(values=data)).mark_arc(innerRadius=70, outerRadius=115).encode(
            theta=alt.Theta('count:Q'),
            color=alt.Color('status:N', scale=alt.Scale(domain=[STATUS[c][0] for c in STATUS_ORDER],
                                                        range=[STATUS[c][4] for c in STATUS_ORDER]),
                            legend=alt.Legend(title=None, orient='bottom')),
            tooltip=['status:N', 'count:Q'])
        center = alt.Chart(alt.Data(values=[{'t': str(len(rows))}])).mark_text(
            fontSize=36, fontWeight='bold').encode(text='t:N')
        g1.markdown('**นัดหมายแยกตามสถานะ**')
        _chart(g1, (donut + center).properties(height=300))
        by_type: dict[str, int] = {}
        for r in rows:
            by_type[r['visit_label']] = by_type.get(r['visit_label'], 0) + 1
        bars = alt.Chart(alt.Data(values=[{'type': t, 'count': n} for t, n in by_type.items()])).mark_bar(
            color='#1B2A4A', cornerRadiusEnd=4).encode(
            x=alt.X('count:Q', title='จำนวนนัด'), y=alt.Y('type:N', title=None, sort='-x'),
            tooltip=['type:N', 'count:Q'])
        g2.markdown('**นัดหมายแยกตามประเภทบริการ**')
        _chart(g2, bars.properties(height=300))

        pay_map = {}
    if rows and scope['kind'] in ('DOCTOR', 'PLATFORM'):
        appt_ids = [r['id'] for r in rows]
        with core.db_session() as db:
            pays = db.execute(select(core.Payment).where(
                core.Payment.appointment_id.in_(appt_ids),
                core.Payment.kind == 'CONSULT',
            )).scalars().all()
            pay_map = {p.appointment_id: p for p in pays}

    def table(items: list[dict]) -> list[dict]:
        out = []
        for r in items:
            phone = mask_phone(r['phone']) if scope['kind'] == 'PLATFORM' else r['phone']
            row = {'วันที่': th_date(r['date']), 'เวลา': r['time'], 'ผู้ป่วย': r['patient_name'], 'HN': r['hn'],
                   'แพทย์': r['doctor_name'], 'ผู้ให้บริการ': r['tenant_name'], 'ประเภท': r['visit_label'],
                   'ช่องทาง': r['mode_label'], 'สถานะ': STATUS[r['code']][3] + ' ' + STATUS[r['code']][0],
                   'เบอร์โทร': phone, 'หมายเหตุ': r['note']}
            p = pay_map.get(r['id'])
            if scope['kind'] == 'DOCTOR' and r['provider_id'] in scope['provider_ids']:
                doc_amt = (p.doctor_amount or 0.0) if p else 0.0
                tax_amt = (p.tax_withheld or 0.0) if p else 0.0
                row['รายได้แพทย์'] = core.baht(doc_amt) if p else '-'
                row['เข้า Pending'] = core.baht(doc_amt - tax_amt) if p else '-'
            elif scope['kind'] == 'PLATFORM':
                gross = (p.gross_amount or 0.0) if p else 0.0
                doc_amt = (p.doctor_amount or 0.0) if p else 0.0
                tax_amt = (p.tax_withheld or 0.0) if p else 0.0
                clinic_amt = (p.clinic_amount or 0.0) if p else 0.0
                plat_amt = max(gross - doc_amt - clinic_amt, 0.0)
                row['ยอดชำระ'] = core.baht(gross) if p else '-'
                row['รายได้แพทย์'] = core.baht(doc_amt) if p else '-'
                row['หัก ณ ที่จ่าย'] = core.baht(tax_amt) if p else '-'
                row['ส่วนแบ่งคลินิก'] = core.baht(clinic_amt) if p else '-'
                row['ส่วนแบ่งแพลตฟอร์ม'] = core.baht(plat_amt) if p else '-'
            out.append(row)
        return out

    active = [r for r in rows if r['code'] in ACTIVE]
    done = [r for r in rows if r['code'] not in ACTIVE]
    t1, t2, t3 = st.tabs([f'ทั้งหมด ({len(rows)})', f'กำลังดำเนินการ ({len(active)})', f'เสร็จสิ้น ({len(done)})'])
    for tab, items in ((t1, rows), (t2, active), (t3, done)):
        with tab:
            if items:
                st.dataframe(table(items), hide_index=True)
            else:
                st.caption('ไม่มีรายการ')
    if rows:
        st.download_button('ดาวน์โหลดรายการ (CSV)', to_csv(table(rows)), file_name='appointments.csv',
                           mime='text/csv', key=key + '_csv')


# =============================================================================
# 11. ส่วนแสดงผล: เวลาทำงานและการปิดเวลา
# =============================================================================
def render_settings(core, ctx, scope, key: str) -> None:
    pids = scope['provider_ids']
    tid = scope['tenant_id']
    pid = st.selectbox('แพทย์', pids, format_func=scope['labels'].get, key=key + '_pid')
    with core.db_session() as db:
        sched = get_schedule(db, pid, tid)
        custom = db.execute(select(DoctorSchedule.id).where(DoctorSchedule.provider_id == pid,
                                                            DoctorSchedule.tenant_id == tid)).first() is not None
        blocks = db.execute(select(DoctorBlock).where(DoctorBlock.provider_id == pid,
                                                      DoctorBlock.ends_at > core.utc_now())
                            .order_by(DoctorBlock.starts_at)).scalars().all()

    st.subheader('เวลาทำงานประจำสัปดาห์')
    st.caption(f'ใช้กับการนัดที่ {scope["tenant_name"]} · '
               + ('ตั้งค่าเองแล้ว' if custom else 'ยังใช้ค่าเริ่มต้น จันทร์–เสาร์ 09:00–17:00 ครั้งละ 15 นาที'))
    steps = [10, 15, 20, 30]
    cur_step = next(iter(sched.values()))[2] if sched else DEFAULT_STEP
    with st.form(f'{key}_sched_{pid}'):
        step = st.selectbox('ระยะเวลาต่อคิว (นาที)', steps, index=steps.index(cur_step) if cur_step in steps else 1)
        h1, h2, h3 = st.columns([1.2, 1, 1])
        h1.caption('วันออกตรวจ')
        h2.caption('เวลาเริ่ม')
        h3.caption('เวลาสิ้นสุด')
        values = []
        for w in range(7):
            cfg = sched.get(w)
            c1, c2, c3 = st.columns([1.2, 1, 1])
            on = c1.checkbox(WEEKDAYS_TH[w], value=cfg is not None, key=f'{key}_on_{pid}_{w}')
            s = c2.time_input('เริ่ม', value=parse_hhmm(cfg[0] if cfg else DEFAULT_START), step=900,
                              key=f'{key}_s_{pid}_{w}', label_visibility='collapsed')
            e = c3.time_input('สิ้นสุด', value=parse_hhmm(cfg[1] if cfg else DEFAULT_END), step=900,
                              key=f'{key}_e_{pid}_{w}', label_visibility='collapsed')
            values.append((w, on, s, e))
        saved = st.form_submit_button('บันทึกเวลาทำงาน', type='primary')
    if saved:
        ok, msg = save_schedule(core, ctx, pid, tid, step, values)
        core.flash(ok, msg)

    st.subheader('ปิดเวลา · พักกลางวัน · ลา · ไม่อยู่')
    today = core.today_th()
    with st.form(f'{key}_block_{pid}'):
        c1, c2 = st.columns(2)
        d1 = c1.date_input('ตั้งแต่วันที่', value=today, min_value=today)
        d2 = c2.date_input('ถึงวันที่', value=today, min_value=today)
        all_day = st.checkbox('ปิดทั้งวัน')
        c3, c4 = st.columns(2)
        s = c3.time_input('เวลาเริ่ม', value=time(12, 0), step=900)
        e = c4.time_input('เวลาสิ้นสุด', value=time(13, 0), step=900)
        c5, c6 = st.columns(2)
        reason = c5.selectbox('เหตุผล', BLOCK_REASONS)
        detail = c6.text_input('รายละเอียดเพิ่มเติม', max_chars=200)
        workdays_only = st.checkbox('เฉพาะวันที่ออกตรวจตามตาราง', value=True)
        add = st.form_submit_button('ปิดเวลา', type='primary')
    if add:
        text = reason + (' · ' + detail.strip() if detail.strip() else '')
        ok, msg = add_blocks(core, ctx, pid, tid, d1, d2, all_day, s, e, text, workdays_only)
        core.flash(ok, msg)

    if blocks:
        st.caption('รายการปิดเวลาที่ยังไม่สิ้นสุด')
        for b in blocks:
            start_local = core.to_th(b.starts_at)
            full_day = (b.ends_at - b.starts_at) >= timedelta(hours=24)
            period = 'ทั้งวัน' if full_day else (start_local.strftime('%H:%M') + '–'
                                                 + core.to_th(b.ends_at).strftime('%H:%M'))
            c1, c2 = st.columns([5, 1])
            c1.write(f'{th_date(start_local.date())} · {period} · {b.reason}')
            c2.button('ลบ', key=f'{key}_del_{b.id}', on_click=_delete_block, args=(core, ctx, b.id))
    else:
        st.caption('ยังไม่มีการปิดเวลา')


# =============================================================================
# 12. Entry point (เรียกจาก app.py)
# =============================================================================
def render_today_kpis(core, scope) -> None:
    today = core.today_th()
    start, end = day_range_utc(core, today, today)
    provider_ids = None if scope['kind'] == 'PLATFORM' else scope['provider_ids']
    with core.db_session() as db:
        rows = load_rows(db, core, start, end, tenant_id=scope['tenant_id'], provider_ids=provider_ids)
    c = st.columns(5)
    c[0].metric('นัดวันนี้', sum(1 for r in rows if r['code'] != 'CANCELLED'))
    c[1].metric('รอผู้ป่วยมา', sum(1 for r in rows if r['code'] == 'CONFIRMED'))
    c[2].metric('มาแล้ว / กำลังตรวจ', sum(1 for r in rows if r['code'] in ('CHECKED_IN', 'IN_CONSULT')))
    c[3].metric('ตรวจเสร็จ', sum(1 for r in rows if r['code'] == 'COMPLETED'))
    c[4].metric('ไม่มา', sum(1 for r in rows if r['code'] == 'NO_SHOW'))

def handle_stripe_return(core) -> None:
    """ตรวจรับผลเมื่อคนไข้จ่ายเงินผ่าน Stripe เสร็จแล้วเด้งกลับมาที่หน้า /appointments"""
    pay_state = st.query_params.get('payment')
    session_id = st.query_params.get('session_id')
    if not pay_state:
        return
    if pay_state == 'cancel':
        st.info('คุณได้ยกเลิกการชำระเงิน สามารถเลือกเวลาและทำรายการใหม่ได้ทุกเมื่อครับ')
        st.query_params.clear()
        return
    if pay_state == 'success' and session_id:
        ref_key = session_id[-60:]  # เก็บ 60 ตัวท้ายไว้เช็กกันบันทึกซ้ำใน ApptHistory
        with core.db_session() as db:
            already = db.execute(
                select(ApptHistory.id).where(
                    ApptHistory.action == 'STRIPE_PAID',
                    ApptHistory.to_value == ref_key,
                )
            ).first()
        if already:
            st.success('ชำระเงินและยืนยันนัดหมายเรียบร้อยแล้วครับ')
            st.query_params.clear()
            return
        try:
            res = verify_checkout_session(session_id)
        except Exception as exc:
            st.error(f'ตรวจสอบยอดชำระจาก Stripe ไม่สำเร็จ: {exc}')
            return
        if not res['paid']:
            st.warning('ระบบกำลังรอการยืนยันยอดชำระจาก Stripe กรุณารอสักครู่แล้วรีเฟรชหน้านี้ครับ')
            return
        m = res['metadata']
        day_obj = date.fromisoformat(m['day'])
        ok, msg = book(
            core,
            {'user_id': m.get('booked_by') or m['patient_user_id']},
            m['patient_user_id'],
            m['pt_id'],
            day_obj,
            m['hhmm'],
            m['mode'],
            m['visit_type'],
            m.get('symptoms', ''),
            m.get('phone', ''),
            receipt_url=res.get('receipt_url'),
            stripe_session_id=session_id,
        )
        if ok:
            # บันทึกประวัติ Stripe Session ID กันการบันทึกซ้ำหากคนไข้รีเฟรช
            with core.db_session() as db:
                latest_id = db.execute(
                    select(ApptHistory.appointment_id)
                    .where(ApptHistory.action == 'BOOKED')
                    .order_by(ApptHistory.created_at.desc())
                    .limit(1)
                ).scalar_one_or_none()
                if latest_id:
                    add_history(db, latest_id, 'STRIPE_PAID', f"{res['amount_thb']:.2f}", ref_key, m['patient_user_id'])
                for k in ('bk', 'bk_portal', 'bkstaff'):
                    _reset_pick(k)
            st.success(
                f"✅ ชำระเงินสำเร็จ {core.baht(res['amount_thb'])} และยืนยันนัดหมายเรียบร้อยแล้ว\n\n"
                f"📅 วัน-เวลานัดหมาย: {th_date(day_obj)} เวลา {m['hhmm']} น."
            )
            if res.get('receipt_url'):
                st.link_button('📄 พิมพ์หลักฐานการชำระเงิน (e-Slip)', res['receipt_url'], type='primary')
        else:
            st.error(f'ชำระเงินสำเร็จแล้ว แต่บันทึกนัดไม่สำเร็จ ({msg}) กรุณาติดต่อคลินิกพร้อมรหัสอ้างอิง: {ref_key}')
        st.query_params.clear()


def render(core) -> None:
    st.markdown(CSS, unsafe_allow_html=True)
    ensure_tables(core)
    handle_stripe_return(core)
    st.title('ตารางนัดหมายแพทย์')
    st.caption('จองนัด · ตารางรายวัน · ตารางรายสัปดาห์ · ติดตามสถานะ — '
               'เชื่อมกับการชำระเงิน ห้องตรวจ และเวชระเบียน OpenMRS ในระบบเดียว')
    ctx = st.session_state.get('ctx')
    if not ctx:
        st.info('กรุณาเข้าสู่ระบบก่อนใช้งานตารางนัดหมาย')
        return
    core.show_flash()
    with core.db_session() as db:
        scope = build_scope(db, core, ctx)
    kind = scope['kind']

    if kind == 'PATIENT':
        t1, t2 = st.tabs(['จองนัดแพทย์', 'นัดหมายของฉัน'])
        with t1:
            render_booking(core, ctx, scope, 'bk')
        with t2:
            render_my_appointments(core, ctx, scope, 'my')
    elif kind in ('DOCTOR', 'CLINIC'):
        if not scope['provider_ids']:
            st.info('ยังไม่มีแพทย์ผูกกับบัญชีนี้')
            return
        if scope.get('tenant_status') != 'ACTIVE':
            st.warning('เทนแนนต์นี้ยังไม่ผ่านการอนุมัติ KYC ผู้ป่วยจะยังจองนัดไม่ได้ แต่ตั้งเวลาทำงานล่วงหน้าได้')
        render_today_kpis(core, scope)
        tabs = st.tabs(['ตารางรายวัน', 'ตารางรายสัปดาห์', 'ภาพรวมและติดตามสถานะ', 'จองนัดแทนผู้ป่วย',
                        'เวลาทำงานและปิดเวลา'])
        with tabs[0]:
            render_daily(core, ctx, scope, 'daily')
        with tabs[1]:
            render_weekly(core, ctx, scope, 'week')
        with tabs[2]:
            render_overview(core, ctx, scope, 'ov')
        with tabs[3]:
            render_booking(core, ctx, scope, 'bkstaff')
        with tabs[4]:
            render_settings(core, ctx, scope, 'set')
    elif kind == 'PLATFORM':
        render_today_kpis(core, scope)
        render_overview(core, ctx, scope, 'ovall')
    else:
        st.info('บทบาทนี้ไม่มีตารางนัดหมาย (ร้านยาดูออเดอร์ได้ที่ "พื้นที่ทำงานของฉัน")')