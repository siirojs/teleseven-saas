# =============================================================================
# Teleseven: Health@7/24 + OpenMRS — app.py (ไฟล์หลัก)
#
# ทำงานคู่กับ Doctor_appointment.py (ตารางนัดหมาย) เป็นระบบเดียว
# ใช้ได้ทั้งบนเครื่องตัวเอง (SQLite + OpenMRS localhost) และบนเว็บจริง app.teleseven.org
#
# รันบนเครื่อง:   streamlit run app.py
# รันบน Render:  streamlit run app.py --server.port $PORT --server.address 0.0.0.0 --server.headless true
#
# Environment variables (ไม่ตั้งก็ได้ จะใช้ค่าเริ่มต้นสำหรับเครื่องตัวเอง)
#   DATABASE_URL      postgresql://...  (ไม่ตั้ง = SQLite ไฟล์ telemed_single.db)
#   WEBSITE_URL       https://www.teleseven.org
#   DEMO_MODE         1 = แสดงบัญชีทดลองและปุ่มล็อกอินคลิกเดียว / 0 = ปิด (ใช้งานจริง)
#   DEMO_PASSWORD     รหัสผ่านบัญชีทดลอง (ค่าเริ่มต้น Demo@1234)
#   ALLOW_RESET       1 = มีปุ่มล้างฐานข้อมูล (ค่าเริ่มต้น: เปิดบนเครื่อง ปิดบน Render)
#   OPENMRS_ENABLED   1 / 0
#   OPENMRS_URL, OPENMRS_SPA_URL, OPENMRS_USER, OPENMRS_PASSWORD
# =============================================================================
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import secrets
import types
import uuid
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import requests
from html import escape as hesc
import streamlit as st
import gateway as gw
import partner_finance as pf
import accounting as acc
import vdo_call as vc
import user_directory as ud
import partner_location as pl
import i18n
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    func,
    select,
)
from sqlalchemy import text as sa_text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

import Doctor_appointment as da

import brand
st.set_page_config(page_title='Teleseven: Health@7/24', page_icon=brand.FAVICON, layout='wide',
                   initial_sidebar_state='expanded')



# =============================================================================
# 1. ตั้งค่าระบบ
# =============================================================================
BASE_DIR = Path(__file__).resolve().parent
ON_RENDER = bool(os.getenv('RENDER'))   # Render ตั้งค่านี้ให้อัตโนมัติ


def env_flag(name: str, default: bool) -> bool:
    return os.getenv(name, '1' if default else '0').strip().lower() in ('1', 'true', 'yes', 'on')


DB_PATH = BASE_DIR / 'telemed_single.db'
DATABASE_URL = (os.getenv('DATABASE_URL') or '').strip() or 'sqlite:///' + str(DB_PATH)
if DATABASE_URL.startswith('postgres://'):
    DATABASE_URL = DATABASE_URL.replace('postgres://', 'postgresql://', 1)
IS_SQLITE = DATABASE_URL.startswith('sqlite')

DEMO_MODE = env_flag('DEMO_MODE', False)
ALLOW_RESET = env_flag('ALLOW_RESET', not ON_RENDER)
DEMO_PASSWORD = os.getenv('DEMO_PASSWORD', 'Demo@1234')
BRAND_NAME = 'Teleseven: Health@7/24'
WEBSITE_URL = (os.getenv('WEBSITE_URL')
               or ('https://www.teleseven.org' if ON_RENDER else 'http://localhost:8000')).rstrip('/')

TZ_TH = timezone(timedelta(hours=7))
PHARMACY_COMMISSION_PCT = 8.0   # แพลตฟอร์มหักจากค่ายาของร้านในเครือข่าย
TAX_WITHHOLD_PCT = 3.0          # ภาษีหัก ณ ที่จ่าย
SETTLE_DAYS = 2                 # เงินเข้า Pending แล้วปลดเป็น Available หลัง T+2
SLA_MINUTES = 30                # ร้านยาต้องรับออเดอร์ภายในกี่นาที
MAX_ROUTING_KM = 25.0           # ระยะไกลสุดที่ยอมให้จัดยา

OPENMRS_URL = (os.getenv('OPENMRS_URL') or 'http://localhost/openmrs').rstrip('/')
OPENMRS_SPA_URL = (os.getenv('OPENMRS_SPA_URL') or OPENMRS_URL + '/spa').rstrip('/')
OPENMRS_USER = os.getenv('OPENMRS_USER', 'admin')
OPENMRS_PASSWORD = os.getenv('OPENMRS_PASSWORD', 'Admin123')
OPENMRS_ENABLED = env_flag('OPENMRS_ENABLED', (not ON_RENDER) or bool(os.getenv('OPENMRS_URL')))
OMRS_REST = OPENMRS_URL + '/ws/rest/v1'
OMRS_FHIR = OPENMRS_URL + '/ws/fhir2/R4'
OMRS_TIMEOUT = (3, 20)
CIEL_TEXT_NOTE = '162169' + 'A' * 30
OMRS_GENDERS = {'M': 'ชาย', 'F': 'หญิง', 'O': 'อื่น ๆ'}
# ผู้ป่วยต้องมีเวชระเบียน OpenMRS และให้ความยินยอม (PDPA มาตรา 26) ก่อนจองนัด
REQUIRE_EMR = env_flag('REQUIRE_EMR_BEFORE_BOOKING', True)
OMRS_DOWN_CODES = {502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 530}


# =============================================================================
# 2. ความปลอดภัย (รหัสผ่าน PBKDF2-SHA256)
# =============================================================================
_PBKDF2_ROUNDS = 200_000
_SEP = ':'
_LEGACY_SEP = chr(36)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, _PBKDF2_ROUNDS)
    parts = ['pbkdf2_sha256', str(_PBKDF2_ROUNDS),
             base64.b64encode(salt).decode(), base64.b64encode(dk).decode()]
    return _SEP.join(parts)


def verify_password(password: str, stored: str | None) -> bool:
    stored = stored or ''
    sep = _SEP if _SEP in stored else _LEGACY_SEP
    try:
        _, rounds, salt_b64, hash_b64 = stored.split(sep)
        dk = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'),
                                 base64.b64decode(salt_b64), int(rounds))
        return hmac.compare_digest(dk, base64.b64decode(hash_b64))
    except (ValueError, TypeError):
        return False


# =============================================================================
# 3. โมเดลฐานข้อมูล
# =============================================================================
def new_id() -> str:
    return uuid.uuid4().hex


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def clip(value: str | None, n: int) -> str:
    return (value or '').strip()[:n]


class Base(DeclarativeBase):
    pass


class Mixin:
    id = Column(String(32), primary_key=True, default=new_id)
    created_at = Column(DateTime, default=utc_now, nullable=False)


def fk(table: str) -> Column:
    return Column(String(32), ForeignKey(table + '.id'), index=True)


class Plan(Mixin, Base):
    __tablename__ = 'plans'
    code = Column(String(32), unique=True, nullable=False)
    name = Column(String(128), nullable=False)
    monthly_price = Column(Float, default=0.0)
    share_pct = Column(Float, default=20.0)


class Tenant(Mixin, Base):
    __tablename__ = 'tenants'
    slug = Column(String(64), unique=True, nullable=False)
    type = Column(String(32), nullable=False)
    name = Column(String(255), nullable=False)
    status = Column(String(32), default='ACTIVE')
    plan_code = Column(String(32))
    share_pct = Column(Float, default=20.0)
    fulfillment_mode = Column(String(16), default='NETWORK')
    parent_tenant_id = fk('tenants')


class User(Mixin, Base):
    __tablename__ = 'users'
    email = Column(String(255), unique=True, nullable=False)
    full_name = Column(String(255))
    password_hash = Column(String(255), nullable=False)
    status = Column(String(16), default='ACTIVE')


class TenantMember(Mixin, Base):
    __tablename__ = 'tenant_members'
    user_id = fk('users')
    tenant_id = fk('tenants')
    role_code = Column(String(32), nullable=False)
    status = Column(String(16), default='ACTIVE')
    __table_args__ = (UniqueConstraint('user_id', 'tenant_id', 'role_code', name='uq_member_role'),)


class Provider(Mixin, Base):
    __tablename__ = 'providers'
    user_id = fk('users')
    specialty = Column(String(128))
    license_no = Column(String(64))
    license_verified = Column(Boolean, default=False)


class ProviderTenant(Mixin, Base):
    __tablename__ = 'provider_tenants'
    provider_id = fk('providers')
    tenant_id = fk('tenants')
    price = Column(Float, default=500.0)
    fee_share_pct = Column(Float, default=100.0)
    contract_type = Column(String(32), default='SOLO')
    status = Column(String(16), default='ACTIVE')
    __table_args__ = (UniqueConstraint('provider_id', 'tenant_id', name='uq_provider_tenant'),)


class Patient(Mixin, Base):
    __tablename__ = 'patients'
    user_id = fk('users')
    tenant_id = fk('tenants')
    address = Column(Text)
    lat = Column(Float)
    lng = Column(Float)


class Appointment(Mixin, Base):
    __tablename__ = 'appointments'
    tenant_id = fk('tenants')
    patient_id = fk('patients')
    provider_id = fk('providers')
    consult_mode = Column(String(16), default='VIDEO')
    status = Column(String(32), default='CONFIRMED')
    starts_at = Column(DateTime, index=True)
    price = Column(Float, default=0.0)
    net_amount = Column(Float, default=0.0)
    symptoms = Column(Text)
    diagnosis = Column(Text)
    # กันนัดซ้อน: แพทย์ 1 คนมีนัดที่ยังไม่ยกเลิกได้แค่ 1 นัดต่อช่วงเวลา (บังคับในระดับฐานข้อมูล)
    __table_args__ = (
        Index('uq_provider_active_slot', 'provider_id', 'starts_at', unique=True,
              sqlite_where=sa_text("status != 'CANCELLED'"),
              postgresql_where=sa_text("status != 'CANCELLED'")),
    )


class Payment(Mixin, Base):
    __tablename__ = 'payments'
    kind = Column(String(16), nullable=False)
    tenant_id = fk('tenants')
    patient_id = fk('patients')
    appointment_id = fk('appointments')
    rx_order_id = fk('rx_orders')
    gross_amount = Column(Float, default=0.0)
    platform_fee = Column(Float, default=0.0)
    doctor_amount = Column(Float, default=0.0)
    clinic_amount = Column(Float, default=0.0)
    pharmacy_amount = Column(Float, default=0.0)
    delivery_fee = Column(Float, default=0.0)
    tax_withheld = Column(Float, default=0.0)
    status = Column(String(16), default='PAID')
    paid_at = Column(DateTime)
    gateway_ref = Column(String(64))


class SplitSnapshot(Mixin, Base):
    __tablename__ = 'split_snapshots'
    payment_id = fk('payments')
    rules_json = Column(Text)
    amounts_json = Column(Text)


class Wallet(Mixin, Base):
    __tablename__ = 'wallets'
    party_type = Column(String(16), nullable=False)
    party_id = Column(String(32), index=True, nullable=False)
    tenant_id = fk('tenants')
    pending = Column(Float, default=0.0)
    available = Column(Float, default=0.0)
    on_hold = Column(Float, default=0.0)
    withheld = Column(Float, default=0.0)


class WalletTxn(Mixin, Base):
    __tablename__ = 'wallet_transactions'
    wallet_id = fk('wallets')
    txn_type = Column(String(32), nullable=False)
    bucket = Column(String(16), nullable=False)
    amount = Column(Float, nullable=False)
    note = Column(Text)
    source_id = Column(String(32))


class Payout(Mixin, Base):
    __tablename__ = 'payouts'
    wallet_id = fk('wallets')
    amount = Column(Float, default=0.0)
    status = Column(String(16), default='REQUESTED')
    requested_by = fk('users')
    approved_by = fk('users')
    paid_at = Column(DateTime)


class DrugCatalog(Mixin, Base):
    __tablename__ = 'drug_catalog'
    sku = Column(String(32), unique=True, nullable=False)
    name_th = Column(String(255), nullable=False)
    strength = Column(String(64))
    unit_price = Column(Float, default=0.0)
    is_controlled = Column(Boolean, default=False)


class Pharmacy(Mixin, Base):
    __tablename__ = 'pharmacies'
    tenant_id = fk('tenants')
    name = Column(String(255), nullable=False)
    address = Column(Text)
    lat = Column(Float)
    lng = Column(Float)
    open_time = Column(String(5), default='08:00')
    close_time = Column(String(5), default='21:00')
    can_controlled = Column(Boolean, default=False)
    is_active = Column(Boolean, default=True)


class PharmacyInventory(Mixin, Base):
    __tablename__ = 'pharmacy_inventory'
    pharmacy_id = fk('pharmacies')
    drug_id = fk('drug_catalog')
    qty_on_hand = Column(Integer, default=0)
    price = Column(Float, default=0.0)
    __table_args__ = (UniqueConstraint('pharmacy_id', 'drug_id', name='uq_pharmacy_drug'),)


class ServiceZone(Mixin, Base):
    __tablename__ = 'service_zones'
    name = Column(String(255), nullable=False)
    type = Column(String(16), default='RADIUS')
    centroid_lat = Column(Float)
    centroid_lng = Column(Float)
    radius_km = Column(Float, default=10.0)
    max_delivery_fee = Column(Float, default=60.0)
    is_active = Column(Boolean, default=True)


class ZonePharmacy(Mixin, Base):
    __tablename__ = 'zone_pharmacies'
    zone_id = fk('service_zones')
    pharmacy_id = fk('pharmacies')
    priority = Column(Integer, default=100)
    sla_score = Column(Float, default=0.5)
    is_allowed = Column(Boolean, default=True)


class Prescription(Mixin, Base):
    __tablename__ = 'prescriptions'
    tenant_id = fk('tenants')
    appointment_id = fk('appointments')
    patient_id = fk('patients')
    provider_id = fk('providers')
    rx_number = Column(String(32), unique=True, nullable=False)
    diagnosis = Column(Text)
    status = Column(String(16), default='ISSUED')


class PrescriptionItem(Mixin, Base):
    __tablename__ = 'prescription_items'
    prescription_id = fk('prescriptions')
    drug_id = fk('drug_catalog')
    quantity = Column(Integer, default=1)
    dosage = Column(String(255))


class RxOrder(Mixin, Base):
    __tablename__ = 'rx_orders'
    tenant_id = fk('tenants')
    prescription_id = fk('prescriptions')
    patient_id = fk('patients')
    pharmacy_id = fk('pharmacies')
    source = Column(String(16))
    status = Column(String(32), default='AWAITING_PAYMENT')
    drug_amount = Column(Float, default=0.0)
    delivery_fee = Column(Float, default=0.0)
    pharmacy_net = Column(Float, default=0.0)
    pharmacy_tax = Column(Float, default=0.0)
    routing_json = Column(Text)
    sla_deadline = Column(DateTime)
    reject_reason = Column(Text)


class KycSubmission(Mixin, Base):
    __tablename__ = 'tenant_kyc_submissions'
    tenant_id = fk('tenants')
    submitted_by = fk('users')
    documents = Column(Text)
    status = Column(String(32), default='PENDING_REVIEW')
    reviewer_id = fk('users')
    reviewed_at = Column(DateTime)
    notes = Column(Text)


class AuditLog(Mixin, Base):
    __tablename__ = 'audit_logs'
    actor_id = fk('users')
    tenant_id = fk('tenants')
    action = Column(String(64), nullable=False)
    entity_type = Column(String(64))
    entity_id = Column(String(32))
    detail = Column(Text)


class EmrPatientLink(Mixin, Base):
    __tablename__ = 'emr_patient_links'
    patient_id = fk('patients')
    given_name = Column(String(128))
    family_name = Column(String(128))
    gender = Column(String(1))
    birthdate = Column(String(10))
    address = Column(Text)
    consent_at = Column(DateTime)
    openmrs_uuid = Column(String(64), index=True)
    openmrs_identifier = Column(String(64))
    synced_at = Column(DateTime)
    __table_args__ = (UniqueConstraint('patient_id', name='uq_emr_patient'),)


class EmrEncounterLink(Mixin, Base):
    __tablename__ = 'emr_encounter_links'
    appointment_id = fk('appointments')
    status = Column(String(16), default='PENDING')
    note_text = Column(Text)
    visit_uuid = Column(String(64))
    encounter_uuid = Column(String(64))
    attempts = Column(Integer, default=0)
    last_error = Column(Text)
    synced_at = Column(DateTime)
    __table_args__ = (UniqueConstraint('appointment_id', name='uq_emr_encounter'),)


class EmrSyncLog(Mixin, Base):
    __tablename__ = 'emr_sync_logs'
    action = Column(String(32), nullable=False)
    entity_id = Column(String(64))
    ok = Column(Boolean, default=False)
    message = Column(Text)


# =============================================================================
# 4. การเชื่อมต่อฐานข้อมูล (ตารางของ app.py + Doctor_appointment.py)
# =============================================================================
def _all_metadata() -> list:
    return [Base.metadata, da.DBase.metadata, gw.GBase.metadata, pf.PBase.metadata, acc.ABase.metadata,
            vc.VBase.metadata, ud.UBase.metadata, pl.LBase.metadata]

@st.cache_resource(show_spinner='กำลังเตรียมระบบ...')
def get_db():
    if IS_SQLITE:
        engine = create_engine(DATABASE_URL, connect_args={'check_same_thread': False})
    else:
        engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_size=5, max_overflow=5, pool_recycle=300)
    for md in _all_metadata():
        md.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as db:
        seed_if_empty(db)
        platform = db.execute(select(Tenant).where(Tenant.slug == 'platform')).scalar_one_or_none()
        if platform is not None and platform.name != BRAND_NAME:
            platform.name = BRAND_NAME
        db.commit()
    return engine, factory


@contextmanager
def db_session():
    _, factory = get_db()
    db = factory()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def reset_database() -> None:
    engine, _ = get_db()
    if IS_SQLITE:
        engine.dispose()
        get_db.clear()
        DB_PATH.unlink(missing_ok=True)
    else:
        for md in reversed(_all_metadata()):
            md.drop_all(engine)
        engine.dispose()
        get_db.clear()


# =============================================================================
# 5. สิทธิ์และบทบาท (RBAC)
# =============================================================================
ROLE_LABEL = {
    'PATIENT': 'ผู้ป่วย',
    'SOLO_DOCTOR': 'แพทย์อิสระ',
    'DOCTOR_IN_CLINIC': 'แพทย์ในคลินิก',
    'CLINIC_OWNER': 'เจ้าของคลินิก',
    'PHARMACY_PHARMACIST': 'เภสัชกร',
    'SUPER_ADMIN': 'ผู้ดูแลแพลตฟอร์ม',
}
ROLE_PORTAL = {
    'PATIENT': 'PATIENT',
    'SOLO_DOCTOR': 'DOCTOR',
    'DOCTOR_IN_CLINIC': 'DOCTOR',
    'CLINIC_OWNER': 'CLINIC',
    'PHARMACY_PHARMACIST': 'PHARMACY',
    'SUPER_ADMIN': 'PLATFORM',
}
ROLE_PERMS = {
    'PATIENT': {'patient'},
    'SOLO_DOCTOR': {'doctor', 'doctor.earnings', 'doctor.payout'},
    'DOCTOR_IN_CLINIC': {'doctor'},
    'CLINIC_OWNER': {'clinic', 'clinic.finance', 'clinic.settings', 'clinic.payout'},
    'PHARMACY_PHARMACIST': {'pharmacy', 'pharmacy.payout'},
    'SUPER_ADMIN': {'platform', 'platform.finance', 'platform.kyc', 'platform.emr'},
}
for _role, (_label, _portal) in pf.EXTRA_ROLES.items():
    ROLE_LABEL[_role] = _label
    ROLE_PORTAL[_role] = _portal
    ROLE_PERMS[_role] = {'partner', 'partner.payout'}

def has_perm(ctx: dict, perm: str) -> bool:
    return perm in ROLE_PERMS.get(ctx.get('role', ''), set())


# =============================================================================
# 6. Split Engine
# =============================================================================
def calculate_split(
    *,
    gross_amount: float,
    discount: float = 0.0,
    drug_amount: float = 0.0,
    delivery_fee: float = 0.0,
    platform_pct: float = 20.0,
    doctor_share_pct: float = 100.0,
    pharmacy_commission_pct: float = PHARMACY_COMMISSION_PCT,
    tax_withhold_pct: float = TAX_WITHHOLD_PCT,
) -> dict[str, float]:
    net = round(gross_amount - discount, 2)
    consult_net = round(net - drug_amount - delivery_fee, 2)
    if consult_net < 0:
        raise ValueError('ส่วนลดมากกว่าค่าปรึกษา หรือยอดรวมไม่สมเหตุสมผล')
    platform_fee = round(consult_net * platform_pct / 100, 2)
    doctor_pool = round(consult_net - platform_fee, 2)
    doctor_amount = round(doctor_pool * doctor_share_pct / 100, 2)
    clinic_amount = round(doctor_pool - doctor_amount, 2)
    pharmacy_amount = round(drug_amount * (1 - pharmacy_commission_pct / 100), 2)
    drug_commission = round(drug_amount - pharmacy_amount, 2)
    platform_total = round(platform_fee + drug_commission, 2)
    payable = round(doctor_amount + clinic_amount + pharmacy_amount + delivery_fee, 2)
    doctor_tax = round(doctor_amount * tax_withhold_pct / 100, 2)
    pharmacy_tax = round(pharmacy_amount * tax_withhold_pct / 100, 2)
    result = {
        'net_amount': net,
        'consult_net': consult_net,
        'platform_fee': platform_fee,
        'platform_commission_from_drug': drug_commission,
        'platform_total': platform_total,
        'doctor_pool': doctor_pool,
        'doctor_amount': doctor_amount,
        'doctor_tax': doctor_tax,
        'clinic_amount': clinic_amount,
        'pharmacy_amount': pharmacy_amount,
        'pharmacy_tax': pharmacy_tax,
        'delivery_fee': round(delivery_fee, 2),
        'payable_total': payable,
        'tax_withheld': round(doctor_tax + pharmacy_tax, 2),
    }
    if abs(net - (platform_total + payable)) > 0.01:
        raise ValueError('ส่วนแบ่งไม่สมดุลกับยอดสุทธิ')
    return result


SPLIT_ROWS = [
    ('net_amount', 'ยอดที่ผู้ป่วยจ่ายสุทธิ'),
    ('platform_fee', 'ค่าธรรมเนียมแพลตฟอร์ม (จากค่าปรึกษา)'),
    ('platform_commission_from_drug', 'คอมมิชชันแพลตฟอร์ม (จากค่ายา)'),
    ('doctor_amount', 'ส่วนแบ่งแพทย์ (Doctor fee)'),
    ('doctor_tax', '  ↳ ภาษีหัก ณ ที่จ่ายของแพทย์'),
    ('clinic_amount', 'ส่วนแบ่งคลินิก'),
    ('pharmacy_amount', 'ร้านยาได้ (ค่ายาหลังหักคอมมิชชัน)'),
    ('pharmacy_tax', '  ↳ ภาษีหัก ณ ที่จ่ายของร้านยา'),
    ('delivery_fee', 'ค่าจัดส่ง → ร้านยา'),
]


def split_table(split: dict) -> list[dict]:
    return [{'รายการ': label, 'จำนวนเงิน (บาท)': split[key]} for key, label in SPLIT_ROWS]


# =============================================================================
# 7. Fulfillment Router
# =============================================================================
W_DISTANCE, W_STOCK, W_PRIORITY, W_SLA = 0.40, 0.30, 0.20, 0.10


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lng = math.radians(lng2 - lng1)
    a = (math.sin(d_lat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lng / 2) ** 2)
    return round(r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 2)


def score_candidate(distance_km: float, stock_ready: bool, priority: int, sla_score: float) -> float:
    distance_score = max(0.0, 1 - distance_km / MAX_ROUTING_KM)
    priority_score = max(0.0, 1 - priority / 200)
    return round(
        W_DISTANCE * distance_score
        + W_STOCK * (1.0 if stock_ready else 0.0)
        + W_PRIORITY * priority_score
        + W_SLA * max(0.0, min(1.0, sla_score)),
        4,
    )


def route_rx(db, tenant: Tenant, patient_lat: float, patient_lng: float,
             items: list[tuple[str, int]], mode: str | None = None) -> dict:
    mode = mode or tenant.fulfillment_mode or 'NETWORK'
    drug_ids = [d for d, _ in items]
    drugs = {d.id: d for d in db.execute(select(DrugCatalog).where(DrugCatalog.id.in_(drug_ids))).scalars()}
    needs_controlled = any(d.is_controlled for d in drugs.values())

    pool: list[tuple[Pharmacy, int, float, str, float]] = []
    if mode in ('OWN', 'HYBRID'):
        own_ids = [row[0] for row in db.execute(
            select(Tenant.id).where(Tenant.parent_tenant_id == tenant.id, Tenant.status == 'ACTIVE')).all()]
        if own_ids:
            for ph in db.execute(select(Pharmacy).where(Pharmacy.tenant_id.in_(own_ids),
                                                        Pharmacy.is_active.is_(True))).scalars():
                pool.append((ph, 10, 0.9, 'OWN', 40.0))
    if mode in ('NETWORK', 'HYBRID'):
        for zone in db.execute(select(ServiceZone).where(ServiceZone.is_active.is_(True))).scalars().all():
            if haversine_km(patient_lat, patient_lng, zone.centroid_lat, zone.centroid_lng) > zone.radius_km:
                continue
            rows = db.execute(
                select(ZonePharmacy, Pharmacy)
                .join(Pharmacy, Pharmacy.id == ZonePharmacy.pharmacy_id)
                .where(ZonePharmacy.zone_id == zone.id, ZonePharmacy.is_allowed.is_(True),
                       Pharmacy.is_active.is_(True))
            ).all()
            for zp, ph in rows:
                if any(p[0].id == ph.id for p in pool):
                    continue
                pool.append((ph, zp.priority, zp.sla_score, 'NETWORK', zone.max_delivery_fee))

    eligible, rejected = [], []
    for ph, priority, sla, source, max_fee in pool:
        inv = {i.drug_id: i for i in db.execute(
            select(PharmacyInventory).where(PharmacyInventory.pharmacy_id == ph.id)).scalars()}
        base = {'pharmacy_id': ph.id, 'ร้านยา': ph.name, 'ที่มา': source}
        if needs_controlled and not ph.can_controlled:
            rejected.append({**base, 'เหตุผล': 'ไม่มีสิทธิ์จ่ายยาควบคุมพิเศษ'})
            continue
        missing = [drugs[d].name_th for d, q in items if d not in inv or inv[d].qty_on_hand < q]
        if missing:
            rejected.append({**base, 'เหตุผล': 'ยาไม่พอ: ' + ', '.join(missing)})
            continue
        distance = haversine_km(patient_lat, patient_lng, ph.lat, ph.lng)
        if distance > MAX_ROUTING_KM:
            rejected.append({**base, 'เหตุผล': f'ไกลเกิน {MAX_ROUTING_KM:.0f} กม.'})
            continue
        eligible.append({
            **base,
            'distance_km': distance,
            'score': score_candidate(distance, True, priority, sla),
            'drug_amount': round(sum(inv[d].price * q for d, q in items), 2),
            'delivery_fee': float(round(min(max_fee, 20 + 5 * distance))),
        })
    eligible.sort(key=lambda x: (-x['score'], x['distance_km']))
    return {'mode': mode, 'needs_controlled': needs_controlled,
            'best': eligible[0] if eligible else None, 'scored': eligible, 'rejected': rejected}


# =============================================================================
# 8. Business logic ของ Telemed
# =============================================================================
def audit(db, actor_id, tenant_id, action, entity_type=None, entity_id=None, detail=None) -> None:
    db.add(AuditLog(actor_id=actor_id, tenant_id=tenant_id, action=clip(action, 64), entity_type=entity_type,
                    entity_id=entity_id, detail=detail))


def get_wallet(db, party_type: str, party_id: str, tenant_id: str | None) -> Wallet:
    wallet = db.execute(select(Wallet).where(Wallet.party_type == party_type, Wallet.party_id == party_id,
                                             Wallet.tenant_id == tenant_id)).scalar_one_or_none()
    if wallet is None:
        wallet = Wallet(party_type=party_type, party_id=party_id, tenant_id=tenant_id,
                        pending=0.0, available=0.0, on_hold=0.0, withheld=0.0)
        db.add(wallet)
        db.flush()
    return wallet


def wallet_move(db, wallet: Wallet, bucket: str, amount: float, txn_type: str, note: str,
                source_id: str | None = None) -> None:
    setattr(wallet, bucket, round((getattr(wallet, bucket) or 0.0) + amount, 2))
    db.add(WalletTxn(wallet_id=wallet.id, txn_type=txn_type, bucket=bucket, amount=round(amount, 2),
                     note=note, source_id=source_id))


def build_ctx(db, user_id: str, active_key: str | None = None) -> dict | None:
    user = db.get(User, user_id)
    rows = db.execute(
        select(TenantMember.tenant_id, TenantMember.role_code, Tenant.name, Tenant.type, Tenant.status)
        .join(Tenant, Tenant.id == TenantMember.tenant_id)
        .where(TenantMember.user_id == user_id, TenantMember.status == 'ACTIVE')
        .order_by(TenantMember.created_at)
    ).all()
    if not user or not rows:
        return None
    memberships = [{
        'key': f'{r.tenant_id}|{r.role_code}', 'tenant_id': r.tenant_id, 'role': r.role_code,
        'tenant_name': r.name, 'tenant_type': r.type, 'tenant_status': r.status,
    } for r in rows]
    active = next((m for m in memberships if m['key'] == active_key), memberships[0])
    return {
        'user_id': user.id, 'email': user.email, 'full_name': user.full_name or user.email,
        'memberships': memberships, 'active_key': active['key'], 'tenant_id': active['tenant_id'],
        'tenant_name': active['tenant_name'], 'tenant_type': active['tenant_type'],
        'tenant_status': active['tenant_status'], 'role': active['role'],
    }


def login_user(email: str, password: str) -> dict | None:
    with db_session() as db:
        user = db.execute(select(User).where(User.email == (email or '').strip().lower(),
                                             User.status == 'ACTIVE')).scalar_one_or_none()
        if user is None or not verify_password(password or '', user.password_hash):
            return None
        ctx = build_ctx(db, user.id)
        audit(db, user.id, ctx['tenant_id'] if ctx else None, 'LOGIN', 'user', user.id)
        return ctx


def register_patient(email: str, password: str, full_name: str) -> tuple[bool, str]:
    email = clip(email, 255).lower()
    if '@' not in email or '.' not in email.split('@')[-1] or len(password or '') < 8:
        return False, 'อีเมลไม่ถูกต้อง หรือรหัสผ่านสั้นกว่า 8 ตัวอักษร'
    with db_session() as db:
        if db.execute(select(User.id).where(User.email == email)).first():
            return False, 'อีเมลนี้ถูกใช้แล้ว'
        platform = db.execute(select(Tenant).where(Tenant.slug == 'platform')).scalar_one()
        user = User(email=email, full_name=clip(full_name, 255) or email, password_hash=hash_password(password))
        db.add(user)
        db.flush()
        db.add(Patient(user_id=user.id, tenant_id=platform.id, address='กรุงเทพฯ', lat=13.765, lng=100.643))
        db.add(TenantMember(user_id=user.id, tenant_id=platform.id, role_code='PATIENT'))
        audit(db, user.id, platform.id, 'REGISTER_PATIENT', 'user', user.id)
    return True, 'สมัครสมาชิกสำเร็จ เข้าสู่ระบบได้เลย'


def get_patient(db, user_id: str) -> Patient:
    patient = db.execute(select(Patient).where(Patient.user_id == user_id)).scalar_one_or_none()
    if patient is None:
        platform = db.execute(select(Tenant).where(Tenant.slug == 'platform')).scalar_one()
        patient = Patient(user_id=user_id, tenant_id=platform.id, address='กรุงเทพฯ', lat=13.765, lng=100.643)
        db.add(patient)
        db.flush()
    return patient

def book_and_pay(db, ctx: dict, pt_id: str, starts_at: datetime, mode: str,
                 symptoms: str) -> tuple[bool, str, str | None]:
    """จองนัดและชำระค่าปรึกษา คืนค่า (สำเร็จ, ข้อความ, appointment_id)"""
    pt = db.get(ProviderTenant, pt_id)
    if pt is None:
        return False, 'ไม่พบแพทย์ที่เลือก', None
    tenant = db.get(Tenant, pt.tenant_id)
    provider = db.get(Provider, pt.provider_id)
    if tenant.status != 'ACTIVE':
        return False, 'ผู้ให้บริการนี้ยังไม่เปิดรับนัด', None
    if db.execute(select(Appointment.id).where(Appointment.provider_id == provider.id,
                                               Appointment.starts_at == starts_at,
                                               Appointment.status != 'CANCELLED')).first():
        return False, 'ช่วงเวลานี้ถูกจองไปแล้ว กรุณาเลือกเวลาใหม่', None
    patient = get_patient(db, ctx['user_id'])
    rule = pf.rule_for_tenant(db, tenant)
    split = calculate_split(gross_amount=pt.price, platform_pct=rule['platform_pct'],
                            doctor_share_pct=pt.fee_share_pct, tax_withhold_pct=rule['wht_pct'])

    appt = Appointment(tenant_id=tenant.id, patient_id=patient.id, provider_id=provider.id, consult_mode=mode,
                       status='CONFIRMED', starts_at=starts_at, price=pt.price, net_amount=split['net_amount'],
                       symptoms=(symptoms or '').strip())
    db.add(appt)
    db.flush()
    pay = Payment(kind='CONSULT', tenant_id=tenant.id, patient_id=patient.id, appointment_id=appt.id,
                  gross_amount=split['net_amount'], platform_fee=split['platform_total'],
                  doctor_amount=split['doctor_amount'], clinic_amount=split['clinic_amount'],
                  tax_withheld=split['doctor_tax'], status='PAID', paid_at=utc_now(),
                  gateway_ref='SIM-PP-' + secrets.token_hex(4).upper())
    db.add(pay)
    db.flush()
    db.add(SplitSnapshot(payment_id=pay.id, amounts_json=json.dumps(split),
                         rules_json=json.dumps({'platform_pct': rule['platform_pct'],
                                                'doctor_share_pct': pt.fee_share_pct,
                                                'tax_withhold_pct': rule['wht_pct'],
                                                'rule_source': rule['source']}, ensure_ascii=False)))

    doctor_wallet = get_wallet(db, 'PROVIDER', provider.id, tenant.id)
    doctor_net = round(split['doctor_amount'] - split['doctor_tax'], 2)
    wallet_move(db, doctor_wallet, 'pending', doctor_net, 'CONSULT_EARNING', f'ค่าปรึกษานัด {appt.id[:8]}', appt.id)
    if split['doctor_tax'] > 0:
        wallet_move(db, doctor_wallet, 'withheld', split['doctor_tax'], 'TAX_WITHHELD',
                    f'ภาษีหัก ณ ที่จ่าย {rule["wht_pct"]:g}%', appt.id)
    if split['clinic_amount'] > 0:
        clinic_wallet = get_wallet(db, 'TENANT', tenant.id, tenant.id)
        wallet_move(db, clinic_wallet, 'pending', split['clinic_amount'], 'CLINIC_SHARE',
                    f'ส่วนแบ่งคลินิกนัด {appt.id[:8]}', appt.id)
    audit(db, ctx['user_id'], tenant.id, 'BOOK_AND_PAY', 'appointment', appt.id, json.dumps(split))
    return True, (f'จองและชำระสำเร็จ {fmt_dt(starts_at)} · ชำระ {baht(split["net_amount"])} · '
                  f'แพทย์ได้ {baht(split["doctor_amount"])} (เข้า Pending {baht(doctor_net)})'), appt.id


def complete_consultation(db, ctx: dict, appt_id: str, diagnosis: str,
                          items: list[tuple[str, int, str]]) -> tuple[bool, str]:
    appt = db.get(Appointment, appt_id)
    if appt is None or appt.status != 'CONFIRMED':
        return False, 'ไม่พบนัด หรือนัดนี้ปิดไปแล้ว'
    appt.status = 'COMPLETED'
    appt.diagnosis = (diagnosis or '').strip() or '-'
    from Doctor_appointment import issue_receipt_no                # ← เพิ่มบรรทัด 827
    issue_receipt_no(db, appt.id)
    audit(db, ctx['user_id'], appt.tenant_id, 'COMPLETE_CONSULT', 'appointment', appt.id)
    if not items:
        return True, 'ปิดการปรึกษาแล้ว (ไม่มีการสั่งยา)'

    patient = db.get(Patient, appt.patient_id)
    tenant = db.get(Tenant, appt.tenant_id)
    rx = Prescription(tenant_id=tenant.id, appointment_id=appt.id, patient_id=patient.id,
                      provider_id=appt.provider_id, diagnosis=diagnosis,
                      rx_number='RX' + datetime.now(TZ_TH).strftime('%y%m%d') + '-' + secrets.token_hex(3).upper())
    db.add(rx)
    db.flush()
    for drug_id, qty, dosage in items:
        db.add(PrescriptionItem(prescription_id=rx.id, drug_id=drug_id, quantity=qty, dosage=clip(dosage, 255)))

    result = route_rx(db, tenant, patient.lat, patient.lng, [(d, q) for d, q, _ in items])
    best = result['best']
    order = RxOrder(tenant_id=tenant.id, prescription_id=rx.id, patient_id=patient.id,
                    routing_json=json.dumps({k: result[k] for k in ('mode', 'needs_controlled', 'scored', 'rejected')},
                                            ensure_ascii=False))
    if best:
        order.pharmacy_id = best['pharmacy_id']
        order.source = best['ที่มา']
        order.drug_amount = best['drug_amount']
        order.delivery_fee = best['delivery_fee']
        order.status = 'AWAITING_PAYMENT'
        msg = (f'ปิดการปรึกษาแล้ว ออกใบสั่งยา {rx.rx_number} · ระบบเลือก {best["ร้านยา"]} '
               f'({SOURCE_LABEL[best["ที่มา"]]}) · รอผู้ป่วยชำระค่ายา')
    else:
        order.status = 'NO_PHARMACY'
        order.drug_amount = 0.0
        order.delivery_fee = 0.0
        msg = f'ออกใบสั่งยา {rx.rx_number} แล้ว แต่ไม่พบร้านยาที่จัดได้'
    db.add(order)
    db.flush()
    audit(db, ctx['user_id'], tenant.id, 'ISSUE_RX', 'rx_order', order.id, msg)
    return True, msg


def pay_rx_order(db, ctx: dict, order_id: str) -> tuple[bool, str]:
    order = db.get(RxOrder, order_id)
    if order is None or order.status != 'AWAITING_PAYMENT':
        return False, 'ออเดอร์นี้ชำระไปแล้วหรือไม่พร้อมชำระ'
    pharmacy = db.get(Pharmacy, order.pharmacy_id)
    rule = pf.rule_for_tenant(db, db.get(Tenant, pharmacy.tenant_id))
    commission = 0.0 if order.source == 'OWN' else rule['platform_pct']
    split = calculate_split(gross_amount=order.drug_amount + order.delivery_fee, drug_amount=order.drug_amount,
                            delivery_fee=order.delivery_fee, platform_pct=0, pharmacy_commission_pct=commission,
                            tax_withhold_pct=rule['wht_pct'])
    pay = Payment(kind='DRUG', tenant_id=order.tenant_id, patient_id=order.patient_id, rx_order_id=order.id,
                  gross_amount=split['net_amount'], platform_fee=split['platform_total'],
                  pharmacy_amount=split['pharmacy_amount'], delivery_fee=split['delivery_fee'],
                  tax_withheld=split['pharmacy_tax'], status='PAID', paid_at=utc_now(),
                  gateway_ref='SIM-PP-' + secrets.token_hex(4).upper())
    db.add(pay)
    db.flush()
    db.add(SplitSnapshot(payment_id=pay.id, amounts_json=json.dumps(split),
                         rules_json=json.dumps({'pharmacy_commission_pct': commission, 'source': order.source})))
    wallet = get_wallet(db, 'PHARMACY', pharmacy.id, pharmacy.tenant_id)
    net = round(split['pharmacy_amount'] - split['pharmacy_tax'] + split['delivery_fee'], 2)
    wallet_move(db, wallet, 'on_hold', net, 'DRUG_SALE_HOLD', f'ออเดอร์ {order.id[:8]} รอส่งถึงผู้ป่วย', order.id)
    if split['pharmacy_tax'] > 0:
        wallet_move(db, wallet, 'withheld', split['pharmacy_tax'], 'TAX_WITHHELD', 'ภาษีหัก ณ ที่จ่าย 3%', order.id)
    order.pharmacy_net = net
    order.pharmacy_tax = split['pharmacy_tax']
    order.status = 'PAID'
    order.sla_deadline = utc_now() + timedelta(minutes=SLA_MINUTES)
    audit(db, ctx['user_id'], order.tenant_id, 'PAY_RX', 'rx_order', order.id)
    return True, f'ชำระค่ายา {baht(split["net_amount"])} แล้ว ร้านยาต้องรับออเดอร์ภายใน {SLA_MINUTES} นาที'


def pharmacy_action(db, ctx: dict, order_id: str, action: str, reason: str = '') -> tuple[bool, str]:
    transitions = {'ACCEPT': ('PAID', 'ACCEPTED'), 'REJECT': ('PAID', 'REJECTED'),
                   'SHIP': ('ACCEPTED', 'SHIPPED'), 'DELIVER': ('SHIPPED', 'DELIVERED')}
    order = db.get(RxOrder, order_id)
    expected, new_status = transitions[action]
    if order is None or order.status != expected:
        return False, 'สถานะออเดอร์เปลี่ยนไปแล้ว กรุณารีเฟรช'
    pharmacy = db.get(Pharmacy, order.pharmacy_id)
    wallet = get_wallet(db, 'PHARMACY', pharmacy.id, pharmacy.tenant_id)

    if action == 'ACCEPT':
        items = db.execute(select(PrescriptionItem).where(
            PrescriptionItem.prescription_id == order.prescription_id)).scalars().all()
        stock = []
        for item in items:
            inv = db.execute(select(PharmacyInventory).where(
                PharmacyInventory.pharmacy_id == pharmacy.id,
                PharmacyInventory.drug_id == item.drug_id)).scalar_one_or_none()
            if inv is None or inv.qty_on_hand < item.quantity:
                return False, 'สต็อกไม่พอสำหรับออเดอร์นี้'
            stock.append((inv, item.quantity))
        for inv, qty in stock:
            inv.qty_on_hand -= qty
    elif action == 'REJECT':
        wallet_move(db, wallet, 'on_hold', -order.pharmacy_net, 'DRUG_SALE_REVERSED', 'ร้านยาปฏิเสธออเดอร์', order.id)
        if order.pharmacy_tax:
            wallet_move(db, wallet, 'withheld', -order.pharmacy_tax, 'TAX_REVERSED', 'คืนภาษีที่หักไว้', order.id)
        payment = db.execute(select(Payment).where(Payment.rx_order_id == order.id,
                                                   Payment.status == 'PAID')).scalar_one_or_none()
        if payment:
            payment.status = 'REFUNDED'
        order.reject_reason = (reason or '').strip() or 'ไม่ระบุเหตุผล'
    elif action == 'DELIVER':
        wallet_move(db, wallet, 'on_hold', -order.pharmacy_net, 'RELEASE_HOLD', 'ส่งยาถึงผู้ป่วยแล้ว', order.id)
        wallet_move(db, wallet, 'pending', order.pharmacy_net, 'DRUG_SALE', f'รอปิดยอด T+{SETTLE_DAYS}', order.id)

    order.status = new_status
    audit(db, ctx['user_id'], pharmacy.tenant_id, 'RX_' + action, 'rx_order', order.id, reason or None)
    return True, f'อัปเดตออเดอร์เป็น "{sl(new_status)}" แล้ว'

def request_payout(db, ctx: dict, wallet_id: str, amount: float) -> tuple[bool, str]:
    wallet = db.get(Wallet, wallet_id)
    amount = round(float(amount), 2)
    if wallet is None or amount <= 0 or amount > round(wallet.available or 0.0, 2):
        return False, 'ยอดที่ขอโอนไม่ถูกต้อง'
    ok, why = pf.can_payout(db, wallet, DEMO_MODE)
    if not ok:
        return False, why
    wallet_move(db, wallet, 'available', -amount, 'PAYOUT_REQUEST', 'ขอโอนเงินเข้าบัญชี')
    payout = Payout(wallet_id=wallet.id, amount=amount, status='REQUESTED', requested_by=ctx['user_id'])
    db.add(payout)
    db.flush()
    audit(db, ctx['user_id'], wallet.tenant_id, 'PAYOUT_REQUEST', 'payout', payout.id, str(amount))
    return True, f'ส่งคำขอโอน {baht(amount)} แล้ว รอแพลตฟอร์มอนุมัติ'

def run_settlement(db, ctx: dict) -> tuple[bool, str]:
    wallets = db.execute(select(Wallet).where(Wallet.pending > 0.004)).scalars().all()
    total = 0.0
    for wallet in wallets:
        amount = round(wallet.pending, 2)
        wallet_move(db, wallet, 'pending', -amount, 'SETTLE_OUT', f'ปิดยอด T+{SETTLE_DAYS} (โหมดทดสอบ)')
        wallet_move(db, wallet, 'available', amount, 'SETTLE_IN', f'ปิดยอด T+{SETTLE_DAYS} (โหมดทดสอบ)')
        total += amount
    audit(db, ctx['user_id'], None, 'RUN_SETTLEMENT', detail=f'{len(wallets)} wallets, {total:.2f}')
    return True, f'ปิดยอดแล้ว {len(wallets)} กระเป๋า รวม {baht(total)} ย้ายจาก Pending → Available'


def review_payout(db, ctx: dict, payout_id: str, approve: bool) -> tuple[bool, str]:
    payout = db.get(Payout, payout_id)
    if payout is None or payout.status != 'REQUESTED':
        return False, 'คำขอนี้ถูกจัดการไปแล้ว'
    payout.approved_by = ctx['user_id']
    if approve:
        payout.status = 'PAID'
        payout.paid_at = utc_now()
        msg = f'อนุมัติและโอน {baht(payout.amount)} แล้ว (จำลอง)'
    else:
        payout.status = 'REJECTED'
        wallet = db.get(Wallet, payout.wallet_id)
        wallet_move(db, wallet, 'available', payout.amount, 'PAYOUT_REVERSED', 'คำขอโอนถูกปฏิเสธ คืนยอด')
        msg = 'ปฏิเสธคำขอและคืนยอดเข้า Available แล้ว'
    audit(db, ctx['user_id'], None, 'PAYOUT_APPROVE' if approve else 'PAYOUT_REJECT', 'payout', payout.id)
    return True, msg


def review_kyc(db, ctx: dict, kyc_id: str, approve: bool, note: str) -> tuple[bool, str]:
    sub = db.get(KycSubmission, kyc_id)
    if sub is None or sub.status != 'PENDING_REVIEW':
        return False, 'รายการนี้ถูกตรวจไปแล้ว'
    tenant = db.get(Tenant, sub.tenant_id)
    sub.status = 'APPROVED' if approve else 'REJECTED'
    sub.reviewer_id = ctx['user_id']
    sub.reviewed_at = utc_now()
    sub.notes = note
    tenant.status = 'ACTIVE' if approve else 'REJECTED'
    if approve:
        provider_ids = [r[0] for r in db.execute(select(ProviderTenant.provider_id).where(
            ProviderTenant.tenant_id == tenant.id)).all()]
        for pid in provider_ids:
            db.get(Provider, pid).license_verified = True
    audit(db, ctx['user_id'], tenant.id, 'KYC_APPROVE' if approve else 'KYC_REJECT', 'tenant', tenant.id, note)
    return True, f'{"อนุมัติ" if approve else "ปฏิเสธ"} {tenant.name} แล้ว'


def update_provider_terms(db, ctx: dict, pt_id: str, price: float, share: float) -> tuple[bool, str]:
    pt = db.get(ProviderTenant, pt_id)
    before = {'price': pt.price, 'share': pt.fee_share_pct}
    pt.price = round(price, 2)
    pt.fee_share_pct = round(share, 2)
    audit(db, ctx['user_id'], pt.tenant_id, 'UPDATE_PROVIDER_TERMS', 'provider_tenant', pt.id,
          json.dumps({'before': before, 'after': {'price': pt.price, 'share': pt.fee_share_pct}}))
    return True, 'บันทึกราคาและส่วนแบ่งแล้ว (มีผลกับนัดใหม่เท่านั้น นัดเก่าใช้ snapshot เดิม)'


def update_fulfillment_mode(db, ctx: dict, tenant_id: str, mode: str) -> tuple[bool, str]:
    tenant = db.get(Tenant, tenant_id)
    before = tenant.fulfillment_mode
    tenant.fulfillment_mode = mode
    audit(db, ctx['user_id'], tenant_id, 'UPDATE_FULFILLMENT', 'tenant', tenant_id, f'{before} → {mode}')
    return True, f'เปลี่ยนโหมดการจัดยาเป็น {mode} แล้ว'


# =============================================================================
# 9. OpenMRS client (REST + FHIR R4)
# =============================================================================
class OpenMRSError(Exception):
    pass

def omrs_call(method: str, url: str, **kwargs) -> dict:
    if not OPENMRS_ENABLED:
        raise OpenMRSError('ยังไม่ได้เปิดใช้การเชื่อมต่อระบบเวชระเบียนบนเซิร์ฟเวอร์นี้')
    try:
        resp = requests.request(method, url, auth=(OPENMRS_USER, OPENMRS_PASSWORD), timeout=OMRS_TIMEOUT,
                                headers={'Accept': 'application/json', **({'CF-Access-Client-Id': os.getenv('CF_ACCESS_CLIENT_ID', '').strip(), 'CF-Access-Client-Secret': os.getenv('CF_ACCESS_CLIENT_SECRET', '').strip()} if os.getenv('CF_ACCESS_CLIENT_ID') and os.getenv('CF_ACCESS_CLIENT_SECRET') else {})}, **kwargs)
    except requests.Timeout as exc:
        raise OpenMRSError('ระบบเวชระเบียนตอบช้าเกินไป กรุณาลองใหม่อีกครั้ง') from exc
    except requests.RequestException as exc:
        print('OpenMRS connect error:', exc.__class__.__name__, url)
        raise OpenMRSError('เชื่อมต่อระบบเวชระเบียนไม่ได้ในขณะนี้ กรุณาลองใหม่ภายหลัง') from exc
    if resp.status_code in (401, 403):
        raise OpenMRSError('ระบบเวชระเบียนปฏิเสธสิทธิ์ กรุณาแจ้งผู้ดูแลระบบ (ตรวจ OPENMRS_USER / OPENMRS_PASSWORD)')
    if resp.status_code in OMRS_DOWN_CODES:
        print('OpenMRS unavailable:', resp.status_code, resp.text[:300])
        raise OpenMRSError('ระบบเวชระเบียน (OpenMRS) ไม่พร้อมใช้งานชั่วคราว กรุณาลองใหม่ภายหลัง')
    if resp.status_code >= 400:
        print('OpenMRS error:', resp.status_code, resp.text[:300])
        raise OpenMRSError(f'ระบบเวชระเบียนตอบกลับข้อผิดพลาด (รหัส {resp.status_code})')
    if not resp.content:
        return {}
    try:
        return resp.json()
    except ValueError as exc:
        raise OpenMRSError('ระบบเวชระเบียนตอบกลับไม่ถูกต้อง กรุณาแจ้งผู้ดูแลระบบ (ตรวจค่า OPENMRS_URL)') from exc


@st.cache_data(ttl=30, show_spinner=False)
def omrs_online() -> tuple[bool, str]:
    if not OPENMRS_ENABLED:
        return False, 'ยังไม่ได้เปิดใช้การเชื่อมต่อ OpenMRS บนเซิร์ฟเวอร์นี้'
    try:
        data = omrs_call('GET', OMRS_REST + '/session')
    except OpenMRSError as exc:
        return False, str(exc)
    if not data.get('authenticated'):
        return False, 'เข้าสู่ระบบ OpenMRS ไม่สำเร็จ ตรวจสอบชื่อผู้ใช้และรหัสผ่าน'
    return True, (data.get('user') or {}).get('display', OPENMRS_USER)


def _pick(items: list[dict], preferred: list[str]) -> dict | None:
    by_name = {(i.get('display') or i.get('name') or '').strip().lower(): i for i in items}
    for name in preferred:
        if name.lower() in by_name:
            return by_name[name.lower()]
    return items[0] if items else None


@st.cache_data(ttl=600, show_spinner=False)
def omrs_metadata() -> dict:
    def results(path: str, **params) -> list[dict]:
        params.setdefault('v', 'default')
        return omrs_call('GET', OMRS_REST + path, params=params).get('results', [])

    def need(item, what):
        if not item:
            raise OpenMRSError('ไม่พบ' + what + 'ใน OpenMRS')
        return item

    id_type = need(_pick(results('/patientidentifiertype'), ['OpenMRS ID']), 'ประเภทเลขเวชระเบียน')
    sources = results('/idgen/identifiersource')
    source = next((s for s in sources if (s.get('identifierType') or {}).get('uuid') == id_type['uuid']), None)
    source = need(source or _pick(sources, []), 'ตัวสร้างเลขเวชระเบียน (idgen)')
    locations = results('/location', tag='Login Location') or results('/location')
    location = need(_pick(locations, ['Telemedicine', 'Outpatient Clinic']), 'สถานที่ (Location)')
    enc_type = need(_pick(results('/encountertype'), ['Telemedicine Consultation', 'Visit Note', 'Consultation']),
                    'ประเภท Encounter')
    visit_type = need(_pick(results('/visittype'), ['Telemedicine', 'Facility Visit']), 'ประเภท Visit')
    return {
        'id_type': id_type['uuid'], 'id_source': source['uuid'], 'location': location['uuid'],
        'encounter_type': enc_type['uuid'], 'visit_type': visit_type['uuid'],
        'labels': {
            'ประเภทเลขเวชระเบียน': id_type.get('display'),
            'ตัวสร้างเลข': source.get('display') or source.get('name'),
            'Location': location.get('display'),
            'Encounter type': enc_type.get('display'),
            'Visit type': visit_type.get('display'),
        },
    }


def omrs_chart_url(patient_uuid: str) -> str:
    return OPENMRS_SPA_URL + '/patient/' + patient_uuid + '/chart'


def omrs_dt(dt: datetime) -> str:
    return dt.strftime('%Y-%m-%dT%H:%M:%S.000+0000')


def omrs_create_patient(given: str, family: str, gender: str, birthdate: str, address: str | None) -> tuple[str, str]:
    meta = omrs_metadata()
    gen = omrs_call('POST', OMRS_REST + '/idgen/identifiersource/' + meta['id_source'] + '/identifier', json={})
    identifier = gen.get('identifier')
    if not identifier:
        raise OpenMRSError('สร้างเลข OpenMRS ID ไม่สำเร็จ')
    person = {'names': [{'givenName': given, 'familyName': family, 'preferred': True}],
              'gender': gender, 'birthdate': birthdate}
    if address:
        person['addresses'] = [{'address1': address[:255], 'preferred': True}]
    payload = {'person': person, 'identifiers': [{'identifier': identifier, 'identifierType': meta['id_type'],
                                                  'location': meta['location'], 'preferred': True}]}
    created = omrs_call('POST', OMRS_REST + '/patient', json=payload)
    return created['uuid'], identifier


def omrs_push_consult(patient_uuid: str, note_text: str) -> tuple[str, str]:
    meta = omrs_metadata()
    now = utc_now()
    active = omrs_call('GET', OMRS_REST + '/visit', params={'patient': patient_uuid, 'includeInactive': 'false',
                                                            'v': 'default'}).get('results', [])
    opened_here = not active
    if active:
        visit_uuid = active[0]['uuid']
    else:
        visit = omrs_call('POST', OMRS_REST + '/visit', json={
            'patient': patient_uuid, 'visitType': meta['visit_type'], 'location': meta['location'],
            'startDatetime': omrs_dt(now - timedelta(minutes=1))})
        visit_uuid = visit['uuid']
    encounter = omrs_call('POST', OMRS_REST + '/encounter', json={
        'patient': patient_uuid, 'encounterType': meta['encounter_type'], 'location': meta['location'],
        'visit': visit_uuid, 'encounterDatetime': omrs_dt(now - timedelta(seconds=30)),
        'obs': [{'concept': CIEL_TEXT_NOTE, 'value': note_text}]})
    if opened_here:
        omrs_call('POST', OMRS_REST + '/visit/' + visit_uuid, json={'stopDatetime': omrs_dt(utc_now())})
    return visit_uuid, encounter['uuid']


def _fhir_entries(path: str, params: dict) -> list[dict]:
    bundle = omrs_call('GET', OMRS_FHIR + path, params=params)
    return [e.get('resource', {}) for e in (bundle.get('entry') or [])]


def _cc_text(cc: dict | None) -> str:
    cc = cc or {}
    if cc.get('text'):
        return cc['text']
    for coding in cc.get('coding') or []:
        if coding.get('display'):
            return coding['display']
    return '-'


@st.cache_data(ttl=60, show_spinner=False)
def omrs_allergies(patient_uuid: str) -> list[dict]:
    rows = []
    for r in _fhir_entries('/AllergyIntolerance', {'patient': patient_uuid}):
        reactions = r.get('reaction') or []
        manifest = [_cc_text(m) for rx in reactions for m in (rx.get('manifestation') or [])]
        severity = next((rx.get('severity') for rx in reactions if rx.get('severity')), None)
        rows.append({'สารที่แพ้': _cc_text(r.get('code')), 'อาการ': ', '.join(manifest) or '-',
                     'ความรุนแรง': severity or r.get('criticality') or '-',
                     'บันทึกเมื่อ': (r.get('recordedDate') or '')[:10]})
    return rows


@st.cache_data(ttl=60, show_spinner=False)
def omrs_medications(patient_uuid: str) -> list[dict]:
    rows = []
    for r in _fhir_entries('/MedicationRequest', {'patient': patient_uuid}):
        dosage = r.get('dosageInstruction') or []
        rows.append({'ยา': (r.get('medicationReference') or {}).get('display')
                     or _cc_text(r.get('medicationCodeableConcept')),
                     'สถานะ': r.get('status', '-'), 'สั่งเมื่อ': (r.get('authoredOn') or '')[:10],
                     'วิธีใช้': (dosage[0].get('text') if dosage else None) or '-'})
    return rows


@st.cache_data(ttl=60, show_spinner=False)
def omrs_encounters(patient_uuid: str) -> list[dict]:
    rows = []
    for r in _fhir_entries('/Encounter', {'subject': patient_uuid}):
        start = (r.get('period') or {}).get('start') or ''
        types_ = r.get('type') or []
        locs = r.get('location') or []
        rows.append({'วันเวลา': start[:16].replace('T', ' '),
                     'ประเภท': _cc_text(types_[0]) if types_ else '-',
                     'สถานที่': ((locs[0].get('location') or {}).get('display') if locs else None) or '-'})
    rows.sort(key=lambda x: x['วันเวลา'], reverse=True)
    return rows


# =============================================================================
# 10. Business logic ของเวชระเบียน
# =============================================================================
def emr_log(db, action: str, entity_id: str | None, ok: bool, message: str | None) -> None:
    db.add(EmrSyncLog(action=action, entity_id=entity_id, ok=ok, message=(message or '')[:2000]))


def emr_link(db, patient_id: str) -> EmrPatientLink | None:
    return db.execute(select(EmrPatientLink).where(EmrPatientLink.patient_id == patient_id)).scalar_one_or_none()


def emr_ensure_patient(patient_id: str) -> tuple[str | None, str]:
    with db_session() as db:
        link = emr_link(db, patient_id)
        if link is None or not link.given_name or not link.consent_at:
            return None, 'ผู้ป่วยยังไม่ได้ลงทะเบียนเวชระเบียนหรือยังไม่ให้ความยินยอม'
        if link.openmrs_uuid:
            return link.openmrs_uuid, f'มีเวชระเบียนแล้ว ({link.openmrs_identifier})'
        data = (link.given_name, link.family_name, link.gender, link.birthdate, link.address)
    try:
        patient_uuid, identifier = omrs_create_patient(*data)
    except OpenMRSError as exc:
        with db_session() as db:
            emr_log(db, 'CREATE_PATIENT', patient_id, False, str(exc))
        return None, str(exc)
    with db_session() as db:
        link = emr_link(db, patient_id)
        link.openmrs_uuid = patient_uuid
        link.openmrs_identifier = identifier
        link.synced_at = utc_now()
        emr_log(db, 'CREATE_PATIENT', patient_id, True, 'OpenMRS ID ' + identifier)
        audit(db, None, None, 'EMR_CREATE_PATIENT', 'patient', patient_id, identifier)
    return patient_uuid, f'สร้างเวชระเบียนใน OpenMRS สำเร็จ เลขเวชระเบียน {identifier}'


def emr_save_profile(ctx: dict, patient_id: str, given: str, family: str, gender: str, birthdate: date,
                     address: str, consent: bool) -> tuple[bool, str]:
    if not consent:
        return False, 'ต้องได้รับความยินยอมจากผู้ป่วยก่อนบันทึกข้อมูลสุขภาพ'
    if not (given or '').strip() or not (family or '').strip():
        return False, 'กรุณากรอกชื่อและนามสกุล'
    with db_session() as db:
        link = emr_link(db, patient_id)
        if link is None:
            link = EmrPatientLink(patient_id=patient_id)
            db.add(link)
        link.given_name = clip(given, 128)
        link.family_name = clip(family, 128)
        link.gender = gender
        link.birthdate = birthdate.isoformat()
        link.address = (address or '').strip()
        link.consent_at = link.consent_at or utc_now()
        audit(db, ctx['user_id'], None, 'EMR_CONSENT', 'patient', patient_id,
              'ยินยอมให้เก็บและใช้ข้อมูลสุขภาพในเวชระเบียน (PDPA)')
    patient_uuid, msg = emr_ensure_patient(patient_id)
    if patient_uuid is None:
        return False, 'บันทึกข้อมูลและความยินยอมไว้แล้ว แต่ยังส่งเข้า OpenMRS ไม่สำเร็จ: ' + msg
    return True, msg


def emr_build_note(db, appt_id: str) -> tuple[str, str]:
    appt = db.get(Appointment, appt_id)
    provider = db.get(Provider, appt.provider_id)
    doctor = db.get(User, provider.user_id)
    tenant = db.get(Tenant, appt.tenant_id)
    rx = db.execute(select(Prescription).where(Prescription.appointment_id == appt_id)).scalar_one_or_none()
    lines = [
        '[Telemedicine] สรุปการปรึกษาจากระบบ Telemed Marketplace',
        f'นัดหมาย: {fmt_dt(appt.starts_at)} น. · ช่องทาง: {MODE_LABEL.get(appt.consult_mode, appt.consult_mode)}',
        f'แพทย์: {doctor.full_name} (ใบอนุญาต {provider.license_no or "-"}) · ผู้ให้บริการ: {tenant.name}',
        f'S - อาการที่ผู้ป่วยแจ้ง: {appt.symptoms or "-"}',
        f'A - การวินิจฉัย: {appt.diagnosis or "-"}',
    ]
    if rx:
        lines.append(f'P - ใบสั่งยา {rx.rx_number}:')
        for item in rx_items(db, rx.id):
            lines.append(f'  - {item["ยา"]} จำนวน {item["จำนวน"]} · {item["วิธีใช้"]}')
    else:
        lines.append('P - ไม่มีการสั่งยา')
    lines.append('รหัสอ้างอิงนัด: ' + appt.id)
    return appt.patient_id, '\n'.join(lines)


def emr_push_encounter(appt_id: str) -> tuple[bool, str]:
    with db_session() as db:
        patient_id, note = emr_build_note(db, appt_id)
        rec = db.execute(select(EmrEncounterLink).where(
            EmrEncounterLink.appointment_id == appt_id)).scalar_one_or_none()
        if rec is None:
            rec = EmrEncounterLink(appointment_id=appt_id, status='PENDING', attempts=0)
            db.add(rec)
        if rec.status == 'SYNCED':
            return True, 'บันทึกเข้า OpenMRS ไว้แล้วก่อนหน้านี้'
        rec.note_text = note
    patient_uuid, msg = emr_ensure_patient(patient_id)
    error, visit_uuid, encounter_uuid = None, None, None
    if patient_uuid is None:
        error = msg
    else:
        try:
            visit_uuid, encounter_uuid = omrs_push_consult(patient_uuid, note)
        except OpenMRSError as exc:
            error = str(exc)
    with db_session() as db:
        rec = db.execute(select(EmrEncounterLink).where(EmrEncounterLink.appointment_id == appt_id)).scalar_one()
        rec.attempts = (rec.attempts or 0) + 1
        if error:
            rec.status = 'FAILED'
            rec.last_error = error
        else:
            rec.status = 'SYNCED'
            rec.visit_uuid = visit_uuid
            rec.encounter_uuid = encounter_uuid
            rec.synced_at = utc_now()
            rec.last_error = None
        emr_log(db, 'PUSH_ENCOUNTER', appt_id, error is None, error or encounter_uuid)
    if error:
        return False, f'ยังไม่ได้บันทึกเข้า OpenMRS ({error}) เก็บไว้ในคิวส่งซ้ำแล้ว'
    omrs_encounters.clear()
    return True, 'บันทึกสรุปการปรึกษาเข้า OpenMRS แล้ว'


def emr_retry_all() -> tuple[int, int]:
    with db_session() as db:
        patient_ids = [r[0] for r in db.execute(select(EmrPatientLink.patient_id).where(
            EmrPatientLink.consent_at.isnot(None), EmrPatientLink.openmrs_uuid.is_(None))).all()]
        appt_ids = [r[0] for r in db.execute(select(EmrEncounterLink.appointment_id).where(
            EmrEncounterLink.status != 'SYNCED')).all()]
    done = sum(1 for pid in patient_ids if emr_ensure_patient(pid)[0])
    done += sum(1 for aid in appt_ids if emr_push_encounter(aid)[0])
    return done, len(patient_ids) + len(appt_ids)


# =============================================================================
# 11. ข้อมูลตัวอย่าง (seed)
# =============================================================================
DEMO_ACCOUNTS = [
    ('patient@demo.th', 'ผู้ป่วย', 'ลงทะเบียนเวชระเบียน จองคิว ชำระเงิน'),
    ('doctor@demo.th', 'แพทย์ (2 เทนแนนต์)', 'แพทย์อิสระ + แพทย์ในคลินิก สลับได้'),
    ('owner@clinic.demo.th', 'เจ้าของคลินิก', 'รายได้ ส่วนแบ่ง โหมดจัดยา'),
    ('pharmacist@pharm.demo.th', 'เภสัชกรร้านเครือข่าย', 'ร้านยาใจดี'),
    ('pharmacy@clinic.demo.th', 'เภสัชกรร้านในเครือ', 'ห้องยาคลินิกสมิติ'),
    ('admin@platform.demo.th', 'ผู้ดูแลแพลตฟอร์ม', 'KYC ปิดยอด อนุมัติโอน สถานะ OpenMRS'),
    ('newdoctor@demo.th', 'แพทย์รอ KYC', 'ทดสอบการอนุมัติเทนแนนต์'),
]


def seed_if_empty(db) -> None:
    if db.execute(select(Tenant.id).limit(1)).first():
        return
    pw = hash_password(DEMO_PASSWORD)

    for code, name, price, share in [('SOLO', 'แพทย์อิสระ', 999, 20), ('STARTER', 'คลินิกสาขาเดียว', 2500, 20),
                                     ('PRO', 'คลินิกหลายสาขา', 4500, 18), ('PHARMACY', 'ร้านยา', 0, 8)]:
        db.add(Plan(code=code, name=name, monthly_price=price, share_pct=share))

    def tenant(**kw) -> Tenant:
        t = Tenant(**kw)
        db.add(t)
        db.flush()
        return t

    platform = tenant(slug='platform', type='PLATFORM', name='Telemed Marketplace', share_pct=20)
    clinic = tenant(slug='klinik-samiti', type='CLINIC', name='คลินิกสมิติ', plan_code='PRO',
                    share_pct=18, fulfillment_mode='HYBRID')
    solo = tenant(slug='dr-nutthawut', type='SOLO_DOCTOR', name='พญ. ณัฐวุฒิ (แพทย์อิสระ)', plan_code='SOLO',
                  share_pct=20, fulfillment_mode='NETWORK')
    newcomer = tenant(slug='dr-newcomer', type='SOLO_DOCTOR', name='นพ. ใหม่ ใจกล้า (แพทย์อิสระ)', plan_code='SOLO',
                      share_pct=20, fulfillment_mode='NETWORK', status='PENDING_REVIEW')
    t_jaidee = tenant(slug='pharmacy-jaidee', type='PHARMACY', name='ร้านยาใจดี', plan_code='PHARMACY', share_pct=8)
    t_sukjai = tenant(slug='pharmacy-sukjai', type='PHARMACY', name='ร้านยาสุขใจ', plan_code='PHARMACY', share_pct=8)
    t_own = tenant(slug='samiti-pharmacy', type='PHARMACY', name='ห้องยาคลินิกสมิติ', plan_code='PHARMACY',
                   share_pct=0, parent_tenant_id=clinic.id)

    def user(email: str, name: str) -> User:
        u = User(email=email, full_name=name, password_hash=pw)
        db.add(u)
        db.flush()
        return u

    u_patient = user('patient@demo.th', 'สมชาย ใจดี')
    u_doctor = user('doctor@demo.th', 'พญ. ณัฐวุฒิ วงศ์ทอง')
    u_owner = user('owner@clinic.demo.th', 'ผู้อำนวยการคลินิกสมิติ')
    u_pharm = user('pharmacist@pharm.demo.th', 'ภก. สมศักดิ์ (ร้านยาใจดี)')
    u_clinic_pharm = user('pharmacy@clinic.demo.th', 'ภญ. วรรณา (ห้องยาคลินิก)')
    u_admin = user('admin@platform.demo.th', 'ผู้ดูแลแพลตฟอร์ม')
    u_new = user('newdoctor@demo.th', 'นพ. ใหม่ ใจกล้า')

    for u, t, role in [(u_patient, platform, 'PATIENT'), (u_doctor, solo, 'SOLO_DOCTOR'),
                       (u_doctor, clinic, 'DOCTOR_IN_CLINIC'), (u_owner, clinic, 'CLINIC_OWNER'),
                       (u_pharm, t_jaidee, 'PHARMACY_PHARMACIST'), (u_clinic_pharm, t_own, 'PHARMACY_PHARMACIST'),
                       (u_admin, platform, 'SUPER_ADMIN'), (u_new, newcomer, 'SOLO_DOCTOR')]:
        db.add(TenantMember(user_id=u.id, tenant_id=t.id, role_code=role))
        db.flush()

    doc = Provider(user_id=u_doctor.id, specialty='อายุรกรรมทั่วไป', license_no='ว.12345', license_verified=True)
    new_doc = Provider(user_id=u_new.id, specialty='เวชศาสตร์ครอบครัว', license_no='ว.67890', license_verified=False)
    db.add_all([doc, new_doc])
    db.flush()
    db.add_all([
        ProviderTenant(provider_id=doc.id, tenant_id=solo.id, price=500, fee_share_pct=100, contract_type='SOLO'),
        ProviderTenant(provider_id=doc.id, tenant_id=clinic.id, price=800, fee_share_pct=70,
                       contract_type='AFFILIATED'),
        ProviderTenant(provider_id=new_doc.id, tenant_id=newcomer.id, price=400, fee_share_pct=100,
                       contract_type='SOLO'),
    ])
    db.add(Patient(user_id=u_patient.id, tenant_id=platform.id, address='ซ.รามคำแหง 150 เขตบางกะปิ กรุงเทพฯ',
                   lat=13.765, lng=100.643))

    drugs = [
        DrugCatalog(sku='PARA500', name_th='พาราเซตามอล', strength='500 mg', unit_price=1.5),
        DrugCatalog(sku='AMOX500', name_th='อะม็อกซีซิลลิน', strength='500 mg', unit_price=4.0),
        DrugCatalog(sku='CETI10', name_th='เซทิริซีน', strength='10 mg', unit_price=3.0),
        DrugCatalog(sku='OMEP20', name_th='โอเมพราโซล', strength='20 mg', unit_price=5.0),
        DrugCatalog(sku='DIAZ5', name_th='ไดอะซีแพม', strength='5 mg', unit_price=3.0, is_controlled=True),
    ]
    db.add_all(drugs)
    db.flush()

    ph_jaidee = Pharmacy(tenant_id=t_jaidee.id, name='ร้านยาใจดี', address='ถ.รามคำแหง บางกะปิ',
                         lat=13.771, lng=100.645, can_controlled=True)
    ph_sukjai = Pharmacy(tenant_id=t_sukjai.id, name='ร้านยาสุขใจ', address='ถ.เสรีไทย บางกะปิ',
                         lat=13.790, lng=100.660, can_controlled=False)
    ph_own = Pharmacy(tenant_id=t_own.id, name='ห้องยาคลินิกสมิติ', address='ในคลินิกสมิติ',
                      lat=13.760, lng=100.630, can_controlled=False)
    db.add_all([ph_jaidee, ph_sukjai, ph_own])
    db.flush()
    for ph, markup, skip in [(ph_jaidee, 1.0, set()), (ph_sukjai, 0.9, set()), (ph_own, 1.1, {'DIAZ5'})]:
        for d in drugs:
            if d.sku not in skip:
                db.add(PharmacyInventory(pharmacy_id=ph.id, drug_id=d.id, qty_on_hand=200,
                                         price=round(d.unit_price * markup, 2)))

    zone = ServiceZone(name='โซนบางกะปิ-วังทองหลาง', type='RADIUS', centroid_lat=13.766, centroid_lng=100.641,
                       radius_km=12, max_delivery_fee=60)
    db.add(zone)
    db.flush()
    db.add_all([ZonePharmacy(zone_id=zone.id, pharmacy_id=ph_jaidee.id, priority=50, sla_score=0.9),
                ZonePharmacy(zone_id=zone.id, pharmacy_id=ph_sukjai.id, priority=100, sla_score=0.6)])

    db.add(KycSubmission(tenant_id=newcomer.id, submitted_by=u_new.id, documents=json.dumps([
        'บัตรประชาชน (สำเนา)', 'ใบอนุญาตประกอบวิชาชีพเวชกรรม ว.67890',
        'หนังสือรับรองสถานะแพทย์ประจำสถานพยาบาล', 'หน้าสมุดบัญชีธนาคารสำหรับรับเงิน'], ensure_ascii=False)))
    audit(db, None, None, 'SEED', detail='สร้างข้อมูลตัวอย่าง')


# =============================================================================
# 12. ตัวช่วยแสดงผล
# =============================================================================
MODE_LABEL = {'VIDEO': 'วิดีโอคอล', 'CHAT': 'แชท', 'VOICE': 'โทรเสียง'}
SOURCE_LABEL = {'OWN': 'ร้านในเครือ (Own-store)', 'NETWORK': 'เครือข่ายในโซน (Network)'}
FULFILL_LABEL = {
    'OWN': 'Own-store — ใช้ร้านยาในเครือของคลินิกเท่านั้น',
    'NETWORK': 'Network — ใช้ร้านยาในโซนที่แพลตฟอร์มกำหนด',
    'HYBRID': 'Hybrid — ร้านในเครือได้คะแนน priority สูงกว่า แต่ใช้เครือข่ายได้ถ้าร้านในเครือไม่พร้อม',
}
TENANT_TYPE_LABEL = {'PLATFORM': 'แพลตฟอร์ม', 'CLINIC': 'คลินิก', 'SOLO_DOCTOR': 'แพทย์อิสระ', 'PHARMACY': 'ร้านยา'}
TENANT_TYPE_LABEL.update(pf.TENANT_TYPE_LABELS)
STATUS_LABEL = {
    'CONFIRMED': 'ยืนยันแล้ว', 'COMPLETED': 'ปรึกษาเสร็จ', 'CANCELLED': 'ยกเลิก',
    'NO_SHOW': 'ไม่มาตามนัด', 'CHECKED_IN': 'มาแล้ว · รอตรวจ', 'IN_CONSULT': 'กำลังตรวจ',
    'AWAITING_PAYMENT': 'รอชำระค่ายา', 'PAID': 'ชำระแล้ว', 'ACCEPTED': 'ร้านยารับออเดอร์',
    'REJECTED': 'ปฏิเสธ', 'SHIPPED': 'กำลังจัดส่ง', 'DELIVERED': 'ส่งถึงแล้ว',
    'NO_PHARMACY': 'ไม่พบร้านยาที่จัดได้', 'REQUESTED': 'รออนุมัติ', 'REFUNDED': 'คืนเงินแล้ว',
    'ACTIVE': 'ใช้งาน', 'PENDING_REVIEW': 'รอตรวจ KYC', 'APPROVED': 'อนุมัติ',
    'SYNCED': 'ส่งเข้า OpenMRS แล้ว', 'FAILED': 'ส่งไม่สำเร็จ', 'PENDING': 'รอส่ง',
}
def sl(status: str | None) -> str:
    return i18n.label('status', status, STATUS_LABEL)

def baht(value: float | None) -> str:
    return f'฿{(value or 0):,.2f}'


def to_th(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc).astimezone(TZ_TH)


def fmt_dt(dt: datetime | None) -> str:
    if not dt:
        return '-'
    return to_th(dt).strftime('%d/%m/%Y %H:%M')


def today_th() -> date:
    return datetime.now(TZ_TH).date()


def th_to_utc(day: date, hhmm: str) -> datetime:
    h, m = map(int, hhmm.split(':'))
    return datetime.combine(day, time(h, m), tzinfo=TZ_TH).astimezone(timezone.utc).replace(tzinfo=None)


def flash(ok: bool, msg: str) -> None:
    st.session_state['_flash'] = (ok, msg)
    st.rerun()


def show_flash() -> None:
    item = st.session_state.pop('_flash', None)
    if item:
        ok, msg = item
        if ok:
            st.success(msg)
        else:
            st.error(msg)


def show_table(rows: list[dict], empty_text: str) -> None:
    if rows:
        st.dataframe(rows, hide_index=True)
    else:
        st.info(empty_text)

@st.cache_resource
def _bootstrap_production_admin():
    email = (os.environ.get("SUPER_ADMIN_EMAIL") or "").strip().lower()
    password = (os.environ.get("SUPER_ADMIN_PASSWORD") or "").strip()
    full_name = (os.environ.get("SUPER_ADMIN_NAME") or "Platform Super Admin").strip()
    force_reset = os.environ.get("SUPER_ADMIN_FORCE_RESET", "0").strip() == "1"
    if not email or not password:
        return False
    try:
        with db_session() as db:
            # 1) สร้างหรืออัปเดต User (ใช้ new_id() ขนาด 32 ตัวอักษร ตาม Mixin.id)
            user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
            if user is None:
                user = User(
                    id=new_id(),
                    email=email,
                    full_name=full_name,
                    password_hash=hash_password(password),
                    status="ACTIVE",
                )
                db.add(user)
                db.flush()
            else:
                if force_reset:
                    user.password_hash = hash_password(password)
                if user.status != "ACTIVE":
                    user.status = "ACTIVE"

            # 2) หา Platform Tenant
            platform = db.execute(
                select(Tenant).where(Tenant.slug == "platform")
            ).scalar_one_or_none()
            if platform is None:
                platform = db.execute(
                    select(Tenant).where(Tenant.type == "PLATFORM")
                ).scalars().first()
            if platform is None:
                platform = db.execute(select(Tenant)).scalars().first()

            # 3) ผูกสิทธิ์ SUPER_ADMIN ในตาราง TenantMember
            if platform is not None:
                mem = db.execute(
                    select(TenantMember).where(
                        TenantMember.user_id == user.id,
                        TenantMember.tenant_id == platform.id,
                        TenantMember.role_code == "SUPER_ADMIN",
                    )
                ).scalar_one_or_none()
                if mem is None:
                    db.add(
                        TenantMember(
                            id=new_id(),
                            user_id=user.id,
                            tenant_id=platform.id,
                            role_code="SUPER_ADMIN",
                            status="ACTIVE",
                        )
                    )
                else:
                    mem.status = "ACTIVE"
        return True
    except Exception as exc:
        print("ensure_super_admin error:", exc)
        return False

def core_ns() -> types.SimpleNamespace:
    # ส่งฟังก์ชันและโมเดลทั้งหมดของไฟล์นี้ให้ Doctor_appointment.py ใช้ร่วมกัน
    return types.SimpleNamespace(**globals())


def rx_items(db, prescription_id: str) -> list[dict]:
    rows = db.execute(
        select(PrescriptionItem.quantity, PrescriptionItem.dosage, DrugCatalog.name_th,
               DrugCatalog.strength, DrugCatalog.is_controlled)
        .join(DrugCatalog, DrugCatalog.id == PrescriptionItem.drug_id)
        .where(PrescriptionItem.prescription_id == prescription_id)
    ).all()
    return [{'ยา': f'{r.name_th} {r.strength}' + (' [ยาควบคุม]' if r.is_controlled else ''),
             'จำนวน': r.quantity, 'วิธีใช้': r.dosage} for r in rows]


def show_routing(data: dict) -> None:
    st.caption(f'โหมด: {data.get("mode", "-")} · มียาควบคุมพิเศษ: {"ใช่" if data.get("needs_controlled") else "ไม่"}')
    scored = data.get('scored', [])
    if scored:
        st.dataframe([{
            'อันดับ': i + 1, 'ร้านยา': s['ร้านยา'], 'ที่มา': SOURCE_LABEL.get(s['ที่มา'], s['ที่มา']),
            'ระยะทาง (กม.)': s['distance_km'], 'คะแนน': s['score'],
            'ค่ายา': s['drug_amount'], 'ค่าส่ง': s['delivery_fee'],
        } for i, s in enumerate(scored)], hide_index=True)
    else:
        st.warning('ไม่มีร้านยาที่ผ่านเงื่อนไข')
    rejected = data.get('rejected', [])
    if rejected:
        st.caption('ร้านที่ถูกตัดออก')
        st.dataframe([{'ร้านยา': r['ร้านยา'], 'ที่มา': SOURCE_LABEL.get(r['ที่มา'], r['ที่มา']),
                       'เหตุผล': r['เหตุผล']} for r in rejected], hide_index=True)


def wallet_panel(ctx: dict, party_type: str, party_id: str, tenant_id: str | None, allow_payout: bool) -> None:
    with db_session() as db:
        wallet = get_wallet(db, party_type, party_id, tenant_id)
        txns = db.execute(select(WalletTxn).where(WalletTxn.wallet_id == wallet.id)
                          .order_by(WalletTxn.created_at.desc()).limit(100)).scalars().all()
        payouts = db.execute(select(Payout).where(Payout.wallet_id == wallet.id)
                             .order_by(Payout.created_at.desc())).scalars().all()
    c = st.columns(4)
    c[0].metric('ค้างรับ (Pending)', baht(wallet.pending), help=f'ปลดเป็น Available หลัง T+{SETTLE_DAYS}')
    c[1].metric('พร้อมโอน (Available)', baht(wallet.available),
                help='ถ้าติดลบ แปลว่ามีการคืนเงินหลังโอนออกไปแล้ว จะหักจากรายได้รอบถัดไป')
    c[2].metric('พักไว้ (On hold)', baht(wallet.on_hold), help='รอส่งยาถึงผู้ป่วย หรือมีข้อพิพาท')
    c[3].metric('ภาษีหัก ณ ที่จ่าย', baht(wallet.withheld))

    if allow_payout:
        with st.form('payout_' + wallet.id):
            max_amount = float(max(round(wallet.available or 0.0, 2), 0.0))
            amount = st.number_input('ยอดที่ต้องการโอน (บาท)', min_value=0.0, max_value=max_amount,
                                     value=max_amount, step=100.0)
            submitted = st.form_submit_button('ขอโอนเงิน', type='primary', disabled=max_amount <= 0)
        if submitted:
            with db_session() as db:
                ok, msg = request_payout(db, ctx, wallet.id, amount)
            flash(ok, msg)

    st.caption('ความเคลื่อนไหวในกระเป๋า')
    show_table([{'เวลา': fmt_dt(t.created_at), 'ประเภท': t.txn_type, 'ถัง': t.bucket,
                 'จำนวน': t.amount, 'หมายเหตุ': t.note} for t in txns], 'ยังไม่มีรายการ')
    if payouts:
        st.caption('ประวัติการขอโอน')
        st.dataframe([{'เวลา': fmt_dt(p.created_at), 'จำนวน': p.amount, 'สถานะ': sl(p.status),
                       'โอนเมื่อ': fmt_dt(p.paid_at)} for p in payouts], hide_index=True)


# =============================================================================
# 13. หน้าจอแต่ละ portal
# =============================================================================
PAGES: dict = {}   # เติมใน main() ทุกรอบ ใช้สำหรับ st.switch_page / st.page_link


def require_login() -> dict | None:
    ctx = st.session_state.get('ctx')
    if not ctx:
        st.info('กรุณาเข้าสู่ระบบก่อนใช้งานหน้านี้')
        st.page_link(PAGES['login'], label='ไปหน้าเข้าสู่ระบบ', icon='🔐')
    return ctx


BRAND_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Thai:wght@400;500;600;700&family=Noto+Serif+Thai:wght@500;600;700&display=swap');
:root{--t7-ink:#1C1645;--t7-brand:#4B2FD6;--t7-dark:#3A21B8;--t7-soft:#F3F2F8;--t7-line:#E4E2EE;--t7-muted:#5D5A72}
header[data-testid="stHeader"]{background:transparent !important;height:0 !important;min-height:0 !important}
[data-testid="stToolbar"],[data-testid="stDecoration"],[data-testid="stStatusWidget"],#MainMenu,footer{display:none !important}
[data-testid="stSidebarCollapseButton"],[data-testid="stSidebarCollapsedControl"],[data-testid="stExpandSidebarButton"]{display:none !important}
.st-key-t7_sbopen{position:fixed;top:16px;left:16px;z-index:1000;width:auto !important}
.st-key-t7_sbopen button{background:#fff !important;color:#231158 !important;border:1px solid #E4E2EE !important;box-shadow:0 6px 18px rgba(28,22,69,.15)}
.st-key-t7_sbclose button{width:100%;background:transparent !important;color:#231158 !important;border:1px solid #E4E2EE !important}
.stApp{background:#fff}
.stApp,.stMarkdown,.stMarkdown p,.stMarkdown li,label,input,textarea,.stButton button,.stFormSubmitButton button,
[data-testid="stMetricValue"],[data-testid="stMetricLabel"],[data-testid="stCaptionContainer"]{font-family:'IBM Plex Sans Thai',system-ui,sans-serif !important}
h1,h2,h3{font-family:'Noto Serif Thai',Georgia,serif !important;color:var(--t7-ink) !important;font-weight:600 !important}
.block-container{padding-top:.8rem !important;max-width:1180px}
.stButton button,.stFormSubmitButton button,[data-testid="stLinkButton"] a{border-radius:999px !important;font-weight:600 !important}
.stButton button[kind="primary"],.stFormSubmitButton button[kind="primary"],[data-testid="stLinkButton"] a[kind="primary"]{background:var(--t7-brand) !important;border-color:var(--t7-brand) !important;color:#fff !important}
.stTabs [aria-selected="true"]{color:var(--t7-brand) !important}
.stTabs [data-baseweb="tab-highlight"]{background:var(--t7-brand) !important}
[data-testid="stSidebar"]{background:var(--t7-soft)}
.t7-side-logo{line-height:1;margin:4px 0 14px}
.t7-side-logo b{font-family:'Noto Serif Thai',serif;font-size:1.35rem;color:var(--t7-ink)}
.t7-side-logo b span,.t7-logo b span{color:var(--t7-brand)}
.t7-side-logo small,.t7-logo small{display:block;font-size:.58rem;letter-spacing:3px;color:var(--t7-brand);margin-top:4px;font-weight:600}
.t7-nav{display:grid;grid-template-columns:1fr auto 1fr;align-items:center;background:#fff;border-radius:12px;box-shadow:0 6px 24px rgba(28,22,69,.12);padding:10px 18px;max-width:1040px;margin:0 auto 22px}
.t7-links{display:flex;gap:22px;font-size:.88rem;font-weight:500}
.t7-links a,.t7-link{color:var(--t7-ink) !important;text-decoration:none !important}
.t7-links a:hover,.t7-link:hover{color:var(--t7-brand) !important}
.t7-logo{display:flex;flex-direction:column;align-items:center;line-height:1;text-decoration:none !important}
.t7-logo b{font-family:'Noto Serif Thai',serif;font-size:1.4rem;font-weight:700;color:var(--t7-ink)}
.t7-act{display:flex;justify-content:flex-end;align-items:center;gap:14px;font-size:.88rem;font-weight:500}
.t7-user{color:var(--t7-muted);font-size:.85rem}
.t7-btn{display:inline-block;border-radius:999px;font-weight:600;padding:9px 20px;font-size:.88rem;border:1.5px solid transparent;text-decoration:none !important;white-space:nowrap}
.t7-btn-primary{background:var(--t7-brand);color:#fff !important}
.t7-btn-primary:hover{background:var(--t7-dark)}
.t7-btn-light{background:#fff;color:var(--t7-brand) !important}
.t7-btn-ghost{border-color:rgba(255,255,255,.9);color:#fff !important}
.t7-hero{border-radius:22px;color:#fff;text-align:center;padding:64px 24px 52px;
  background:radial-gradient(circle at 18% 25%,rgba(140,115,255,.9) 0,transparent 45%),radial-gradient(circle at 85% 70%,rgba(80,200,220,.45) 0,transparent 40%),linear-gradient(135deg,#21175A,#4B2FD6)}
.t7-eyebrow{display:inline-block;font-size:.75rem;font-weight:600;letter-spacing:2px;background:rgba(255,255,255,.16);padding:6px 14px;border-radius:999px;margin-bottom:16px}
.t7-h1{font-family:'Noto Serif Thai',serif;font-weight:600;font-size:clamp(2rem,4.4vw,3.1rem);line-height:1.3;margin-bottom:12px;color:#fff}
.t7-hero p{color:#fff !important;opacity:.93;max-width:660px;margin:0 auto 26px;font-size:1.02rem}
.t7-ctas{display:flex;gap:12px;justify-content:center;flex-wrap:wrap}
.t7-note{margin-top:18px;font-size:.82rem;opacity:.85}
.t7-stats{display:grid;grid-template-columns:repeat(4,1fr);gap:16px;margin:26px 0 8px}
.t7-stats div{border:1px solid var(--t7-line);border-radius:14px;padding:18px;text-align:center;background:#fff}
.t7-stats b{display:block;font-family:'Noto Serif Thai',serif;font-size:1.6rem;color:var(--t7-brand)}
.t7-stats span{font-size:.85rem;color:var(--t7-muted)}
.t7-title{font-family:'Noto Serif Thai',serif;font-weight:600;font-size:clamp(1.4rem,2.6vw,2rem);text-align:center;color:var(--t7-ink);margin-top:44px;line-height:1.4}
.t7-sub{text-align:center;color:var(--t7-muted);max-width:640px;margin:8px auto 30px}
.t7-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:24px}
.t7-card{background:#fff;border:1px solid var(--t7-line);border-radius:14px;overflow:hidden;transition:transform .2s,box-shadow .2s}
.t7-card:hover{transform:translateY(-4px);box-shadow:0 16px 32px rgba(28,22,69,.10)}
.t7-card-top{height:110px;position:relative}
.t7-ico{position:absolute;left:18px;bottom:-22px;width:46px;height:46px;border-radius:12px;background:#fff;display:grid;place-items:center;box-shadow:0 6px 16px rgba(28,22,69,.15)}
.t7-card-body{padding:32px 20px 20px;line-height:1.7}
.t7-card-name{font-family:'Noto Serif Thai',serif;font-size:1.08rem;font-weight:600;color:var(--t7-ink)}
.t7-muted{color:var(--t7-muted);font-size:.88rem}
.t7-price{font-size:1.2rem;font-weight:700;color:var(--t7-ink);margin-top:6px}
.t7-ok{display:inline-block;background:#DCFCE7;color:#166534;border-radius:999px;padding:1px 10px;font-size:.76rem;font-weight:600}
.t7-more{display:inline-block;margin-top:10px;color:var(--t7-brand) !important;font-weight:600;font-size:.9rem;text-decoration:none !important}
.t7-steps{display:grid;grid-template-columns:repeat(3,1fr);gap:24px}
.t7-step{background:var(--t7-soft);border-radius:14px;padding:26px 22px}
.t7-step i{font-style:normal;width:40px;height:40px;border-radius:50%;background:#fff;color:var(--t7-brand);font-weight:700;display:grid;place-items:center;margin-bottom:12px}
.t7-step b{display:block;font-family:'Noto Serif Thai',serif;font-size:1.05rem;color:var(--t7-ink);margin-bottom:4px}
.t7-step span{color:var(--t7-muted);font-size:.9rem}
.t7-foot{margin-top:48px;background:#16113A;color:#CFCBE6;border-radius:20px;padding:34px 28px;display:flex;justify-content:space-between;align-items:center;gap:18px;flex-wrap:wrap;font-size:.86rem}
.t7-foot .t7-logo{align-items:flex-start}
.t7-foot .t7-logo b{color:#fff}
.t7-foot a{color:#CFCBE6 !important;text-decoration:none !important;margin-right:18px}
.t7-foot a:hover{color:#fff !important}
@media (max-width:920px){.t7-links{display:none}.t7-nav{grid-template-columns:auto 1fr}.t7-logo{align-items:flex-start}
  .t7-grid,.t7-steps,.t7-stats{grid-template-columns:1fr 1fr}}
@media (max-width:600px){.t7-grid,.t7-steps{grid-template-columns:1fr}.t7-user{display:none}}
</style>
"""

DOC_ICON = ('<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="#4B2FD6" stroke-width="2" '
            'stroke-linecap="round" stroke-linejoin="round"><circle cx="9" cy="7" r="4"/>'
            '<path d="M2 21v-1a6 6 0 0 1 12 0v1"/><path d="M16 11l2 2 4-4"/></svg>')
CARD_COLORS = [('#CFC6FF', '#7B61FF'), ('#BDE7F0', '#3C9DB8'), ('#FAD7E4', '#C9577F'),
               ('#FCE3C2', '#E08A2E'), ('#CDEFD8', '#2E9E62'), ('#D9DCEB', '#4A5385')]


def _a(href: str, label: str, cls: str) -> str:
    return f'<a class="t7-btn {cls}" href="{hesc(href)}" target="_self">{hesc(label)}</a>'


def render_topnav(ctx: dict | None) -> None:
    w = WEBSITE_URL
    links = ''.join(f'<a href="{w}/{h}" target="_self">{t}</a>' for t, h in [
        ('ผู้รับบริการ', '#care'), ('คลินิกและโรงพยาบาล', '#partners:0'),
        ('แพทย์', '#partners:1'), ('ร้านยา', '#partners:2')])
    if ctx:
        right = f'<span class="t7-user">{hesc(ctx["full_name"])}</span>' + _a('/portal', 'พื้นที่ทำงานของฉัน',
                                                                              't7-btn-primary')
    else:
        right = ('<a class="t7-link" href="/login" target="_self">เข้าสู่ระบบ</a>'
                 + _a('/login?tab=register', 'ลงทะเบียน', 't7-btn-primary'))
    st.markdown(f'<div class="t7-nav"><div class="t7-links">{links}</div>'
                f'<a class="t7-logo" href="{w}/" target="_self" aria-label="Teleseven HEALTH หน้าแรก">'
                f'{brand.img(brand.LOGO_COLOR, 44)}</a><div class="t7-act">{right}</div></div>',
                unsafe_allow_html=True)


def page_home() -> None:
    ctx = st.session_state.get('ctx')
    show_flash()
    with db_session() as db:
        counts = dict(db.execute(select(Tenant.type, func.count()).where(Tenant.status == 'ACTIVE')
                                 .group_by(Tenant.type)).all())
        offers = db.execute(
            select(Provider.id, User.full_name, Provider.specialty, Provider.license_verified,
                   Tenant.name, ProviderTenant.price)
            .join(Provider, Provider.id == ProviderTenant.provider_id)
            .join(User, User.id == Provider.user_id)
            .join(Tenant, Tenant.id == ProviderTenant.tenant_id)
            .where(Tenant.status == 'ACTIVE', ProviderTenant.status == 'ACTIVE')
            .order_by(ProviderTenant.price)
        ).all()
    n_doctors = len({o[0] for o in offers})
    portal = ROLE_PORTAL.get(ctx['role']) if ctx else None

    if ctx:
        eyebrow = 'สวัสดี คุณ' + ctx['full_name']
        ctas = _a('/portal', 'ไปที่พื้นที่ทำงานของฉัน', 't7-btn-light')
        if portal != 'PHARMACY':
            ctas += _a('/appointments', 'จองนัด / ตารางนัดหมาย', 't7-btn-ghost')
        book = '/appointments'
    else:
        eyebrow = 'VIRTUAL CARE PLATFORM'
        ctas = (_a('/login?tab=register&type=patient', 'เริ่มปรึกษาแพทย์', 't7-btn-light')
                + _a('/login', 'เข้าสู่ระบบ', 't7-btn-ghost'))
        book = '/login?tab=register&type=patient'

    st.markdown(
        '<div class="t7-hero">'
        f'<span class="t7-eyebrow">{hesc(eyebrow)}</span>'
        f'<div class="t7-h1">{BRAND_NAME}</div>'
        '<p>พบแพทย์ที่ผ่านการตรวจสอบใบอนุญาต นัดหมายและปรึกษาผ่านวิดีโอ รับยาถึงบ้าน '
        'และดูเวชระเบียนของคุณได้ทุกที่ทุกเวลา ในบัญชีเดียว</p>'
        f'<div class="t7-ctas">{ctas}</div>'
        '<div class="t7-note">ไม่ใช่บริการสำหรับเหตุฉุกเฉิน · กรณีฉุกเฉินโทร 1669</div></div>',
        unsafe_allow_html=True)

    stats = [(counts.get('CLINIC', 0), 'คลินิกในเครือข่าย'), (n_doctors, 'แพทย์ที่เปิดรับนัด'),
             (counts.get('PHARMACY', 0), 'ร้านยาพาร์ทเนอร์'), ('ทุกราย', 'ตรวจสอบใบอนุญาตก่อนให้บริการ')]
    st.markdown('<div class="t7-stats">' + ''.join(f'<div><b>{v}</b><span>{lbl}</span></div>' for v, lbl in stats)
                + '</div>', unsafe_allow_html=True)

    st.markdown('<div class="t7-title">แพทย์ที่เปิดรับนัด</div>'
                '<div class="t7-sub">เลือกแพทย์และเวลาที่สะดวก ชำระเงินออนไลน์ แล้วพบแพทย์ผ่านวิดีโอ แชท หรือโทรเสียง</div>',
                unsafe_allow_html=True)
    if offers:
        cards = []
        for i, (_, name, spec, verified, tname, price) in enumerate(offers):
            c1, c2 = CARD_COLORS[i % len(CARD_COLORS)]
            badge = '<span class="t7-ok">✓ ตรวจสอบใบอนุญาตแล้ว</span><br>' if verified else ''
            cards.append(
                f'<div class="t7-card"><div class="t7-card-top" style="background:linear-gradient(135deg,{c1},{c2})">'
                f'<span class="t7-ico">{DOC_ICON}</span></div><div class="t7-card-body">'
                f'<div class="t7-card-name">{hesc(name or "-")}</div>'
                f'<div class="t7-muted">{hesc(spec or "เวชปฏิบัติทั่วไป")}</div>'
                f'<div class="t7-muted">🏥 {hesc(tname or "-")}</div>{badge}'
                f'<div class="t7-price">{baht(price)} <span class="t7-muted">/ ครั้ง</span></div>'
                f'<a class="t7-more" href="{book}" target="_self">จองนัดแพทย์ท่านนี้ →</a></div></div>')
        st.markdown('<div class="t7-grid">' + ''.join(cards) + '</div>', unsafe_allow_html=True)
    else:
        st.info('ยังไม่มีแพทย์เปิดรับนัด')

    steps = [('เลือกแพทย์และเวลา', 'ดูประวัติแพทย์ ค่าบริการ และเวลาว่าง แล้วจองนัดพร้อมชำระเงินออนไลน์'),
             ('ปรึกษาผ่านวิดีโอ', 'แพทย์เห็นประวัติแพ้ยาและการรักษาเดิมของคุณ ช่วยให้การวินิจฉัยปลอดภัยยิ่งขึ้น'),
             ('รับยาถึงบ้าน', 'ใบสั่งยาส่งถึงร้านยาใกล้บ้าน เภสัชกรตรวจสอบและจัดส่ง ติดตามสถานะได้ตลอด')]
    st.markdown('<div class="t7-title">ใช้งานง่ายใน 3 ขั้นตอน</div><div class="t7-sub">ลงทะเบียนครั้งเดียว '
                'ใช้บริการได้กับทุกแพทย์และคลินิกในเครือข่าย</div><div class="t7-steps">'
                + ''.join(f'<div class="t7-step"><i>{n}</i><b>{t}</b><span>{d}</span></div>'
                          for n, (t, d) in enumerate(steps, 1)) + '</div>', unsafe_allow_html=True)

    if DEMO_MODE and not ctx:
        st.write('')
        with st.expander('สำหรับทดสอบระบบ: บัญชีทดลองและลำดับการทดสอบ'):
            st.markdown(
                '1. ผู้ดูแลแพลตฟอร์ม → แท็บ OpenMRS ตรวจว่าเชื่อมต่อได้\n'
                '2. ผู้ป่วย → แท็บเวชระเบียน ลงทะเบียนและให้ความยินยอม → ได้เลข OpenMRS ID\n'
                '3. ผู้ป่วย → จองนัด 2 นัด (แพทย์อิสระ และคลินิกสมิติ)\n'
                '4. แพทย์ → ตารางนัดหมาย เช็กอิน → เริ่มตรวจ → ห้องตรวจ ปิดการปรึกษาและสั่งยา\n'
                '5. ผู้ป่วย → ชำระค่ายา → เภสัชกร รับ จัดส่ง ส่งถึง\n'
                '6. ผู้ดูแลแพลตฟอร์ม → ปิดยอด → แพทย์อิสระ ขอโอน → ผู้ดูแลแพลตฟอร์ม อนุมัติ')
            st.caption(f'รหัสผ่านบัญชีทดลองทุกบัญชี: {DEMO_PASSWORD}')
            st.dataframe([{'อีเมล': e, 'บทบาท': r, 'ใช้ทดสอบ': d} for e, r, d in DEMO_ACCOUNTS], hide_index=True)

    w = WEBSITE_URL
    year = datetime.now(TZ_TH).year
    st.markdown(
        f'<div class="t7-foot"><a class="t7-logo" href="{w}/" target="_self">'
        f'{brand.img(brand.LOGO_WHITE, 40)}</a><div>'
        f'<a href="{w}/privacy" target="_self">นโยบายความเป็นส่วนตัว</a>'
        f'<a href="{w}/terms" target="_self">ข้อกำหนดการใช้บริการ</a>'
        f'<a href="{w}/#faq" target="_self">คำถามที่พบบ่อย</a></div>'
        f'<div>© {year} Teleseven · กรณีฉุกเฉินโทร 1669</div></div>',
        unsafe_allow_html=True)

def do_login(email: str, password: str) -> None:
    ctx = login_user(email, password)
    if ctx:
        st.session_state.pop('tenant_switcher', None)
        gw.start_session(core_ns(), ctx)
        st.switch_page(PAGES['portal'])
    st.error('อีเมลหรือรหัสผ่านไม่ถูกต้อง')


def page_login() -> None:
    if st.query_params.get('tab') == 'register':
        try:
            import partner_finance as pf
            _qp_type = st.query_params.get('type', '')
            if _qp_type in pf.PARTNER_TYPES:
                st.title(f"ลงทะเบียน: {pf.PARTNER_TYPES[_qp_type]['label']}")
                st.page_link(PAGES['login'], label='← กลับไปหน้าเข้าสู่ระบบ')
                _ctx = pf.render_partner_registration(core_ns(), _qp_type)
                if _ctx:
                    gw.start_session(core_ns(), _ctx)
                    st.switch_page(PAGES['account'])
                return
        except Exception as _pf_err:
            st.error(f'ระบบลงทะเบียนพาร์ทเนอร์ขัดข้องชั่วคราว: {_pf_err}')
            return
    if st.query_params.get('tab') == 'reset':
        gw.render_reset_password_view(core_ns(), st.query_params.get('token', ''))
        return

    if st.session_state.get('ctx'):
        st.switch_page(PAGES['portal'])
    st.title('เข้าสู่ระบบ')
    show_flash()
    names = (['บัญชีทดลอง (คลิกเดียว)'] if DEMO_MODE else []) + ['เข้าสู่ระบบ', 'ลงทะเบียนผู้ป่วยใหม่']
    tabs = st.tabs(names)
    if DEMO_MODE:
        with tabs[0]:
            for email, role, desc in DEMO_ACCOUNTS:
                c1, c2 = st.columns([1, 3])
                if c1.button(role, key='quick_' + email):
                    do_login(email, DEMO_PASSWORD)
                c2.caption(f'{email} · {desc}')
    with tabs[-2]:
        with st.form('login_form'):
            email = st.text_input('อีเมล')
            password = st.text_input('รหัสผ่าน', type='password')
            submitted = st.form_submit_button('เข้าสู่ระบบ', type='primary')
        if submitted:
            do_login(email, password)
        gw.render_forgot_password_box(core_ns())
    with tabs[-1]:
    
        _reg_code = 'patient'
        try:
            import partner_finance as pf
            _reg_opts = {'patient': 'ผู้ป่วยทั่วไป'} | {
                k: v['label'] for k, v in pf.PARTNER_TYPES.items()
            }
            _qp_type = st.query_params.get('type', 'patient')
            if _qp_type not in _reg_opts:
                _qp_type = 'patient'
            _reg_keys = list(_reg_opts.keys())
            _reg_code = st.selectbox(
                'ประเภทบัญชีที่ต้องการลงทะเบียน',
                _reg_keys,
                index=_reg_keys.index(_qp_type),
                format_func=_reg_opts.get,
                key='login_reg_type',
            )
        except Exception as _pf_err:
            print('partner_finance load error:', _pf_err)

        if _reg_code != 'patient':
            try:
                _ctx = pf.render_partner_registration(core_ns(), _reg_code)
                if _ctx:
                    gw.start_session(core_ns(), _ctx)
                    st.switch_page(PAGES['account'])
            except Exception as _pf_err:
                st.error(f'ระบบลงทะเบียนพาร์ทเนอร์ขัดข้องชั่วคราว: {_pf_err}')
            return
        with st.form('register_form'):

            name = st.text_input('ชื่อ นามสกุล', max_chars=120)
            reg_email = st.text_input('อีเมล', key='reg_email', max_chars=200)
            reg_password = st.text_input('รหัสผ่าน (อย่างน้อย 8 ตัว)', type='password', key='reg_pw')
            reg = st.form_submit_button('สมัครสมาชิก')
        if reg:
            ok, msg = register_patient(reg_email, reg_password, name)
            flash(ok, msg)
        st.caption('คลินิก แพทย์อิสระ และร้านยา ต้องสมัครผ่านการตรวจ KYC โดยทีมแพลตฟอร์ม')


# ---------------- เวชระเบียน (ใช้ร่วมกันหลาย portal) ----------------
def emr_registration_form(ctx: dict, patient_id: str, key_prefix: str, default_name: str = '') -> None:
    parts = (default_name or '').split()
    with st.form(f'emr_reg_{key_prefix}_{patient_id}'):
        c1, c2 = st.columns(2)
        given = c1.text_input('ชื่อ', value=parts[0] if parts else '', max_chars=120)
        family = c2.text_input('นามสกุล', value=' '.join(parts[1:]), max_chars=120)
        c3, c4 = st.columns(2)
        gender = c3.selectbox('เพศ', list(OMRS_GENDERS), format_func=OMRS_GENDERS.get)
        birthdate = c4.date_input('วันเกิด', value=date(1990, 1, 1), min_value=date(1900, 1, 1),
                                  max_value=today_th())
        address = st.text_input('ที่อยู่')
        consent = st.checkbox('ผู้ป่วยยินยอมให้เก็บ ใช้ และเปิดเผยข้อมูลสุขภาพแก่แพทย์และสถานพยาบาลผู้ให้การรักษา '
                              'เพื่อการรักษาพยาบาล (ข้อมูลอ่อนไหวตาม PDPA มาตรา 26)')
        submitted = st.form_submit_button('ลงทะเบียนเวชระเบียน', type='primary')
    if submitted:
        ok, msg = emr_save_profile(ctx, patient_id, given, family, gender, birthdate, address, consent)
        flash(ok, msg)


def emr_doctor_panel(ctx: dict, appt: Appointment) -> list[dict]:
    with st.container(border=True):
        st.markdown('**เวชระเบียน OpenMRS**')
        with db_session() as db:
            link = emr_link(db, appt.patient_id)
            patient = db.get(Patient, appt.patient_id)
            patient_name = db.get(User, patient.user_id).full_name
        online, info = omrs_online()
        if not online:
            st.warning(f'ยังเชื่อม OpenMRS ไม่ได้: {info} — ปรึกษาต่อได้ตามปกติ บันทึกจะเข้าคิวส่งภายหลัง')
            return []
        if link is None or not link.openmrs_uuid:
            if link is not None and link.consent_at:
                st.info('ผู้ป่วยกรอกข้อมูลและให้ความยินยอมแล้ว แต่ยังไม่ได้สร้างเวชระเบียน')
                if st.button('สร้างเวชระเบียนใน OpenMRS', key='emr_mk_' + appt.id):
                    patient_uuid, msg = emr_ensure_patient(appt.patient_id)
                    flash(patient_uuid is not None, msg)
            else:
                st.warning('ผู้ป่วยยังไม่มีเวชระเบียนใน OpenMRS กรุณาลงทะเบียนก่อนตรวจ')
                emr_registration_form(ctx, appt.patient_id, 'doc_' + appt.id, patient_name)
            return []
        c1, c2 = st.columns([2, 1])
        c1.caption(f'{patient_name} · เลขเวชระเบียน OpenMRS ID: {link.openmrs_identifier}')
        c2.link_button('เปิดเวชระเบียน (Open EMR)', omrs_chart_url(link.openmrs_uuid), type='primary')
        try:
            allergies = omrs_allergies(link.openmrs_uuid)
            meds = omrs_medications(link.openmrs_uuid)
        except OpenMRSError as exc:
            st.warning(f'อ่านข้อมูลจาก OpenMRS ไม่ได้: {exc}')
            return []
        if allergies:
            st.error('ผู้ป่วยมีประวัติแพ้ ตรวจสอบก่อนสั่งยา')
            st.dataframe(allergies, hide_index=True)
        else:
            st.success('ไม่พบบันทึกการแพ้ใน OpenMRS (ควรถามผู้ป่วยซ้ำก่อนสั่งยา)')
        if meds:
            with st.expander(f'ยาที่มีบันทึกใน OpenMRS ({len(meds)} รายการ)'):
                st.dataframe(meds, hide_index=True)
        st.caption('บันทึกการวินิจฉัยแบบ ICD-10 การแพ้ยา และผลตรวจแบบมีรหัสได้ในหน้า OpenMRS '
                   'ข้อมูลจะกลับมาแสดงที่นี่ภายใน 1 นาที')
        return allergies

def emr_registered(db, patient_id: str) -> bool:
    link = emr_link(db, patient_id)
    return link is not None and bool(link.openmrs_uuid)


def render_omrs_status(key: str) -> bool:
    online, info = omrs_online()
    if online:
        st.success('🟢 ระบบเวชระเบียน (OpenMRS) พร้อมใช้งาน')
        return True
    c1, c2 = st.columns([4, 1])
    c1.warning('🔴 ระบบเวชระเบียน (OpenMRS) ยังไม่พร้อมใช้งาน: ' + info)
    if c2.button('ตรวจสถานะใหม่', key=key + '_omrs_chk'):
        omrs_online.clear()
        omrs_metadata.clear()
        st.rerun()
    return False


def emr_gate(ctx: dict, patient_id: str, key: str, default_name: str = '') -> bool:
    """คืน True เมื่อผู้ป่วยมีเวชระเบียนใน OpenMRS แล้ว ถ้ายังไม่มี จะแสดงขั้นตอนลงทะเบียนแทน"""
    with db_session() as db:
        link = emr_link(db, patient_id)
    if link is not None and link.openmrs_uuid:
        return True
    st.markdown('#### ขั้นตอนที่ 1 · ลงทะเบียนเวชระเบียน (OpenMRS)')
    st.info('ก่อนรับบริการปรึกษาแพทย์ ผู้ป่วยต้องมีเวชระเบียนและให้ความยินยอมในการเก็บข้อมูลสุขภาพ '
            '(พ.ร.บ.คุ้มครองข้อมูลส่วนบุคคล มาตรา 26) ลงทะเบียนครั้งเดียว ใช้ได้กับทุกแพทย์และคลินิกในเครือข่าย')
    online = render_omrs_status(key)
    if link is not None and link.consent_at:
        st.warning(f'บันทึกข้อมูลของ {link.given_name} {link.family_name} และความยินยอมไว้แล้ว '
                   'แต่ยังสร้างเวชระเบียนใน OpenMRS ไม่สำเร็จ')
        if st.button('สร้างเวชระเบียนอีกครั้ง', type='primary', key=key + '_emr_retry', disabled=not online):
            patient_uuid, msg = emr_ensure_patient(patient_id)
            flash(patient_uuid is not None, msg)
        if not online:
            st.caption('เมื่อระบบเวชระเบียนกลับมาใช้งานได้ กดปุ่ม "ตรวจสถานะใหม่" แล้วกด "สร้างเวชระเบียนอีกครั้ง"')
        return False
    if not online:
        st.caption('กรอกข้อมูลและให้ความยินยอมไว้ก่อนได้ ระบบจะสร้างเวชระเบียนเมื่อเชื่อมต่อได้')
    emr_registration_form(ctx, patient_id, key, default_name)
    return False


def emr_patient_tab(ctx: dict, patient_id: str) -> None:
    st.caption('เวชระเบียนหลักเก็บในระบบ OpenMRS ตามมาตรฐาน HL7 FHIR ระบบ Teleseven ดึงข้อมูลมาแสดงให้ดูเท่านั้น')
    if not emr_gate(ctx, patient_id, 'emr_tab', ctx['full_name']):
        return
    with db_session() as db:
        link = emr_link(db, patient_id)
    c = st.columns(3)
    c[0].metric('เลขเวชระเบียน (HN)', link.openmrs_identifier)
    c[1].metric('ชื่อในเวชระเบียน', f'{link.given_name} {link.family_name}')
    c[2].metric('ให้ความยินยอมเมื่อ', fmt_dt(link.consent_at))
    if not render_omrs_status('emr_tab_view'):
        st.caption('ยังจองนัดได้ตามปกติ แต่จะดูประวัติจาก OpenMRS ได้เมื่อระบบกลับมาใช้งาน')
        return
    try:
        encounters = omrs_encounters(link.openmrs_uuid)
        allergies = omrs_allergies(link.openmrs_uuid)
        meds = omrs_medications(link.openmrs_uuid)
    except OpenMRSError as exc:
        st.warning(str(exc))
        return
    st.subheader('ประวัติการเข้ารับบริการ')
    show_table(encounters, 'ยังไม่มีประวัติ')
    st.subheader('ประวัติการแพ้')
    show_table(allergies, 'ไม่มีบันทึกการแพ้')
    st.subheader('รายการยา')
    show_table(meds, 'ไม่มีบันทึกยาใน OpenMRS')


def emr_admin_panel(ctx: dict) -> None:
    if OPENMRS_ENABLED:
        st.caption(f'OpenMRS: {OPENMRS_URL} · บัญชีที่ใช้เชื่อมต่อ: {OPENMRS_USER}')
    else:
        st.caption('OpenMRS ปิดใช้งาน (ตั้ง OPENMRS_ENABLED=1 และ OPENMRS_URL ใน Environment เพื่อเปิด)')
    online, info = omrs_online()
    if online:
        st.success(f'เชื่อมต่อได้ · เข้าสู่ระบบเป็น {info}')
        try:
            meta = omrs_metadata()
            st.dataframe([{'รายการ': k, 'ค่าที่ระบบเลือกใช้': v} for k, v in meta['labels'].items()],
                         hide_index=True)
        except OpenMRSError as exc:
            st.error(f'อ่าน metadata ไม่ครบ: {exc}')
    else:
        st.error(f'เชื่อมต่อไม่ได้: {info}')
    if st.button('ตรวจการเชื่อมต่อใหม่'):
        omrs_online.clear()
        omrs_metadata.clear()
        st.rerun()

    with db_session() as db:
        links = db.execute(select(EmrPatientLink, User.email)
                           .join(Patient, Patient.id == EmrPatientLink.patient_id)
                           .join(User, User.id == Patient.user_id)).all()
        encs = db.execute(select(EmrEncounterLink).order_by(EmrEncounterLink.created_at.desc())).scalars().all()
        logs = db.execute(select(EmrSyncLog).order_by(EmrSyncLog.created_at.desc()).limit(100)).scalars().all()
    pending = sum(1 for lk, _ in links if lk.consent_at and not lk.openmrs_uuid)
    pending += sum(1 for e in encs if e.status != 'SYNCED')

    st.subheader(f'คิวส่งข้อมูลค้าง ({pending})')
    if st.button('ส่งข้อมูลที่ค้างทั้งหมดอีกครั้ง', type='primary', disabled=pending == 0 or not online):
        done, total = emr_retry_all()
        flash(done == total, f'ส่งสำเร็จ {done} จาก {total} รายการ')

    st.subheader('ผู้ป่วยที่ผูกกับ OpenMRS')
    show_table([{'อีเมล': email, 'ชื่อ': f'{lk.given_name} {lk.family_name}',
                 'OpenMRS ID': lk.openmrs_identifier or '(ยังไม่ส่ง)', 'ยินยอมเมื่อ': fmt_dt(lk.consent_at),
                 'ส่งเมื่อ': fmt_dt(lk.synced_at)} for lk, email in links], 'ยังไม่มีผู้ป่วยลงทะเบียน')
    st.subheader('บันทึกการปรึกษาที่ส่งเข้า OpenMRS')
    show_table([{'นัด': e.appointment_id[:8], 'สถานะ': sl(e.status), 'ครั้งที่ส่ง': e.attempts,
                 'Encounter': (e.encounter_uuid or '')[:8], 'ข้อผิดพลาดล่าสุด': (e.last_error or '')[:120]}
                for e in encs], 'ยังไม่มีบันทึก')
    with st.expander('Log การเชื่อมต่อ'):
        show_table([{'เวลา': fmt_dt(lg.created_at), 'การกระทำ': lg.action, 'สำเร็จ': 'ใช่' if lg.ok else 'ไม่',
                     'ข้อความ': (lg.message or '')[:150]} for lg in logs], 'ยังไม่มี log')


# ---------------- ผู้ป่วย ----------------
def patient_portal(ctx: dict) -> None:
    st.title('พื้นที่ผู้ป่วย')
    show_flash()
    st.markdown(da.CSS, unsafe_allow_html=True)
    core = core_ns()
    with db_session() as db:
        patient_id = get_patient(db, ctx['user_id']).id
        scope = da.build_scope(db, core, ctx)
        registered = emr_registered(db, patient_id)
    if registered or not REQUIRE_EMR:
        t_book, t_my, t_rx, t_pay, t_emr = st.tabs(['จองนัดแพทย์', 'นัดหมายของฉัน', 'ใบสั่งยาและออเดอร์ยา',
                                                    'ประวัติการชำระเงิน', 'เวชระเบียน (OpenMRS)'])
    else:
        st.warning('เริ่มต้นใช้งาน: กรุณาลงทะเบียนเวชระเบียนที่แท็บ "ขั้นที่ 1" ก่อน จึงจะจองนัดแพทย์ได้')
        t_emr, t_book, t_my, t_rx, t_pay = st.tabs(['ขั้นที่ 1 · ลงทะเบียนเวชระเบียน', 'ขั้นที่ 2 · จองนัดแพทย์ 🔒',
                                                    'นัดหมายของฉัน', 'ใบสั่งยาและออเดอร์ยา', 'ประวัติการชำระเงิน'])
    with t_emr:
        emr_patient_tab(ctx, patient_id)
    with t_book:
        da.render_booking(core, ctx, scope, 'bk_portal')
    with t_my:
        da.render_my_appointments(core, ctx, scope, 'my_portal')
    with t_rx:
        patient_orders(ctx, patient_id)
    with t_pay:
        patient_payments(patient_id)

def patient_orders(ctx: dict, patient_id: str) -> None:
    with db_session() as db:
        rows = db.execute(
            select(RxOrder, Prescription.rx_number, Pharmacy.name)
            .join(Prescription, Prescription.id == RxOrder.prescription_id)
            .outerjoin(Pharmacy, Pharmacy.id == RxOrder.pharmacy_id)
            .where(RxOrder.patient_id == patient_id)
            .order_by(RxOrder.created_at.desc())
        ).all()
        items = {o.id: rx_items(db, o.prescription_id) for o, _, _ in rows}
    if not rows:
        st.info('ยังไม่มีใบสั่งยา')
        return
    for order, rx_no, ph_name in rows:
        with st.container(border=True):
            c1, c2 = st.columns([3, 1])
            c1.markdown(f'**{rx_no}** · ร้านยา: {ph_name or "-"} · {SOURCE_LABEL.get(order.source or "", "-")}')
            c1.dataframe(items[order.id], hide_index=True)
            c1.caption(f'ค่ายา {baht(order.drug_amount)} + ค่าส่ง {baht(order.delivery_fee)} = '
                       f'{baht(order.drug_amount + order.delivery_fee)} · สถานะ: **{sl(order.status)}**')
            if order.reject_reason:
                c1.caption('เหตุผลที่ร้านปฏิเสธ: ' + order.reject_reason)
            if order.status == 'AWAITING_PAYMENT':
                if c2.button('ชำระค่ายา (จำลอง)', key='payrx_' + order.id, type='primary'):
                    with db_session() as db:
                        ok, msg = pay_rx_order(db, ctx, order.id)
                    flash(ok, msg)
            with st.expander('ทำไมระบบเลือกร้านนี้'):
                show_routing(json.loads(order.routing_json or '{}'))


def patient_payments(patient_id: str) -> None:
    with db_session() as db:
        rows = db.execute(select(Payment).where(Payment.patient_id == patient_id)
                          .order_by(Payment.created_at.desc())).scalars().all()
    show_table([{'เวลา': fmt_dt(p.paid_at), 'ประเภท': 'ค่าปรึกษา' if p.kind == 'CONSULT' else 'ค่ายา',
                 'ยอด': p.gross_amount, 'อ้างอิง': p.gateway_ref, 'สถานะ': sl(p.status)} for p in rows],
               'ยังไม่มีการชำระเงิน')


# ---------------- แพทย์ ----------------
def doctor_portal(ctx: dict) -> None:
    st.title('พื้นที่แพทย์')
    st.caption(f'{ctx["tenant_name"]} · {ROLE_LABEL.get(ctx["role"])}')
    show_flash()
    with db_session() as db:
        tenant = db.get(Tenant, ctx['tenant_id'])
        provider = db.execute(select(Provider).where(Provider.user_id == ctx['user_id'])).scalar_one_or_none()
    if tenant.status != 'ACTIVE':
        st.warning(f'บัญชีนี้สถานะ "{sl(tenant.status)}" — ต้องรอแพลตฟอร์มอนุมัติเอกสาร KYC ก่อนจึงจะเปิดรับนัดได้')
        return
    if provider is None:
        st.info('บัญชีนี้ยังไม่ผูกกับโปรไฟล์แพทย์')
        return
    st.page_link(PAGES['appointments'], label='เปิดตารางนัดหมาย (เช็กอิน · ตารางรายวัน/สัปดาห์ · ตั้งเวลาทำงาน)',
                 icon='📅')
    t1, t2 = st.tabs(['ห้องตรวจและการรักษา', 'รายได้และขอโอน'])
    with t1:
        doctor_appointments(ctx, provider, tenant)
    with t2:
        if has_perm(ctx, 'doctor.earnings'):
            wallet_panel(ctx, 'PROVIDER', provider.id, tenant.id, allow_payout=has_perm(ctx, 'doctor.payout'))
        else:
            st.info('บทบาท "แพทย์ในคลินิก": ระบบคำนวณส่วนแบ่งให้ทุกนัด แต่การโอนเงินจัดการผ่านคลินิก '
                    '(สลับไปบัญชีแพทย์อิสระที่ sidebar เพื่อดูกระเป๋าเงินและขอโอนเอง)')


def doctor_appointments(ctx: dict, provider: Provider, tenant: Tenant) -> None:
    with db_session() as db:
        rows = db.execute(
            select(Appointment, User.full_name)
            .join(Patient, Patient.id == Appointment.patient_id)
            .join(User, User.id == Patient.user_id)
            .where(Appointment.provider_id == provider.id, Appointment.tenant_id == tenant.id)
            .order_by(Appointment.starts_at)
        ).all()
        drugs = db.execute(select(DrugCatalog).order_by(DrugCatalog.name_th)).scalars().all()
    if not rows:
        st.info('ยังไม่มีนัดในเทนแนนต์นี้ ให้ผู้ป่วยจองนัดก่อน')
        return
    st.dataframe([{'เวลา': fmt_dt(a.starts_at), 'ผู้ป่วย': name, 'ช่องทาง': MODE_LABEL.get(a.consult_mode),
                   'อาการ': a.symptoms, 'สถานะ': sl(a.status)} for a, name in rows], hide_index=True)

    open_appts = [(a, n) for a, n in rows if a.status == 'CONFIRMED']
    st.subheader('ห้องตรวจ · ปิดการปรึกษาและสั่งยา')
    if not open_appts:
        st.success('ไม่มีนัดค้างตรวจ')
        return
    labels = {a.id: f'{fmt_dt(a.starts_at)} · {n}' for a, n in open_appts}
    appt_id = st.selectbox('เลือกนัด', list(labels), format_func=labels.get)
    appt = next(a for a, _ in open_appts if a.id == appt_id)
    st.info(f'อาการที่ผู้ป่วยแจ้ง: {appt.symptoms or "-"}')
    vc.entry_button(core_ns(), appt.id, appt.starts_at, appt.consult_mode, 'vc_doc_' + appt.id,
                    '🎥 เปิดห้องตรวจออนไลน์')

    allergies = emr_doctor_panel(ctx, appt)

    diagnosis = st.text_input('การวินิจฉัย / Assessment', key='dx_' + appt_id)
    drug_map = {d.id: d for d in drugs}
    chosen = st.multiselect(
        'สั่งยา (ไม่เลือก = ไม่สั่งยา)', list(drug_map), key='drugs_' + appt_id,
        format_func=lambda i: f'{drug_map[i].name_th} {drug_map[i].strength}'
                              + (' [ยาควบคุม]' if drug_map[i].is_controlled else ''))
    items = []
    for did in chosen:
        c1, c2 = st.columns([1, 3])
        qty = c1.number_input('จำนวน ' + drug_map[did].name_th, min_value=1, max_value=100, value=10,
                              key=f'qty_{appt_id}_{did}')
        dosage = c2.text_input('วิธีใช้', value='ครั้งละ 1 เม็ด วันละ 3 ครั้ง หลังอาหาร',
                               key=f'dose_{appt_id}_{did}', max_chars=250)
        items.append((did, int(qty), dosage))

    ack = True
    if allergies and items:
        ack = st.checkbox('ข้าพเจ้าตรวจสอบประวัติแพ้ยาของผู้ป่วยแล้ว และยืนยันการสั่งยานี้', key='ack_' + appt_id)
    if st.button('ปิดการปรึกษาและส่งใบสั่งยา', type='primary', disabled=not ack):
        with db_session() as db:
            ok, msg = complete_consultation(db, ctx, appt_id, diagnosis, items)
        if ok:
            _, emr_msg = emr_push_encounter(appt_id)
            msg = f'{msg} · OpenMRS: {emr_msg}'
            vc.close_for_appointment(core_ns(), ctx, appt_id)
        flash(ok, msg)

# ---------------- คลินิก ----------------
def clinic_portal(ctx: dict) -> None:
    st.title('พื้นที่คลินิก')
    st.caption(ctx['tenant_name'])
    show_flash()
    st.page_link(PAGES['appointments'], label='เปิดตารางนัดหมายของคลินิก', icon='📅')
    tid = ctx['tenant_id']
    t1, t2, t3, t4, t5 = st.tabs(['ภาพรวมและกระเป๋าเงิน', 'นัดหมาย', 'แพทย์และส่วนแบ่ง', 'การจัดยา', 'ธุรกรรม'])

    with db_session() as db:
        tenant = db.get(Tenant, tid)
        n_appt = db.execute(select(func.count()).select_from(Appointment)
                            .where(Appointment.tenant_id == tid)).scalar_one()
        gross, pfee, doc_amt, clinic_amt = db.execute(
            select(func.coalesce(func.sum(Payment.gross_amount), 0.0),
                   func.coalesce(func.sum(Payment.platform_fee), 0.0),
                   func.coalesce(func.sum(Payment.doctor_amount), 0.0),
                   func.coalesce(func.sum(Payment.clinic_amount), 0.0))
            .where(Payment.tenant_id == tid, Payment.kind == 'CONSULT', Payment.status == 'PAID')).one()

    with t1:
        c = st.columns(4)
        c[0].metric('นัดหมายทั้งหมด', n_appt)
        c[1].metric('รายรับค่าปรึกษา', baht(gross))
        c[2].metric('ส่วนแบ่งแพทย์', baht(doc_amt))
        c[3].metric('ค่าธรรมเนียมแพลตฟอร์ม', baht(pfee))
        st.subheader(f'กระเป๋าเงินคลินิก (ส่วนแบ่งคลินิกสะสม {baht(clinic_amt)})')
        wallet_panel(ctx, 'TENANT', tid, tid, allow_payout=has_perm(ctx, 'clinic.payout'))

    with t2:
        with db_session() as db:
            rows = db.execute(
                select(Appointment, User.full_name)
                .join(Provider, Provider.id == Appointment.provider_id)
                .join(User, User.id == Provider.user_id)
                .where(Appointment.tenant_id == tid).order_by(Appointment.starts_at.desc())).all()
        show_table([{'เวลา': fmt_dt(a.starts_at), 'แพทย์': d, 'ราคา': a.price, 'สถานะ': sl(a.status)}
                    for a, d in rows], 'ยังไม่มีนัดหมาย')

    with t3:
        with db_session() as db:
            docs = db.execute(
                select(ProviderTenant, User.full_name)
                .join(Provider, Provider.id == ProviderTenant.provider_id)
                .join(User, User.id == Provider.user_id)
                .where(ProviderTenant.tenant_id == tid)).all()
        st.caption(f'แพลตฟอร์มหัก {tenant.share_pct:.0f}% จากค่าปรึกษา ส่วนที่เหลือแบ่งระหว่างแพทย์กับคลินิกตามที่ตั้งไว้')
        for pt, name in docs:
            with st.form('pt_' + pt.id):
                st.markdown(f'**{name}**')
                c1, c2 = st.columns(2)
                price = c1.number_input('ค่าปรึกษา (บาท)', min_value=0.0, value=float(pt.price), step=50.0,
                                        key='price_' + pt.id)
                share = c2.number_input('ส่วนแบ่งแพทย์ (%)', min_value=0.0, max_value=100.0,
                                        value=float(pt.fee_share_pct), step=5.0, key='share_' + pt.id)
                preview = calculate_split(gross_amount=price, platform_pct=tenant.share_pct, doctor_share_pct=share)
                st.caption(f'ตัวอย่างต่อ 1 นัด: แพลตฟอร์ม {baht(preview["platform_fee"])} · '
                           f'แพทย์ {baht(preview["doctor_amount"])} · คลินิก {baht(preview["clinic_amount"])}')
                saved = st.form_submit_button('บันทึก')
            if saved:
                with db_session() as db:
                    ok, msg = update_provider_terms(db, ctx, pt.id, price, share)
                flash(ok, msg)

    with t4:
        modes = list(FULFILL_LABEL)
        current = tenant.fulfillment_mode or 'NETWORK'
        mode = st.radio('โหมดการจัดยา', modes, index=modes.index(current), format_func=FULFILL_LABEL.get)
        if st.button('บันทึกโหมดการจัดยา', type='primary', disabled=mode == current):
            with db_session() as db:
                ok, msg = update_fulfillment_mode(db, ctx, tid, mode)
            flash(ok, msg)
        with db_session() as db:
            own = db.execute(select(Pharmacy).join(Tenant, Tenant.id == Pharmacy.tenant_id)
                             .where(Tenant.parent_tenant_id == tid)).scalars().all()
            network = db.execute(select(Pharmacy, ZonePharmacy.priority, ServiceZone.name)
                                 .join(ZonePharmacy, ZonePharmacy.pharmacy_id == Pharmacy.id)
                                 .join(ServiceZone, ServiceZone.id == ZonePharmacy.zone_id)).all()
        st.caption('ร้านยาในเครือ (ได้มาร์จิ้นยา 100% ไม่ถูกหักคอมมิชชัน)')
        show_table([{'ร้าน': p.name, 'จ่ายยาควบคุมได้': 'ได้' if p.can_controlled else 'ไม่ได้'} for p in own],
                   'ยังไม่มีร้านในเครือ')
        st.caption(f'ร้านยาเครือข่ายในโซน (แพลตฟอร์มหักคอมมิชชัน {PHARMACY_COMMISSION_PCT:.0f}% ของค่ายา)')
        show_table([{'ร้าน': p.name, 'โซน': z, 'priority': pr,
                     'จ่ายยาควบคุมได้': 'ได้' if p.can_controlled else 'ไม่ได้'} for p, pr, z in network],
                   'ยังไม่มีร้านในโซน')

    with t5:
        with db_session() as db:
            pays = db.execute(select(Payment).where(Payment.tenant_id == tid)
                              .order_by(Payment.created_at.desc())).scalars().all()
        show_table([{'เวลา': fmt_dt(p.paid_at), 'ประเภท': p.kind, 'ยอด': p.gross_amount,
                     'แพลตฟอร์ม': p.platform_fee, 'แพทย์': p.doctor_amount, 'คลินิก': p.clinic_amount,
                     'ร้านยา': p.pharmacy_amount, 'ค่าส่ง': p.delivery_fee, 'สถานะ': sl(p.status)}
                    for p in pays], 'ยังไม่มีธุรกรรม')


# ---------------- ร้านยา ----------------
PHARMACY_ACTIONS = {
    'PAID': [('ACCEPT', 'ตรวจใบสั่งยาแล้ว รับออเดอร์'), ('REJECT', 'ปฏิเสธ')],
    'ACCEPTED': [('SHIP', 'จัดส่งแล้ว')],
    'SHIPPED': [('DELIVER', 'ผู้ป่วยได้รับยาแล้ว')],
}


def pharmacy_portal(ctx: dict) -> None:
    st.title('พื้นที่ร้านยา')
    show_flash()
    with db_session() as db:
        ph = db.execute(select(Pharmacy).where(Pharmacy.tenant_id == ctx['tenant_id'])).scalar_one_or_none()
    if ph is None:
        st.info('ยังไม่ได้ผูกร้านยากับเทนแนนต์นี้')
        return
    st.caption(f'{ph.name} · เปิด {ph.open_time}–{ph.close_time} · '
               f'จ่ายยาควบคุมพิเศษ: {"ได้" if ph.can_controlled else "ไม่ได้"}')
    t1, t2, t3 = st.tabs(['ออเดอร์เข้า', 'สต็อกยา', 'รายได้และขอโอน'])

    with t1:
        with db_session() as db:
            rows = db.execute(
                select(RxOrder, Prescription.rx_number, Prescription.diagnosis, User.full_name)
                .join(Prescription, Prescription.id == RxOrder.prescription_id)
                .join(Patient, Patient.id == RxOrder.patient_id)
                .join(User, User.id == Patient.user_id)
                .where(RxOrder.pharmacy_id == ph.id)
                .order_by(RxOrder.created_at.desc())).all()
            items = {o.id: rx_items(db, o.prescription_id) for o, _, _, _ in rows}
        if not rows:
            st.info('ยังไม่มีออเดอร์')
        for order, rx_no, dx, patient_name in rows:
            with st.container(border=True):
                st.markdown(f'**{rx_no}** · ผู้ป่วย {patient_name} · วินิจฉัย: {dx or "-"} · '
                            f'สถานะ **{sl(order.status)}**')
                st.dataframe(items[order.id], hide_index=True)
                st.caption(f'ค่ายา {baht(order.drug_amount)} · ค่าส่ง {baht(order.delivery_fee)} · '
                           f'ร้านได้สุทธิ {baht(order.pharmacy_net)} · {SOURCE_LABEL.get(order.source or "", "-")}')
                if order.status == 'PAID' and order.sla_deadline:
                    remaining = int((order.sla_deadline - utc_now()).total_seconds() // 60)
                    if remaining >= 0:
                        st.warning(f'ต้องรับออเดอร์ภายใน {remaining} นาที')
                    else:
                        st.error(f'เกิน SLA แล้ว {-remaining} นาที')
                if order.status == 'AWAITING_PAYMENT':
                    st.caption('รอผู้ป่วยชำระค่ายา')
                actions = PHARMACY_ACTIONS.get(order.status, [])
                if actions:
                    reason = ''
                    if order.status == 'PAID':
                        reason = st.text_input('เหตุผล (กรณีปฏิเสธ)', key='reason_' + order.id)
                    cols = st.columns(len(actions))
                    for col, (action, label) in zip(cols, actions):
                        if col.button(label, key=f'{action}_{order.id}',
                                      type='primary' if action != 'REJECT' else 'secondary'):
                            with db_session() as db:
                                ok, msg = pharmacy_action(db, ctx, order.id, action, reason)
                            flash(ok, msg)

    with t2:
        with db_session() as db:
            inv = db.execute(select(PharmacyInventory, DrugCatalog)
                             .join(DrugCatalog, DrugCatalog.id == PharmacyInventory.drug_id)
                             .where(PharmacyInventory.pharmacy_id == ph.id)).all()
        show_table([{'ยา': f'{d.name_th} {d.strength}', 'ยาควบคุม': 'ใช่' if d.is_controlled else '',
                     'คงเหลือ': i.qty_on_hand, 'ราคา/หน่วย': i.price} for i, d in inv], 'ยังไม่มีสต็อก')

    with t3:
        wallet_panel(ctx, 'PHARMACY', ph.id, ph.tenant_id, allow_payout=has_perm(ctx, 'pharmacy.payout'))


# ---------------- แพลตฟอร์ม ----------------
def party_name(db, wallet: Wallet) -> str:
    if wallet.party_type == 'PROVIDER':
        provider = db.get(Provider, wallet.party_id)
        user = db.get(User, provider.user_id) if provider else None
        return 'แพทย์: ' + (user.full_name if user else '-')
    if wallet.party_type == 'PHARMACY':
        ph = db.get(Pharmacy, wallet.party_id)
        return 'ร้านยา: ' + (ph.name if ph else '-')
    tenant = db.get(Tenant, wallet.party_id)
    return 'คลินิก: ' + (tenant.name if tenant else '-')


def admin_portal(ctx: dict) -> None:
    st.title('หลังบ้านแพลตฟอร์ม')
    show_flash()

    t1, t2, t3, t4, t5, t6, t7, t8, t9, t10, t11 = st.tabs(['ภาพรวม', 'เทนแนนต์และ KYC', 'การเงินและปิดยอด',
                                                            'คำขอโอนเงิน', 'Audit log', 'OpenMRS',
                                                            'ใบสมัครพาร์ทเนอร์', 'เครื่องมือจำลอง',
                                                            'บัญชีและการเงินพาร์ทเนอร์', 'ทะเบียนผู้ใช้ (PDPA)',
                                                            'ตรวจสอบที่ตั้งพาร์ทเนอร์'])
    with t1:
        with db_session() as db:
            gmv, revenue, tax = db.execute(
                select(func.coalesce(func.sum(Payment.gross_amount), 0.0),
                       func.coalesce(func.sum(Payment.platform_fee), 0.0),
                       func.coalesce(func.sum(Payment.tax_withheld), 0.0)).where(Payment.status == 'PAID')).one()
            pending, available, on_hold = db.execute(
                select(func.coalesce(func.sum(Wallet.pending), 0.0), func.coalesce(func.sum(Wallet.available), 0.0),
                       func.coalesce(func.sum(Wallet.on_hold), 0.0))).one()
            by_type = db.execute(select(Tenant.type, Tenant.status, func.count())
                                 .group_by(Tenant.type, Tenant.status)).all()
        c = st.columns(3)
        c[0].metric('GMV (ยอดชำระรวม)', baht(gmv))
        c[1].metric('รายได้แพลตฟอร์ม', baht(revenue))
        c[2].metric('ภาษีหัก ณ ที่จ่ายที่ถือไว้', baht(tax))
        c = st.columns(3)
        c[0].metric('ยอด Pending ทุกกระเป๋า', baht(pending))
        c[1].metric('ยอด Available ทุกกระเป๋า', baht(available))
        c[2].metric('ยอด On hold ทุกกระเป๋า', baht(on_hold))
        st.dataframe([{'ประเภท': TENANT_TYPE_LABEL.get(t, t), 'สถานะ': sl(s), 'จำนวน': n} for t, s, n in by_type],
                     hide_index=True)

    with t2:
        with db_session() as db:
            subs = db.execute(select(KycSubmission, Tenant.name, Tenant.type)
                              .join(Tenant, Tenant.id == KycSubmission.tenant_id)
                              .order_by(KycSubmission.created_at.desc())).all()
            tenants = db.execute(select(Tenant).order_by(Tenant.type, Tenant.name)).scalars().all()
        pending_subs = [(s, n, t) for s, n, t in subs if s.status == 'PENDING_REVIEW']
        st.subheader(f'คิวตรวจเอกสาร KYC ({len(pending_subs)})')
        if not pending_subs:
            st.success('ไม่มีคำขอค้างตรวจ')
        for sub, name, ttype in pending_subs:
            with st.container(border=True):
                st.markdown(f'**{name}** ({TENANT_TYPE_LABEL.get(ttype, ttype)}) · ส่งเมื่อ {fmt_dt(sub.created_at)}')
                for doc in json.loads(sub.documents or '[]'):
                    st.write('- ' + doc)
                note = st.text_input('หมายเหตุผู้ตรวจ', key='kyc_note_' + sub.id)
                c1, c2 = st.columns(2)
                approve = c1.button('อนุมัติ', key='kyc_ok_' + sub.id, type='primary')
                reject = c2.button('ปฏิเสธ', key='kyc_no_' + sub.id)
                if approve or reject:
                    with db_session() as db:
                        ok, msg = review_kyc(db, ctx, sub.id, approve, note)
                    flash(ok, msg)
        st.subheader('เทนแนนต์ทั้งหมด')
        st.dataframe([{'ชื่อ': t.name, 'ประเภท': TENANT_TYPE_LABEL.get(t.type, t.type), 'สถานะ': sl(t.status),
                       'แพ็กเกจ': t.plan_code or '-', 'ค่าธรรมเนียม %': t.share_pct,
                       'โหมดจัดยา': t.fulfillment_mode} for t in tenants], hide_index=True)

    with t3:
        st.caption(f'ระบบจริงจะปลดเงินอัตโนมัติด้วย cron ทุกวัน หลังครบ T+{SETTLE_DAYS} — '
                   'โหมดทดสอบนี้ปลดยอด Pending ทั้งหมดทันทีเมื่อกดปุ่ม')
        if st.button('รันปิดยอด (Pending → Available)', type='primary'):
            with db_session() as db:
                ok, msg = run_settlement(db, ctx)
            flash(ok, msg)
        with db_session() as db:
            wallets = db.execute(select(Wallet)).scalars().all()
            wallet_rows = [{'เจ้าของ': party_name(db, w), 'Pending': w.pending, 'Available': w.available,
                            'On hold': w.on_hold, 'ภาษีที่หัก': w.withheld} for w in wallets]
            pays = db.execute(select(Payment).order_by(Payment.created_at.desc()).limit(200)).scalars().all()
            tenant_names = dict(db.execute(select(Tenant.id, Tenant.name)).all())
        st.subheader('กระเป๋าเงินทั้งหมด')
        show_table(wallet_rows, 'ยังไม่มีกระเป๋าเงิน')
        st.subheader('ธุรกรรมล่าสุด')
        show_table([{'เวลา': fmt_dt(p.paid_at), 'ประเภท': p.kind, 'เทนแนนต์': tenant_names.get(p.tenant_id),
                     'ยอด': p.gross_amount, 'แพลตฟอร์ม': p.platform_fee, 'แพทย์': p.doctor_amount,
                     'คลินิก': p.clinic_amount, 'ร้านยา': p.pharmacy_amount, 'ค่าส่ง': p.delivery_fee,
                     'ภาษี': p.tax_withheld, 'สถานะ': sl(p.status)} for p in pays], 'ยังไม่มีธุรกรรม')

    with t4:
        with db_session() as db:
            rows = db.execute(select(Payout, Wallet).join(Wallet, Wallet.id == Payout.wallet_id)
                              .order_by(Payout.created_at.desc())).all()
            names = {p.id: party_name(db, w) for p, w in rows}
        requested = [p for p, _ in rows if p.status == 'REQUESTED']
        if not requested:
            st.success('ไม่มีคำขอโอนค้าง')
        for payout in requested:
            with st.container(border=True):
                st.markdown(f'**{names[payout.id]}** ขอโอน **{baht(payout.amount)}** · {fmt_dt(payout.created_at)}')
                c1, c2 = st.columns(2)
                approve = c1.button('อนุมัติและโอน (จำลอง)', key='po_ok_' + payout.id, type='primary')
                reject = c2.button('ปฏิเสธ', key='po_no_' + payout.id)
                if approve or reject:
                    with db_session() as db:
                        ok, msg = review_payout(db, ctx, payout.id, approve)
                    flash(ok, msg)
        if rows:
            st.subheader('ประวัติทั้งหมด')
            st.dataframe([{'ผู้ขอ': names[p.id], 'จำนวน': p.amount, 'สถานะ': sl(p.status),
                           'ขอเมื่อ': fmt_dt(p.created_at), 'โอนเมื่อ': fmt_dt(p.paid_at)} for p, _ in rows],
                         hide_index=True)

    with t5:
        with db_session() as db:
            logs = db.execute(select(AuditLog, User.email).outerjoin(User, User.id == AuditLog.actor_id)
                              .order_by(AuditLog.created_at.desc()).limit(200)).all()
        show_table([{'เวลา': fmt_dt(a.created_at), 'ผู้กระทำ': email or 'ระบบ', 'การกระทำ': a.action,
                     'ประเภทข้อมูล': a.entity_type, 'รหัส': (a.entity_id or '')[:8],
                     'รายละเอียด': (a.detail or '')[:120]} for a, email in logs], 'ยังไม่มี log')

    with t6:
        emr_admin_panel(ctx)

    with t7:
        render_tools()

    with t9:
        pf.render_finance_admin(core_ns(), ctx)
    with t10:
        ud.render_directory(core_ns(), ctx)
    with t11:
        pl.render_admin(core_ns(), ctx)

        st.divider()
        gw.render_admin_password_reset(core_ns(), ctx)
# ---------------- เครื่องมือจำลอง ----------------
def render_tools() -> None:
    st.subheader('เครื่องมือจำลอง (สำหรับผู้ดูแลแพลตฟอร์ม)')
    st.caption('ทดลองตรรกะหลักของระบบได้โดยไม่ต้องเข้าสู่ระบบ และไม่บันทึกข้อมูล')

    st.subheader('1) Split Engine · เครื่องคิดเลขแบ่งเงิน')
    c1, c2, c3 = st.columns(3)
    consult = c1.number_input('ค่าปรึกษา (บาท)', 0.0, 100000.0, 800.0, 50.0)
    discount = c1.number_input('ส่วนลด (บาท)', 0.0, 100000.0, 0.0, 10.0)
    drug = c2.number_input('ค่ายา (บาท)', 0.0, 100000.0, 0.0, 10.0)
    delivery = c2.number_input('ค่าส่ง (บาท)', 0.0, 1000.0, 0.0, 5.0)
    platform_pct = c3.slider('ค่าธรรมเนียมแพลตฟอร์ม %', 0, 40, 20)
    doctor_share = c3.slider('ส่วนแบ่งแพทย์ในกองค่าปรึกษา %', 0, 100, 100)
    commission = c3.slider('คอมมิชชันค่ายา %', 0, 20, int(PHARMACY_COMMISSION_PCT))
    try:
        split = calculate_split(gross_amount=consult + drug + delivery, discount=discount, drug_amount=drug,
                                delivery_fee=delivery, platform_pct=platform_pct, doctor_share_pct=doctor_share,
                                pharmacy_commission_pct=commission)
        st.dataframe(split_table(split), hide_index=True)
        st.success(f'ตรวจสมดุลผ่าน: แพลตฟอร์ม {baht(split["platform_total"])} + ผู้รับเงิน '
                   f'{baht(split["payable_total"])} = {baht(split["net_amount"])}')
    except ValueError as exc:
        st.error(str(exc))

    st.divider()
    st.subheader('2) Fulfillment Router · จำลองการเลือกร้านยา')
    with db_session() as db:
        tenants = db.execute(select(Tenant).where(Tenant.type.in_(['CLINIC', 'SOLO_DOCTOR']),
                                                  Tenant.status == 'ACTIVE')).scalars().all()
        drugs = db.execute(select(DrugCatalog).order_by(DrugCatalog.name_th)).scalars().all()
    if not tenants or not drugs:
        st.info('ยังไม่มีข้อมูลผู้สั่งยาหรือรายการยา')
        return
    tmap = {t.id: t for t in tenants}
    dmap = {d.id: d for d in drugs}
    c1, c2 = st.columns(2)
    tid = c1.selectbox('ผู้สั่งยา', list(tmap), format_func=lambda i: tmap[i].name)
    modes = list(FULFILL_LABEL)
    mode = c1.radio('โหมด', modes, index=modes.index(tmap[tid].fulfillment_mode or 'NETWORK'), horizontal=True)
    lat = c2.number_input('ละติจูดผู้ป่วย', value=13.765, format='%.4f')
    lng = c2.number_input('ลองจิจูดผู้ป่วย', value=100.643, format='%.4f')
    chosen = st.multiselect('ยาที่สั่ง (จำนวน 10 หน่วยต่อรายการ)', list(dmap),
                            default=[d.id for d in drugs if d.sku == 'PARA500'],
                            format_func=lambda i: dmap[i].name_th + (' [ยาควบคุม]' if dmap[i].is_controlled else ''))
    if st.button('จำลองการเลือกร้านยา', type='primary', disabled=not chosen):
        with db_session() as db:
            result = route_rx(db, db.get(Tenant, tid), lat, lng, [(d, 10) for d in chosen], mode)
        show_routing(result)
        st.caption('สูตรคะแนน: ระยะทาง 40% · สต็อกพร้อม 30% · priority 20% · ประวัติ SLA 10%')

def page_portal() -> None:
    ctx = require_login()
    if not ctx:
        return
    renderers = {'PATIENT': patient_portal, 'DOCTOR': doctor_portal, 'CLINIC': clinic_portal,
                 'PHARMACY': pharmacy_portal, 'PLATFORM': admin_portal,
                 'PARTNER': lambda c: pf.render_partner_account(core_ns(), c)}
    renderer = renderers.get(ROLE_PORTAL.get(ctx['role']))
    if renderer is None:
        st.error('บทบาทนี้ยังไม่มีพื้นที่ทำงาน')
        return
    renderer(ctx)


def page_account() -> None:
    ctx = require_login()
    if ctx:
        pf.render_partner_account(core_ns(), ctx)

def page_backoffice() -> None:
    ctx = require_login()
    if not ctx:
        return
    if ctx['role'] != 'SUPER_ADMIN':
        st.error('หน้านี้สำหรับผู้ดูแลแพลตฟอร์มและฝ่ายบัญชีเท่านั้น')
        return
    acc.render_backoffice(core_ns(), ctx)

def page_location() -> None:
    ctx = require_login()
    if ctx:
        pl.render_partner_page(core_ns(), ctx)

def page_partner_map() -> None:
    pl.render_public_map(core_ns())


def page_directory() -> None:
    ctx = require_login()
    if ctx:
        ud.render_page(core_ns(), ctx)


def page_vdo() -> None:
    vc.render_page(core_ns())

def page_appointments() -> None:
    if not st.session_state.get('ctx') and st.query_params.get('payment') == 'success':
        sid = st.query_params.get('session_id')
        if sid:
            try:
                from stripe_payment import verify_checkout_session
                res = verify_checkout_session(sid)
                uid = (res.get('metadata') or {}).get('patient_user_id')
                if uid:
                    with db_session() as db:
                        st.session_state['ctx'] = build_ctx(db, str(uid))
            except Exception:
                pass
    if not require_login():
        return
    da.render(core_ns())



# =============================================================================
# 14. Entry point
# =============================================================================
# ---------- เข้าสู่ระบบอัตโนมัติจากหน้าเว็บ www.teleseven.org (SSO) ----------
SSO_SECRET = os.getenv('SSO_SECRET', '')


@st.cache_resource
def _sso_used_nonces() -> dict:
    return {}


def verify_sso_token(token: str) -> str | None:
    if not SSO_SECRET or not token or '.' not in token:
        return None
    body, sig = token.rsplit('.', 1)
    expect = base64.urlsafe_b64encode(
        hmac.new(SSO_SECRET.encode(), body.encode(), hashlib.sha256).digest()).decode().rstrip('=')
    if not hmac.compare_digest(sig, expect):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(body + '=' * (-len(body) % 4)))
        uid, exp, nonce = str(data['uid']), int(data['exp']), str(data['n'])
    except (ValueError, KeyError, TypeError):
        return None
    now = int(datetime.now(timezone.utc).timestamp())
    if exp < now:
        return None
    used = _sso_used_nonces()
    for k in [k for k, v in used.items() if v < now]:
        used.pop(k, None)
    if nonce in used:
        return None
    used[nonce] = exp
    return uid


def handle_sso_login() -> None:
    """รับการเข้าสู่ระบบจากหน้า Landing (www.teleseven.org) แล้วจำไว้ 7 วัน"""
    token = st.query_params.get('sso')
    if not token:
        return
    try:
        del st.query_params['sso']
    except KeyError:
        pass
    uid = verify_sso_token(token)
    ctx = None
    if uid:
        with db_session() as db:
            user = db.get(User, uid)
            if user is not None and user.status == 'ACTIVE':
                ctx = build_ctx(db, uid)
                if ctx:
                    audit(db, uid, ctx['tenant_id'], 'LOGIN_SSO', 'user', uid)
    if ctx:
        gw.start_session(core_ns(), ctx)
    else:
        st.session_state['_flash'] = (False, 'ลิงก์เข้าสู่ระบบหมดอายุหรือไม่ถูกต้อง กรุณาเข้าสู่ระบบอีกครั้ง')


def _on_switch() -> None:
    key = st.session_state['tenant_switcher']
    with db_session() as db:
        st.session_state['ctx'] = build_ctx(db, st.session_state['ctx']['user_id'], key)

SIDEBAR_OPEN_CSS = ('<style>section[data-testid="stSidebar"]{display:block !important;transform:none !important;'
                    'margin-left:0 !important;visibility:visible !important;width:280px !important;'
                    'min-width:280px !important;max-width:280px !important}</style>')


def _toggle_sidebar() -> None:
    st.session_state['t7_sidebar_open'] = not st.session_state.get('t7_sidebar_open', True)


def render_sidebar_area(ctx: dict) -> None:
    """แสดง sidebar พร้อมปุ่มซ่อน หรือแสดงปุ่ม ☰ เมนู เมื่อซ่อนอยู่"""
    if st.session_state.get('t7_sidebar_open', True):
        st.markdown(SIDEBAR_OPEN_CSS, unsafe_allow_html=True)
        render_sidebar(ctx)
    else:
        with st.container(key='t7_sbopen'):
            st.button('☰ เมนู', key='t7_sb_open_btn', on_click=_toggle_sidebar, help='แสดงเมนูด้านข้าง')

def render_sidebar(ctx: dict) -> None:
    with st.sidebar:
        with st.container(key='t7_sbclose'):
            st.button('« ซ่อนเมนู', key='t7_sb_close_btn', on_click=_toggle_sidebar)
        st.markdown('<div class="t7-side-logo">' + brand.img(brand.LOGO_COLOR, 38) + '</div>',
                    unsafe_allow_html=True)
        portal = ROLE_PORTAL.get(ctx['role'])
        st.page_link(PAGES['home'], label=i18n.t('nav.home', default='หน้าแรก'), icon='🏠')
        st.page_link(PAGES['portal'], label=i18n.t('nav.portal', default='พื้นที่ทำงานของฉัน'), icon='🧭')
        if portal not in ('PHARMACY', 'PARTNER'):
            st.page_link(PAGES['appointments'], label=i18n.t('nav.appointments', default='ตารางนัดหมาย'), icon='📅')
        if portal in ('PATIENT', 'DOCTOR', 'CLINIC') and 'vdo' in PAGES:
            st.page_link(PAGES['vdo'], label=i18n.t('nav.vdo', default='ห้องตรวจออนไลน์'), icon='🎥')
        if ctx['role'] in pf.PARTNER_ROLES and 'account' in PAGES:
            st.page_link(PAGES['account'], label=i18n.t('nav.account', default='บัญชีและรายได้ของฉัน'), icon='💼')
        if ctx['role'] == 'SUPER_ADMIN' and 'backoffice' in PAGES:
            st.page_link(PAGES['backoffice'], label=i18n.t('nav.backoffice', default='ระบบบัญชีและการเงิน'), icon='📊')
        if 'directory' in PAGES and ud.access(core_ns(), ctx):
            st.page_link(PAGES['directory'], label=i18n.t('nav.directory', default='ทะเบียนผู้ใช้และข้อมูลติดต่อ'), icon='🗂️')
        if 'location' in PAGES and pl.partner_tenant(core_ns(), ctx):
            st.page_link(PAGES['location'], label=i18n.t('nav.location', default='ที่ตั้งของฉันบนแผนที่'), icon='📍')
        if 'partner_map' in PAGES:
            st.page_link(PAGES['partner_map'], label=i18n.t('nav.partner_map', default='แผนที่พาร์ทเนอร์'), icon='🗺️')
        st.divider()

        i18n.render_lang_switcher()

        st.markdown(f'**{ctx["full_name"]}**')
        st.caption(f'{i18n.label("role", ctx["role"], ROLE_LABEL)} · {ctx["tenant_name"]}')
        if len(ctx['memberships']) > 1:
            keys = [m['key'] for m in ctx['memberships']]
            labels = {m['key']: f'{m["tenant_name"]} — {i18n.label("role", m["role"], ROLE_LABEL)}'
                      for m in ctx['memberships']}
            st.selectbox('สลับบัญชี / เทนแนนต์', keys, index=keys.index(ctx['active_key']),
                         format_func=labels.get, key='tenant_switcher', on_change=_on_switch)
        if st.button(i18n.t('nav.logout', default='ออกจากระบบ')):
            gw.end_session(core_ns())
            st.switch_page(PAGES['login'])      
        st.divider()
        st.link_button('← กลับหน้าเว็บไซต์ Teleseven', WEBSITE_URL)

        is_admin = ctx.get('role') == 'SUPER_ADMIN'
        online, _ = omrs_online()
        if not OPENMRS_ENABLED:
            st.caption('⚪ ระบบเวชระเบียน: ปิดใช้งาน')
        else:
            st.caption(('🟢 ระบบเวชระเบียน: พร้อมใช้งาน' if online else '🔴 ระบบเวชระเบียน: ไม่พร้อมใช้งาน')
                       + (' · ' + OPENMRS_URL if is_admin else ''))
        if ALLOW_RESET or is_admin:
            with st.expander('เครื่องมือนักพัฒนา'):
                st.caption('ฐานข้อมูล: ' + ('SQLite · ' + DB_PATH.name if IS_SQLITE else 'PostgreSQL'))
                st.caption('โหมดทดลอง: ' + ('เปิด' if DEMO_MODE else 'ปิด'))
                if ALLOW_RESET and st.button('รีเซ็ตข้อมูลทดสอบทั้งหมด'):
                    reset_database()
                    gw.end_session(core_ns())
                    st.switch_page(PAGES['home'])

def main() -> None:
    get_db()
    handle_sso_login()
    gw.restore_session(core_ns())
    PAGES.clear()
    PAGES.update({
        'home': st.Page(page_home, title=BRAND_NAME, icon='🩺', default=True),
        'login': st.Page(page_login, title='เข้าสู่ระบบ', icon='🔐', url_path='login'),
        'portal': st.Page(page_portal, title='พื้นที่ทำงานของฉัน', icon='🧭', url_path='portal'),
        'appointments': st.Page(page_appointments, title='ตารางนัดหมาย', icon='📅', url_path='appointments'),
        'account': st.Page(page_account, title='บัญชีและรายได้ของฉัน', icon='💼', url_path='account'),
        'backoffice': st.Page(page_backoffice, title='ระบบบัญชีและการเงิน', icon='📊', url_path='backoffice'),
        'vdo': st.Page(page_vdo, title='ห้องตรวจออนไลน์', icon='🎥', url_path='vdo'),
        'directory': st.Page(page_directory, title='ทะเบียนผู้ใช้และข้อมูลติดต่อ', icon='🗂️', url_path='directory'),
        'location': st.Page(page_location, title='ที่ตั้งของฉันบนแผนที่', icon='📍', url_path='my-location'),
        'partner_map': st.Page(page_partner_map, title='แผนที่พาร์ทเนอร์', icon='🗺️', url_path='map'),

    })
    _bootstrap_production_admin()
    page = st.navigation(list(PAGES.values()), position='hidden')
    ctx = st.session_state.get('ctx')
    st.markdown(BRAND_CSS, unsafe_allow_html=True)
    if page.url_path != 'login':
        render_topnav(ctx)
        if ctx:
            render_sidebar_area(ctx)
            pl.reminder(core_ns(), ctx, PAGES.get('location'))
    page.run()
gw.flush_cookie_ops(ON_RENDER)

main()