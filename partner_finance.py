# =============================================================================
# partner_finance.py — ทะเบียนพาร์ทเนอร์ 9 ประเภท · บัญชีรายได้ส่วนตัว · ส่วนแบ่งรายได้ · สมุดบัญชีคู่
#
# ทำงานร่วมกับ app.py และ gateway.py (ไม่ import app.py — รับทุกอย่างผ่านตัวแปร core)
#   ลงทะเบียน  : แบบฟอร์มแยกตามประเภท ข้อมูลภาษี บัญชีธนาคาร เอกสาร ความยินยอม → รอ admin อนุมัติ
#   พาร์ทเนอร์ : รายได้ ค่าธรรมเนียม ภาษีหัก ณ ที่จ่าย รายการเดินบัญชี ขอโอน บันทึกงานบริการ/เคลม
#   admin      : อัตราส่วนแบ่ง (ตามประเภท/รายพาร์ทเนอร์ มีวันที่มีผล) ตรวจทะเบียน ตรวจบัญชีธนาคาร
#                อนุมัติงาน/เคลม อนุมัติโอน สมุดรายวัน งบทดลอง ภ.ง.ด.3/53 ส่งออกไประบบบัญชีรวม
# ทุกธุรกรรมบันทึกเป็นรายการบัญชีคู่ (เดบิต = เครดิต) ในตาราง pf_journal_entries / pf_journal_lines
# =============================================================================
from __future__ import annotations

import csv
import io
import json
import re
import secrets
import uuid
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import streamlit as st
from sqlalchemy import (Boolean, Column, DateTime, Float, Integer, LargeBinary, String, Text, UniqueConstraint,
                        exists, func, select, update)
from sqlalchemy.orm import DeclarativeBase

AGREEMENT_VERSION = 'PARTNER-2025.1'
MAX_DOC_BYTES = 10 * 1024 * 1024
UPLOAD_TYPES = ['pdf', 'jpg', 'jpeg', 'png']
EMAIL_RE = re.compile(r'[^@\s]+@[^@\s]+\.[^@\s]+')

ENTITY_TYPES = {'INDIVIDUAL': 'บุคคลธรรมดา', 'JURISTIC': 'นิติบุคคล', 'GOVERNMENT': 'หน่วยงานรัฐ'}
WHT_FORM = {'INDIVIDUAL': 'ภ.ง.ด.3', 'JURISTIC': 'ภ.ง.ด.53', 'GOVERNMENT': '-'}
BANKS = {
    '002': 'ธนาคารกรุงเทพ', '004': 'ธนาคารกสิกรไทย', '006': 'ธนาคารกรุงไทย', '011': 'ธนาคารทหารไทยธนชาต',
    '014': 'ธนาคารไทยพาณิชย์', '022': 'ธนาคารซีไอเอ็มบี ไทย', '024': 'ธนาคารยูโอบี', '025': 'ธนาคารกรุงศรีอยุธยา',
    '030': 'ธนาคารออมสิน', '033': 'ธนาคารอาคารสงเคราะห์', '034': 'ธ.ก.ส.', '067': 'ธนาคารทิสโก้',
    '069': 'ธนาคารเกียรตินาคินภัทร', '073': 'ธนาคารแลนด์ แอนด์ เฮ้าส์',
}
ACCOUNT_TYPES = {'SAVINGS': 'ออมทรัพย์', 'CURRENT': 'กระแสรายวัน'}
COA = {
    '1110': 'เงินฝากธนาคาร – บัญชีดำเนินงาน', '1120': 'ลูกหนี้ผู้ให้บริการรับชำระ (Payment Gateway)',
    '1130': 'ลูกหนี้ค่าธรรมเนียม – พาร์ทเนอร์ผู้จ่าย', '1140': 'ภาษีเงินได้ถูกหัก ณ ที่จ่าย',
    '2110': 'เจ้าหนี้พาร์ทเนอร์ (เงินรอโอน)', '2130': 'ภาษีหัก ณ ที่จ่ายค้างนำส่ง (ภ.ง.ด.3/53)',
    '2140': 'ภาษีขายค้างนำส่ง (ภ.พ.30)', '4110': 'รายได้ค่าธรรมเนียมแพลตฟอร์ม',
    '4120': 'รายได้ค่าบริการจัดการเคลม',
}
EVENT_LABEL = {'SALE': 'รับชำระจากผู้ป่วย', 'SERVICE': 'งานบริการ', 'CLAIM': 'ค่าบริการจัดการเคลม',
               'REFUND': 'คืนเงิน / กลับรายการ', 'PAYOUT': 'โอนเงินให้พาร์ทเนอร์', 'RECEIPT': 'รับชำระค่าธรรมเนียม'}
STATUS_TH = {'PENDING_REVIEW': 'รอตรวจสอบ', 'ACTIVE': 'ใช้งาน', 'REJECTED': 'ไม่ผ่าน', 'SUSPENDED': 'ระงับ',
             'PENDING': 'รอตรวจ', 'VERIFIED': 'ตรวจแล้ว', 'INACTIVE': 'เลิกใช้', 'APPROVED': 'อนุมัติ',
             'SUBMITTED': 'ส่งแล้ว'}
SPECIALTIES = ['เวชปฏิบัติทั่วไป', 'อายุรกรรม', 'กุมารเวชกรรม', 'สูติศาสตร์-นรีเวชวิทยา', 'ศัลยกรรม', 'จิตเวชศาสตร์',
               'ตจวิทยา (ผิวหนัง)', 'เวชศาสตร์ครอบครัว', 'เวชศาสตร์ฟื้นฟู', 'อื่น ๆ']
CHANNELS = ['วิดีโอคอล', 'แชท', 'โทรเสียง']
BILLING = ['รายเดือน', 'ทุก 15 วัน', 'รายสัปดาห์']


def f(key, label, kind='text', req=True, opts=None, default=None, help=None):
    return {'key': key, 'label': label, 'kind': kind, 'req': req, 'opts': opts or [], 'default': default, 'help': help}


D_ID = ('id_card', 'สำเนาบัตรประชาชนผู้สมัคร / ผู้มีอำนาจลงนาม', True)


def _gov_fields(first):
    return [first, f('office_code', 'รหัสหน่วยงาน'), f('signatory', 'ผู้มีอำนาจลงนาม'),
            f('signatory_title', 'ตำแหน่งผู้มีอำนาจลงนาม'),
            f('mou_no', 'เลขที่บันทึกความร่วมมือ (MOU)', req=False),
            f('scope', 'ขอบเขตความร่วมมือ / สิทธิประโยชน์ที่ครอบคลุม', 'textarea'),
            f('billing_cycle', 'รอบการเรียกเก็บ', 'select', opts=BILLING)]


GOV_DOCS = [D_ID, ('appointment_letter', 'หนังสือแต่งตั้ง / มอบหมายผู้ประสานงาน', True),
            ('mou_doc', 'บันทึกความร่วมมือ (MOU)', False)]

PARTNER_TYPES = {
    'solo_doctor': dict(
        label='แพทย์อิสระ', tenant_type='SOLO_DOCTOR', role='SOLO_DOCTOR', model='EARNER', entity='INDIVIDUAL',
        pct=20.0, wht=3.0, plan='SOLO', basis='ค่าปรึกษาที่ผู้ป่วยชำระ', records=False,
        fields=[f('license_no', 'เลขที่ใบอนุญาตประกอบวิชาชีพเวชกรรม (ว.)'),
                f('specialty', 'สาขาที่ให้บริการ', 'select', opts=SPECIALTIES),
                f('board_cert', 'วุฒิบัตร / อนุมัติบัตร (ถ้ามี)', req=False),
                f('affiliation', 'สถานพยาบาลที่สังกัดหลัก', req=False),
                f('years', 'ประสบการณ์ (ปี)', 'int', req=False),
                f('consult_price', 'ค่าปรึกษาต่อครั้ง (บาท)', 'money', default=500.0),
                f('channels', 'ช่องทางที่ให้บริการ', 'multi', opts=CHANNELS, default=['วิดีโอคอล'])],
        docs=[D_ID, ('med_license', 'ใบอนุญาตประกอบวิชาชีพเวชกรรม', True),
              ('board_doc', 'วุฒิบัตร / อนุมัติบัตร', False)]),
    'clinic': dict(
        label='แพทย์คลินิก / โรงพยาบาล', tenant_type='CLINIC', role='CLINIC_OWNER', model='EARNER', entity='JURISTIC',
        pct=18.0, wht=3.0, plan='STARTER', basis='ค่าปรึกษาที่ผู้ป่วยชำระ', records=False,
        fields=[f('facility_type', 'ประเภทสถานพยาบาล', 'select',
                  opts=['คลินิกเวชกรรม', 'คลินิกเฉพาะทาง', 'โรงพยาบาลเอกชน', 'โรงพยาบาลรัฐ', 'อื่น ๆ']),
                f('facility_license', 'เลขที่ใบอนุญาตให้ประกอบกิจการสถานพยาบาล'),
                f('operator_license', 'เลขที่ใบอนุญาตให้ดำเนินการสถานพยาบาล'),
                f('operator_name', 'ชื่อแพทย์ผู้ดำเนินการสถานพยาบาล'),
                f('operator_md', 'เลข ว. ของแพทย์ผู้ดำเนินการ'),
                f('hcode', 'รหัสหน่วยบริการ (ถ้ามี)', req=False),
                f('doctors', 'จำนวนแพทย์ที่จะให้บริการออนไลน์', 'int', default=1),
                f('beds', 'จำนวนเตียง (ถ้ามี)', 'int', req=False),
                f('consult_price', 'ค่าปรึกษาเริ่มต้นต่อครั้ง (บาท)', 'money', default=800.0),
                f('applicant_is_doctor', 'ผู้สมัครเป็นแพทย์และจะออกตรวจออนไลน์เอง', 'check', req=False),
                f('applicant_md', 'เลข ว. ของผู้สมัคร (กรณีออกตรวจเอง)', req=False)],
        docs=[D_ID, ('facility_license_doc', 'ใบอนุญาตให้ประกอบกิจการสถานพยาบาล', True),
              ('operator_license_doc', 'ใบอนุญาตให้ดำเนินการสถานพยาบาล', True)]),
    'caregiver': dict(
        label='ศูนย์ดูแลผู้ป่วย (Caregiver Center)', tenant_type='CAREGIVER', role='CAREGIVER_ADMIN', model='EARNER',
        entity='JURISTIC', pct=15.0, wht=3.0, plan='PARTNER', basis='ค่าบริการดูแลที่ผู้รับบริการชำระ', records=True,
        fields=[f('center_type', 'รูปแบบบริการ', 'select',
                  opts=['ดูแลที่บ้าน (Home care)', 'ศูนย์ดูแลกลางวัน (Day care)',
                        'สถานดูแลแบบค้างคืน (Nursing home)', 'ผสมหลายรูปแบบ']),
                f('license_no', 'เลขที่ใบอนุญาตประกอบกิจการดูแลผู้สูงอายุหรือผู้มีภาวะพึ่งพิง'),
                f('operator_name', 'ชื่อผู้ดำเนินการ'),
                f('nurses', 'จำนวนพยาบาลวิชาชีพ', 'int'),
                f('caregivers', 'จำนวนผู้ดูแล (Caregiver)', 'int'),
                f('capacity', 'จำนวนผู้รับบริการที่รองรับ', 'int', req=False),
                f('area', 'พื้นที่ให้บริการ', 'textarea'),
                f('rate', 'อัตราค่าบริการเริ่มต้น (บาท/วัน หรือ บาท/ครั้ง)', 'money', default=0.0)],
        docs=[D_ID, ('business_license', 'ใบอนุญาตประกอบกิจการ', True),
              ('operator_cert', 'หนังสือรับรองผู้ดำเนินการ / วุฒิการศึกษา', False)]),
    'pharmacy': dict(
        label='ร้านยา', tenant_type='PHARMACY', role='PHARMACY_PHARMACIST', model='EARNER', entity='JURISTIC',
        pct=8.0, wht=0.0, plan='PHARMACY', basis='ค่ายาที่ผู้ป่วยชำระ (ร้านในเครือของคลินิกไม่ถูกหัก)', records=False,
        fields=[f('license_no', 'เลขที่ใบอนุญาตขายยาแผนปัจจุบัน (ข.ย.1)'),
                f('pharmacist_name', 'ชื่อเภสัชกรผู้มีหน้าที่ปฏิบัติการ'),
                f('pharmacist_license', 'เลขที่ใบอนุญาตประกอบวิชาชีพเภสัชกรรม (ภ.)'),
                f('open_time', 'เวลาเปิด (HH:MM)', default='08:00'),
                f('close_time', 'เวลาปิด (HH:MM)', default='21:00'),
                f('delivery', 'จัดส่งยาเองได้', 'check', req=False),
                f('radius', 'รัศมีจัดส่ง (กม.)', 'int', req=False, default=10),
                f('quality', 'เป็นร้านยาคุณภาพ', 'check', req=False),
                f('lat', 'ละติจูดร้าน (ถ้ามี)', req=False), f('lng', 'ลองจิจูดร้าน (ถ้ามี)', req=False)],
        docs=[D_ID, ('drug_license', 'ใบอนุญาตขายยาแผนปัจจุบัน (ข.ย.1)', True),
              ('pharmacist_license_doc', 'ใบอนุญาตประกอบวิชาชีพเภสัชกรรม', True)]),
    'insurer': dict(
        label='บริษัทประกันสุขภาพ', tenant_type='INSURER', role='INSURER_ADMIN', model='PAYER', entity='JURISTIC',
        pct=3.0, wht=3.0, plan='PARTNER', basis='ยอดเคลมที่ผ่านระบบ', records=True,
        fields=[f('insurer_kind', 'ประเภทธุรกิจ', 'select', opts=['ประกันชีวิต', 'ประกันวินาศภัย']),
                f('oic_license', 'เลขที่ใบอนุญาตประกอบธุรกิจประกันภัย (คปภ.)'),
                f('products', 'ผลิตภัณฑ์ที่ใช้สิทธิ์ผ่านแพลตฟอร์ม (เช่น OPD Telemedicine)', 'textarea'),
                f('billing_cycle', 'รอบวางบิล', 'select', opts=BILLING),
                f('credit_days', 'ระยะเวลาชำระ (วัน)', 'int', default=30),
                f('claims_contact', 'ผู้ประสานงานฝ่ายสินไหม (ชื่อ / อีเมล)'),
                f('integration', 'รูปแบบเชื่อมข้อมูลเคลม', 'select',
                  opts=['ไฟล์ส่งเคลม (Excel/CSV)', 'API', 'ทั้งสองแบบ'])],
        docs=[D_ID, ('oic_license_doc', 'ใบอนุญาตประกอบธุรกิจประกันภัย', True),
              ('authorized_letter', 'หนังสือมอบอำนาจผู้ติดต่อ', True)]),
    'sso': dict(
        label='กองทุนประกันสังคม', tenant_type='SSO', role='SSO_OFFICER', model='PAYER', entity='GOVERNMENT',
        pct=0.0, wht=1.0, plan='PARTNER', basis='ยอดเบิกจ่ายที่ผ่านระบบ', records=True,
        fields=_gov_fields(f('office', 'ชื่อหน่วยงาน (เช่น สำนักงานประกันสังคมจังหวัด / เขตพื้นที่)')),
        docs=GOV_DOCS),
    'nhso': dict(
        label='สปสช.', tenant_type='NHSO', role='NHSO_OFFICER', model='PAYER', entity='GOVERNMENT',
        pct=0.0, wht=1.0, plan='PARTNER', basis='ยอดเบิกจ่ายที่ผ่านระบบ', records=True,
        fields=_gov_fields(f('region', 'สปสช. เขต', 'select', opts=[f'เขต {i}' for i in range(1, 14)])),
        docs=GOV_DOCS),
    'ambulance': dict(
        label='รถพยาบาล (รับ-ส่งผู้ป่วย)', tenant_type='AMBULANCE', role='AMBULANCE_OPERATOR', model='EARNER',
        entity='JURISTIC', pct=10.0, wht=1.0, plan='PARTNER', basis='ค่าบริการรับ-ส่งที่ผู้ป่วยชำระ', records=True,
        fields=[f('service_level', 'ระดับบริการ', 'select',
                  opts=['รับ-ส่งผู้ป่วยทั่วไป (ไม่ฉุกเฉิน)', 'รถพยาบาลระดับพื้นฐาน (BLS)', 'รถพยาบาลระดับสูง (ALS)']),
                f('registration_no', 'เลขทะเบียน / ใบอนุญาตที่เกี่ยวข้อง'),
                f('vehicles', 'จำนวนรถ', 'int', default=1),
                f('plates', 'ทะเบียนรถ (บรรทัดละ 1 คัน)', 'textarea'),
                f('staff', 'จำนวนบุคลากร (พยาบาล / EMT / พนักงานขับรถ)', 'int'),
                f('area', 'พื้นที่ให้บริการ', 'textarea'),
                f('insurance_no', 'เลขกรมธรรม์ประกันภัยรถและผู้โดยสาร'),
                f('base_rate', 'ค่าบริการเริ่มต้น (บาท/เที่ยว)', 'money', default=0.0)],
        docs=[D_ID, ('vehicle_reg_doc', 'สำเนาทะเบียนรถ', True), ('insurance_doc', 'กรมธรรม์ประกันภัย', True)]),
    'logistics': dict(
        label='บริษัทขนส่งยา', tenant_type='LOGISTICS', role='LOGISTICS_OPERATOR', model='EARNER', entity='JURISTIC',
        pct=10.0, wht=1.0, plan='PARTNER', basis='ค่าจัดส่งที่ผ่านระบบ', records=True,
        fields=[f('service_kind', 'ประเภทบริการ', 'multi',
                  opts=['พัสดุทั่วไป', 'ควบคุมอุณหภูมิ (Cold chain)', 'ส่งด่วนภายในวัน'], default=['พัสดุทั่วไป']),
                f('registration_no', 'เลขทะเบียนผู้ประกอบการขนส่ง (ถ้ามี)', req=False),
                f('area', 'พื้นที่ให้บริการ', 'textarea'),
                f('sla_hours', 'ระยะเวลาจัดส่งมาตรฐาน (ชั่วโมง)', 'int', default=24),
                f('tracking', 'การติดตามพัสดุ', 'select',
                  opts=['มี API ติดตามพัสดุ', 'มีเลขพัสดุ (ไม่มี API)', 'ไม่มี']),
                f('rate_card', 'อัตราค่าจัดส่ง', 'textarea')],
        docs=[D_ID, ('rate_doc', 'เอกสารอัตราค่าบริการ', False)]),
}
TENANT_TO_PTYPE = {v['tenant_type']: k for k, v in PARTNER_TYPES.items()}
TENANT_TYPE_LABELS = {'CAREGIVER': 'ศูนย์ดูแลผู้ป่วย', 'INSURER': 'บริษัทประกัน', 'SSO': 'กองทุนประกันสังคม',
                      'NHSO': 'สปสช.', 'AMBULANCE': 'รถพยาบาล', 'LOGISTICS': 'ขนส่งยา'}
EXTRA_ROLES = {
    'CAREGIVER_ADMIN': ('ผู้ดูแลศูนย์ดูแลผู้ป่วย', 'PARTNER'), 'INSURER_ADMIN': ('เจ้าหน้าที่บริษัทประกัน', 'PARTNER'),
    'SSO_OFFICER': ('เจ้าหน้าที่ประกันสังคม', 'PARTNER'), 'NHSO_OFFICER': ('เจ้าหน้าที่ สปสช.', 'PARTNER'),
    'AMBULANCE_OPERATOR': ('ผู้ประกอบการรถพยาบาล', 'PARTNER'),
    'LOGISTICS_OPERATOR': ('ผู้ประกอบการขนส่งยา', 'PARTNER'),
}
PARTNER_ROLES = {'SOLO_DOCTOR', 'CLINIC_OWNER', 'PHARMACY_PHARMACIST'} | set(EXTRA_ROLES)
EXTRA_DOCS = {'company_cert': 'หนังสือรับรองการจดทะเบียนนิติบุคคล (ไม่เกิน 6 เดือน)',
              'vat_cert': 'ใบทะเบียนภาษีมูลค่าเพิ่ม (ภ.พ.20)', 'book_bank': 'หน้าสมุดบัญชีธนาคาร'}


# =============================================================================
# 1. ตาราง (app.py สร้างให้ใน get_db())
# =============================================================================
def _uid() -> str:
    return uuid.uuid4().hex


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class PBase(DeclarativeBase):
    pass


class PartnerProfile(PBase):
    __tablename__ = 'pf_partner_profiles'
    id = Column(String(32), primary_key=True, default=_uid)
    tenant_id = Column(String(32), unique=True, index=True, nullable=False)
    partner_type = Column(String(32), nullable=False, index=True)
    entity_type = Column(String(16), nullable=False)
    legal_name = Column(String(255), nullable=False)
    display_name = Column(String(255))
    tax_id = Column(String(13), index=True)
    branch_code = Column(String(5), default='00000')
    vat_registered = Column(Boolean, default=False)
    address = Column(Text)
    province = Column(String(128))
    postcode = Column(String(5))
    contact_name = Column(String(255))
    contact_phone = Column(String(32))
    contact_email = Column(String(255))
    details_json = Column(Text)
    status = Column(String(20), default='PENDING_REVIEW', index=True)
    agreement_version = Column(String(32))
    accepted_rule_json = Column(Text)
    consent_at = Column(DateTime)
    submitted_by = Column(String(32))
    reviewed_by = Column(String(32))
    reviewed_at = Column(DateTime)
    review_note = Column(Text)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now)


class BankAccount(PBase):
    __tablename__ = 'pf_bank_accounts'
    id = Column(String(32), primary_key=True, default=_uid)
    tenant_id = Column(String(32), index=True, nullable=False)
    bank_code = Column(String(3), nullable=False)
    branch = Column(String(128))
    account_type = Column(String(16), default='SAVINGS')
    account_name = Column(String(255), nullable=False)
    account_number = Column(String(20), nullable=False)
    promptpay = Column(String(20))
    book_doc_id = Column(String(32))
    status = Column(String(16), default='PENDING', index=True)
    note = Column(Text)
    created_by = Column(String(32))
    created_at = Column(DateTime, default=_now)
    verified_by = Column(String(32))
    verified_at = Column(DateTime)


class PartnerDocument(PBase):
    __tablename__ = 'pf_documents'
    id = Column(String(32), primary_key=True, default=_uid)
    tenant_id = Column(String(32), index=True, nullable=False)
    doc_type = Column(String(64), nullable=False)
    label = Column(String(255))
    filename = Column(String(255))
    mime = Column(String(128))
    size = Column(Integer)
    data = Column(LargeBinary)
    status = Column(String(16), default='SUBMITTED')
    uploaded_by = Column(String(32))
    created_at = Column(DateTime, default=_now)


class RevenueRule(PBase):
    __tablename__ = 'pf_revenue_rules'
    id = Column(String(32), primary_key=True, default=_uid)
    partner_type = Column(String(32), nullable=False, index=True)
    tenant_id = Column(String(32), index=True)
    platform_pct = Column(Float, nullable=False)
    wht_pct = Column(Float, nullable=False)
    effective_from = Column(DateTime, nullable=False)
    note = Column(Text)
    created_by = Column(String(32))
    created_at = Column(DateTime, default=_now)


class ServiceRecord(PBase):
    __tablename__ = 'pf_service_records'
    id = Column(String(32), primary_key=True, default=_uid)
    tenant_id = Column(String(32), index=True, nullable=False)
    kind = Column(String(16), nullable=False)
    service_date = Column(DateTime)
    reference_no = Column(String(64))
    customer_ref = Column(String(255))
    description = Column(Text)
    gross_amount = Column(Float, default=0.0)
    rule_json = Column(Text)
    status = Column(String(16), default='PENDING', index=True)
    created_by = Column(String(32))
    created_at = Column(DateTime, default=_now)
    reviewed_by = Column(String(32))
    reviewed_at = Column(DateTime)
    note = Column(Text)


class JournalEntry(PBase):
    __tablename__ = 'pf_journal_entries'
    id = Column(String(32), primary_key=True, default=_uid)
    entry_no = Column(String(24), unique=True, nullable=False)
    entry_date = Column(DateTime, index=True, nullable=False)
    source_type = Column(String(16), nullable=False)
    source_id = Column(String(32), nullable=False)
    event = Column(String(16), nullable=False)
    tenant_id = Column(String(32), index=True)
    primary_wallet_id = Column(String(32), index=True)
    partner_type = Column(String(32))
    gross_amount = Column(Float, default=0.0)
    platform_fee = Column(Float, default=0.0)
    vat_amount = Column(Float, default=0.0)
    wht_amount = Column(Float, default=0.0)
    memo = Column(Text)
    export_batch_id = Column(String(32), index=True)
    created_at = Column(DateTime, default=_now)
    __table_args__ = (UniqueConstraint('source_type', 'source_id', 'event', name='uq_pf_journal_source'),)


class JournalLine(PBase):
    __tablename__ = 'pf_journal_lines'
    id = Column(String(32), primary_key=True, default=_uid)
    entry_id = Column(String(32), index=True, nullable=False)
    line_no = Column(Integer, nullable=False)
    account_code = Column(String(8), index=True, nullable=False)
    debit = Column(Float, default=0.0)
    credit = Column(Float, default=0.0)
    wallet_id = Column(String(32), index=True)
    tenant_id = Column(String(32), index=True)
    memo = Column(Text)


class ExportBatch(PBase):
    __tablename__ = 'pf_export_batches'
    id = Column(String(32), primary_key=True, default=_uid)
    created_at = Column(DateTime, default=_now)
    created_by = Column(String(32))
    date_from = Column(DateTime)
    date_to = Column(DateTime)
    entry_count = Column(Integer, default=0)
    total_debit = Column(Float, default=0.0)
    note = Column(Text)


class PfSetting(PBase):
    __tablename__ = 'pf_settings'
    key = Column(String(64), primary_key=True)
    value = Column(Text)
    updated_at = Column(DateTime, default=_now)


# =============================================================================
# 2. ตัวช่วย การตรวจข้อมูล และกฎส่วนแบ่ง
# =============================================================================
def digits(v) -> str:
    return re.sub(r'\D', '', str(v or ''))


def money(v) -> float:
    return round(float(v or 0), 2)


def valid_tax_id(v) -> bool:
    d = digits(v)
    if len(d) != 13:
        return False
    s = sum(int(d[i]) * (13 - i) for i in range(12))
    return (11 - s % 11) % 10 == int(d[12])


def mask_account(num: str | None) -> str:
    d = digits(num)
    return ('x' * max(len(d) - 4, 0)) + d[-4:] if d else '-'


def _to_float(v, default):
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return default


def _csv(rows: list[dict]) -> bytes:
    if not rows:
        return b''
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue().encode('utf-8-sig')


SETTING_DEFAULTS = {'vat_registered': '0', 'vat_rate': '7', 'company_name': '', 'company_tax_id': '',
                    'company_branch': '00000', 'company_address': ''}


def get_settings(db) -> dict:
    out = dict(SETTING_DEFAULTS)
    for row in db.execute(select(PfSetting)).scalars():
        out[row.key] = row.value or ''
    return out


def save_settings(db, values: dict) -> None:
    for k, v in values.items():
        row = db.get(PfSetting, k)
        if row is None:
            db.add(PfSetting(key=k, value=str(v)))
        else:
            row.value, row.updated_at = str(v), _now()


def vat_conf(db) -> tuple[bool, float]:
    s = get_settings(db)
    return s['vat_registered'] == '1', _to_float(s['vat_rate'], 7.0)


def vat_inclusive(amount: float, on: bool, rate: float) -> tuple[float, float]:
    amount = money(amount)
    if not on or amount <= 0:
        return amount, 0.0
    vat = round(amount * rate / (100 + rate), 2)
    return round(amount - vat, 2), vat


def effective_rule(db, ptype: str, tenant_id: str | None = None, at: datetime | None = None) -> dict:
    at = at or _now()
    spec = PARTNER_TYPES.get(ptype) or PARTNER_TYPES['solo_doctor']
    base = {'partner_type': ptype, 'platform_pct': spec['pct'], 'wht_pct': spec['wht'], 'model': spec['model'],
            'source': 'ค่าเริ่มต้นของระบบ', 'effective_from': None}
    q = select(RevenueRule).where(RevenueRule.partner_type == ptype, RevenueRule.effective_from <= at)
    order = (RevenueRule.effective_from.desc(), RevenueRule.created_at.desc())
    candidates = []
    if tenant_id:
        candidates.append((q.where(RevenueRule.tenant_id == tenant_id), 'อัตราเฉพาะรายพาร์ทเนอร์'))
    candidates.append((q.where(RevenueRule.tenant_id.is_(None)), 'อัตราตามประเภทพาร์ทเนอร์'))
    for query, label in candidates:
        row = db.execute(query.order_by(*order).limit(1)).scalars().first()
        if row is not None:
            return {**base, 'platform_pct': row.platform_pct, 'wht_pct': row.wht_pct, 'source': label,
                    'effective_from': row.effective_from.isoformat()}
    return base


def rule_for_tenant(db, tenant) -> dict:
    return effective_rule(db, TENANT_TO_PTYPE.get(tenant.type, 'solo_doctor'), tenant.id)


def service_split(gross: float, rule: dict) -> dict:
    gross = money(gross)
    fee = round(gross * rule['platform_pct'] / 100, 2)
    wht = round((gross - fee) * rule['wht_pct'] / 100, 2)
    return {'gross': gross, 'fee': fee, 'wht': wht, 'net': round(gross - fee - wht, 2)}


def claim_fee(claim: float, rule: dict, vat_on: bool, rate: float) -> dict:
    claim = money(claim)
    fee = round(claim * rule['platform_pct'] / 100, 2)
    vat = round(fee * rate / 100, 2) if vat_on else 0.0
    wht = round(fee * rule['wht_pct'] / 100, 2)
    return {'claim': claim, 'fee': fee, 'vat': vat, 'wht': wht, 'receivable': round(fee + vat - wht, 2)}


def can_payout(db, wallet, demo_mode: bool = False) -> tuple[bool, str]:
    if wallet is None or wallet.tenant_id is None:
        return True, ''
    prof = db.execute(select(PartnerProfile).where(PartnerProfile.tenant_id == wallet.tenant_id)).scalars().first()
    if prof is not None and prof.status in ('SUSPENDED', 'REJECTED'):
        return False, 'บัญชีพาร์ทเนอร์นี้ถูกระงับหรือไม่ผ่านการตรวจสอบ จึงขอโอนเงินไม่ได้'
    bank = db.execute(select(BankAccount).where(BankAccount.tenant_id == wallet.tenant_id,
                                                BankAccount.status == 'VERIFIED')).scalars().first()
    if bank is not None or demo_mode:
        return True, ''
    return False, 'ยังไม่มีบัญชีธนาคารที่ผ่านการตรวจสอบ กรุณาเพิ่มบัญชีที่หน้า "บัญชีและรายได้ของฉัน"'


def verified_bank(db, tenant_id: str):
    return db.execute(select(BankAccount).where(BankAccount.tenant_id == tenant_id, BankAccount.status == 'VERIFIED')
                      .order_by(BankAccount.verified_at.desc())).scalars().first()


def partner_wallet(core, db, ctx: dict):
    tid = ctx['tenant_id']
    if ctx['role'] == 'SOLO_DOCTOR':
        prov = db.execute(select(core.Provider).where(core.Provider.user_id == ctx['user_id'])).scalars().first()
        if prov is not None:
            return core.get_wallet(db, 'PROVIDER', prov.id, tid)
    if ctx['role'] == 'PHARMACY_PHARMACIST':
        ph = db.execute(select(core.Pharmacy).where(core.Pharmacy.tenant_id == tid)).scalars().first()
        if ph is not None:
            return core.get_wallet(db, 'PHARMACY', ph.id, ph.tenant_id)
    return core.get_wallet(db, 'TENANT', tid, tid)


# =============================================================================
# 3. สมุดรายวัน (บัญชีคู่)
# =============================================================================
def _post(db, source_type, source_id, event, when, tenant_id, wallet_id, ptype, gross, fee, vat, wht, memo, lines):
    if db.execute(select(JournalEntry.id).where(JournalEntry.source_type == source_type,
                                                JournalEntry.source_id == source_id,
                                                JournalEntry.event == event)).first():
        return None
    dr = round(sum(money(l[1]) for l in lines), 2)
    cr = round(sum(money(l[2]) for l in lines), 2)
    if abs(dr - cr) > 0.02:
        raise ValueError(f'รายการบัญชีไม่สมดุล เดบิต {dr:,.2f} เครดิต {cr:,.2f} ({source_type} {source_id[:8]})')
    when = when or _now()
    je = JournalEntry(entry_no='JV' + when.strftime('%y%m') + '-' + secrets.token_hex(4).upper(), entry_date=when,
                      source_type=source_type, source_id=source_id, event=event, tenant_id=tenant_id,
                      primary_wallet_id=wallet_id, partner_type=ptype, gross_amount=money(gross),
                      platform_fee=money(fee), vat_amount=money(vat), wht_amount=money(wht), memo=memo)
    db.add(je)
    db.flush()
    n = 0
    for acct, d, c, w, m in lines:
        if money(d) == 0 and money(c) == 0:
            continue
        n += 1
        db.add(JournalLine(entry_id=je.id, line_no=n, account_code=acct, debit=money(d), credit=money(c),
                           wallet_id=w, tenant_id=tenant_id, memo=m or memo))
    return je


def _post_payment(core, db, p, vat_on, rate) -> bool:
    gross, fee, tax = money(p.gross_amount), money(p.platform_fee), money(p.tax_withheld)
    fee_rev, vat = vat_inclusive(fee, vat_on, rate)
    when = p.paid_at or p.created_at
    if p.kind == 'CONSULT':
        appt = db.get(core.Appointment, p.appointment_id)
        if appt is None:
            return False
        tenant = db.get(core.Tenant, appt.tenant_id)
        dw = core.get_wallet(db, 'PROVIDER', appt.provider_id, appt.tenant_id)
        cw = core.get_wallet(db, 'TENANT', appt.tenant_id, appt.tenant_id) if (
            tenant.type == 'CLINIC' or money(p.clinic_amount) > 0) else None
        primary = cw.id if (cw is not None and tenant.type == 'CLINIC') else dw.id
        lines = [('1120', gross, 0, primary, 'รับชำระค่าปรึกษา'),
                 ('4110', 0, fee_rev, primary, 'ค่าธรรมเนียมแพลตฟอร์ม'),
                 ('2140', 0, vat, primary, 'ภาษีขายของค่าธรรมเนียม'),
                 ('2110', 0, money(p.doctor_amount) - tax, dw.id, 'ส่วนแบ่งแพทย์'),
                 ('2130', 0, tax, dw.id, 'ภาษีหัก ณ ที่จ่ายของแพทย์'),
                 ('2110', 0, money(p.clinic_amount), cw.id if cw else None, 'ส่วนแบ่งคลินิก')]
        ptype = TENANT_TO_PTYPE.get(tenant.type)
        return _post(db, 'payment', p.id, 'SALE', when, tenant.id, primary, ptype, gross, fee, vat, tax,
                     'ค่าปรึกษา นัด ' + appt.id[:8], lines) is not None
    if p.kind == 'DRUG':
        order = db.get(core.RxOrder, p.rx_order_id)
        if order is None or order.pharmacy_id is None:
            return False
        ph = db.get(core.Pharmacy, order.pharmacy_id)
        pw = core.get_wallet(db, 'PHARMACY', ph.id, ph.tenant_id)
        net = money(p.pharmacy_amount) - tax + money(p.delivery_fee)
        lines = [('1120', gross, 0, pw.id, 'รับชำระค่ายาและค่าจัดส่ง'),
                 ('4110', 0, fee_rev, pw.id, 'คอมมิชชันค่ายา'),
                 ('2140', 0, vat, pw.id, 'ภาษีขายของค่าธรรมเนียม'),
                 ('2110', 0, net, pw.id, 'ค่ายาและค่าจัดส่งของร้านยา'),
                 ('2130', 0, tax, pw.id, 'ภาษีหัก ณ ที่จ่ายของร้านยา')]
        return _post(db, 'payment', p.id, 'SALE', when, ph.tenant_id, pw.id, 'pharmacy', gross, fee, vat, tax,
                     'ค่ายา ออเดอร์ ' + order.id[:8], lines) is not None
    return False


def _post_reversal(db, source_type, source_id, orig_event, memo_prefix) -> bool:
    orig = db.execute(select(JournalEntry).where(JournalEntry.source_type == source_type,
                                                 JournalEntry.source_id == source_id,
                                                 JournalEntry.event == orig_event)).scalars().first()
    if orig is None:
        return False
    lines = db.execute(select(JournalLine).where(JournalLine.entry_id == orig.id)
                       .order_by(JournalLine.line_no)).scalars().all()
    rev = [(l.account_code, l.credit, l.debit, l.wallet_id, memo_prefix + (l.memo or '')) for l in lines]
    return _post(db, source_type, source_id, 'REFUND', _now(), orig.tenant_id, orig.primary_wallet_id,
                 orig.partner_type, -orig.gross_amount, -orig.platform_fee, -orig.vat_amount, -orig.wht_amount,
                 memo_prefix + orig.entry_no, rev) is not None


def sync_existing(core) -> int:
    """บันทึกบัญชีให้ธุรกรรมเดิมของแอป (ค่าปรึกษา ค่ายา คืนเงิน โอนเงิน) ที่ยังไม่มีรายการบัญชี — เรียกซ้ำได้"""
    n = 0
    P, JE = core.Payment, JournalEntry
    with core.db_session() as db:
        vat_on, rate = vat_conf(db)
        sale_exists = exists().where(JE.source_type == 'payment', JE.source_id == P.id, JE.event == 'SALE')
        for p in db.execute(select(P).where(P.status.in_(['PAID', 'REFUNDED']), ~sale_exists)
                            .order_by(P.created_at)).scalars().all():
            n += int(_post_payment(core, db, p, vat_on, rate))
        ref_exists = exists().where(JE.source_type == 'payment', JE.source_id == P.id, JE.event == 'REFUND')
        for p in db.execute(select(P).where(P.status == 'REFUNDED', ~ref_exists)).scalars().all():
            n += int(_post_reversal(db, 'payment', p.id, 'SALE', 'กลับรายการคืนเงิน: '))
        PO = core.Payout
        po_exists = exists().where(JE.source_type == 'payout', JE.source_id == PO.id, JE.event == 'PAYOUT')
        for po in db.execute(select(PO).where(PO.status == 'PAID', ~po_exists)).scalars().all():
            w = db.get(core.Wallet, po.wallet_id)
            if w is None:
                continue
            tenant = db.get(core.Tenant, w.tenant_id) if w.tenant_id else None
            amt = money(po.amount)
            lines = [('2110', amt, 0, w.id, 'โอนเงินให้พาร์ทเนอร์'), ('1110', 0, amt, w.id, 'จ่ายจากบัญชีดำเนินงาน')]
            n += int(_post(db, 'payout', po.id, 'PAYOUT', po.paid_at or _now(), w.tenant_id, w.id,
                           TENANT_TO_PTYPE.get(tenant.type) if tenant else None, 0, 0, 0, 0,
                           'โอนเงิน ' + po.id[:8], lines) is not None)
    return n


def _safe_sync(core) -> None:
    try:
        sync_existing(core)
    except Exception as exc:  # ไม่ให้หน้าเว็บพังเพราะการบันทึกบัญชี
        print('partner_finance sync error:', exc)
        st.caption('⚠ บันทึกบัญชีอัตโนมัติไม่สำเร็จบางรายการ ทีมงานตรวจสอบได้ที่หลังบ้าน')


def wallet_summary(db, wallet_id: str) -> dict:
    rows = db.execute(select(JournalLine, JournalEntry).join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
                      .where(JournalLine.wallet_id == wallet_id)
                      .order_by(JournalEntry.entry_date, JournalEntry.entry_no, JournalLine.line_no)).all()
    s = {'gross': 0.0, 'fee': 0.0, 'wht': 0.0, 'net': 0.0, 'paid': 0.0, 'receivable': 0.0, 'claims': 0.0,
         'monthly': {}, 'lines': rows}
    seen_claims = set()
    for l, e in rows:
        a = l.account_code
        if a == '1120':
            s['gross'] += l.debit - l.credit
        elif a in ('4110', '4120', '2140'):
            s['fee'] += l.credit - l.debit
        elif a == '2130':
            s['wht'] += l.credit - l.debit
        elif a == '1140':
            s['wht'] += l.debit - l.credit
        elif a == '1130':
            s['receivable'] += l.debit - l.credit
        elif a == '2110':
            if e.event == 'PAYOUT':
                s['paid'] += l.debit - l.credit
            else:
                s['net'] += l.credit - l.debit
                m = e.entry_date.strftime('%Y-%m')
                s['monthly'][m] = s['monthly'].get(m, 0.0) + l.credit - l.debit
        if e.event == 'CLAIM' and e.id not in seen_claims:
            seen_claims.add(e.id)
            s['claims'] += e.gross_amount
    for k in ('gross', 'fee', 'wht', 'net', 'paid', 'receivable', 'claims'):
        s[k] = round(s[k], 2)
    return s


# =============================================================================
# 4. แบบฟอร์มลงทะเบียนพาร์ทเนอร์ (เรียกจาก gateway.py)
# =============================================================================
def _field(fd: dict, key: str):
    label = fd['label'] + (' *' if fd['req'] and fd['kind'] != 'check' else '')
    k, h = fd['kind'], fd['help']
    if k == 'select':
        return st.selectbox(label, fd['opts'], key=key, help=h)
    if k == 'multi':
        return st.multiselect(label, fd['opts'], default=fd['default'] or [], key=key, help=h)
    if k == 'textarea':
        return st.text_area(label, key=key, max_chars=2000, help=h)
    if k == 'int':
        return int(st.number_input(label, min_value=0, max_value=100000, value=int(fd['default'] or 0), step=1,
                                   key=key, help=h))
    if k == 'money':
        return float(st.number_input(label, min_value=0.0, max_value=1000000.0, value=float(fd['default'] or 0),
                                     step=50.0, key=key, help=h))
    if k == 'check':
        return st.checkbox(fd['label'], value=bool(fd['default']), key=key, help=h)
    return st.text_input(label, value=fd['default'] or '', key=key, max_chars=200, help=h)


def _missing(fd: dict, v) -> bool:
    if not fd['req'] or fd['kind'] in ('check', 'int', 'money'):
        return False
    if fd['kind'] == 'multi':
        return not v
    return not str(v or '').strip()


def required_docs(code: str, entity: str, vat: bool) -> list[tuple[str, str, bool]]:
    docs = list(PARTNER_TYPES[code]['docs'])
    if entity == 'JURISTIC':
        docs.append(('company_cert', EXTRA_DOCS['company_cert'], True))
    if vat:
        docs.append(('vat_cert', EXTRA_DOCS['vat_cert'], True))
    return docs


def rate_text(spec: dict, rule: dict) -> str:
    if spec['model'] == 'EARNER':
        return (f'แพลตฟอร์มหักค่าธรรมเนียม {rule["platform_pct"]:.2f}% จาก{spec["basis"]} · '
                f'ภาษีหัก ณ ที่จ่าย {rule["wht_pct"]:.2f}% ของเงินได้ที่จ่ายให้ท่าน · '
                'ปิดยอดรายได้รอบ T+2 แล้วโอนเข้าบัญชีธนาคารที่ผ่านการตรวจสอบ')
    return (f'ค่าบริการจัดการเคลม {rule["platform_pct"]:.2f}% ของ{spec["basis"]} '
            '(บวกภาษีมูลค่าเพิ่ม หากแพลตฟอร์มจดทะเบียน VAT) · วางบิลตามรอบที่ตกลง')


def _save_doc(db, tenant_id, user_id, key, label, up) -> str:
    data = up.getvalue()
    doc = PartnerDocument(tenant_id=tenant_id, doc_type=key, label=label, filename=up.name, mime=up.type,
                          size=len(data), data=data, uploaded_by=user_id)
    db.add(doc)
    db.flush()
    return doc.id


def render_partner_registration(core, code: str) -> dict | None:
    """คืน ctx ของบัญชีใหม่เมื่อลงทะเบียนสำเร็จ (gateway.py จะพาเข้าระบบต่อ)"""
    spec = PARTNER_TYPES[code]
    with core.db_session() as db:
        rule = effective_rule(db, code)
    st.info(rate_text(spec, rule))
    c1, c2 = st.columns(2)
    ent_keys = list(ENTITY_TYPES)
    entity = c1.selectbox('ประเภทผู้ประกอบการ *', ent_keys, index=ent_keys.index(spec['entity']),
                          format_func=ENTITY_TYPES.get, key=f'pfr_{code}_entity')
    vat = c2.checkbox('จดทะเบียนภาษีมูลค่าเพิ่ม (VAT)', key=f'pfr_{code}_vat')
    docs = required_docs(code, entity, vat)
    k = f'pfr_{code}_'
    with st.form(k + 'form'):
        st.markdown('##### 1 · ข้อมูลผู้ประกอบการ (ใช้ออกเอกสารภาษี)')
        legal_name = st.text_input('ชื่อตามทะเบียน / ชื่อ-นามสกุลตามบัตรประชาชน *', max_chars=255)
        display_name = st.text_input('ชื่อที่แสดงบนแพลตฟอร์ม *', max_chars=255)
        a, b = st.columns([2, 1])
        tax_id = a.text_input('เลขประจำตัวผู้เสียภาษี 13 หลัก *', max_chars=17,
                              help='บุคคลธรรมดาใช้เลขบัตรประชาชน · นิติบุคคลใช้เลขทะเบียนนิติบุคคล')
        branch = b.text_input('รหัสสาขา (สำนักงานใหญ่ = 00000)', value='00000', max_chars=5)
        address = st.text_area('ที่อยู่ตามทะเบียน *', max_chars=500)
        a, b = st.columns([2, 1])
        province = a.text_input('จังหวัด *', max_chars=128)
        postcode = b.text_input('รหัสไปรษณีย์ *', max_chars=5)

        st.markdown('##### 2 · ข้อมูลเฉพาะ ' + spec['label'])
        details = {fd['key']: _field(fd, k + fd['key']) for fd in spec['fields']}

        st.markdown('##### 3 · ผู้ติดต่อและบัญชีผู้ใช้')
        a, b = st.columns(2)
        contact_name = a.text_input('ชื่อผู้ติดต่อ *', max_chars=255)
        phone = b.text_input('เบอร์โทร *', max_chars=20)
        email = st.text_input('อีเมล (ใช้เป็น User เข้าสู่ระบบ) *', max_chars=255)
        a, b = st.columns(2)
        pw1 = a.text_input('รหัสผ่าน (อย่างน้อย 8 ตัว) *', type='password')
        pw2 = b.text_input('ยืนยันรหัสผ่าน *', type='password')

        st.markdown('##### 4 · บัญชีธนาคารสำหรับรับเงิน / คืนเงิน')
        a, b = st.columns(2)
        bank_code = a.selectbox('ธนาคาร *', list(BANKS), format_func=lambda c: f'{BANKS[c]} ({c})')
        acct_type = b.selectbox('ประเภทบัญชี *', list(ACCOUNT_TYPES), format_func=ACCOUNT_TYPES.get)
        a, b = st.columns(2)
        bank_branch = a.text_input('สาขา *', max_chars=128)
        acct_name = b.text_input('ชื่อบัญชี (ต้องตรงกับชื่อผู้ประกอบการ) *', max_chars=255)
        a, b = st.columns(2)
        acct_no = a.text_input('เลขที่บัญชี *', max_chars=20)
        acct_no2 = b.text_input('ยืนยันเลขที่บัญชี *', max_chars=20)
        promptpay = st.text_input('พร้อมเพย์ (ถ้ามี)', max_chars=20)
        book = st.file_uploader('หน้าสมุดบัญชีธนาคาร * (PDF / JPG / PNG ไม่เกิน 10 MB)', type=UPLOAD_TYPES,
                                key=k + 'book')

        st.markdown('##### 5 · เอกสารประกอบ')
        uploads = {}
        for dk, dl, req in docs:
            uploads[dk] = st.file_uploader(dl + (' *' if req else ' (ถ้ามี)'), type=UPLOAD_TYPES, key=k + 'doc_' + dk)

        st.markdown('##### 6 · ข้อตกลงและความยินยอม')
        st.caption(rate_text(spec, rule) + f' · สัญญาฉบับ {AGREEMENT_VERSION}')
        c_terms = st.checkbox('ยอมรับข้อกำหนดการใช้บริการและสัญญาพาร์ทเนอร์ รวมถึงอัตราส่วนแบ่งรายได้ข้างต้น '
                              '(แพลตฟอร์มแจ้งล่วงหน้าก่อนเปลี่ยนอัตรา)')
        c_pdpa = st.checkbox('ยินยอมให้เก็บและใช้ข้อมูลนี้เพื่อตรวจสอบคุณสมบัติ ทำธุรกรรม และออกเอกสารภาษี '
                             'ตามนโยบายความเป็นส่วนตัว (PDPA)')
        c_true = st.checkbox('รับรองว่าข้อมูลและเอกสารทั้งหมดเป็นความจริง')
        submitted = st.form_submit_button('ส่งใบสมัครและสร้างบัญชี', type='primary')
    if not submitted:
        return None

    email = (email or '').strip().lower()
    tax = digits(tax_id)
    errs = []
    for label, val in [('ชื่อตามทะเบียน', legal_name), ('ชื่อที่แสดง', display_name), ('ที่อยู่', address),
                       ('จังหวัด', province), ('ชื่อผู้ติดต่อ', contact_name), ('สาขาธนาคาร', bank_branch),
                       ('ชื่อบัญชี', acct_name)]:
        if not (val or '').strip():
            errs.append('กรุณากรอก' + label)
    if not valid_tax_id(tax):
        errs.append('เลขประจำตัวผู้เสียภาษีไม่ถูกต้อง (ต้องเป็นตัวเลข 13 หลักและผ่านการตรวจหลักสุดท้าย)')
    if len(digits(branch)) != 5:
        errs.append('รหัสสาขาต้องเป็นตัวเลข 5 หลัก')
    if len(digits(postcode)) != 5:
        errs.append('รหัสไปรษณีย์ต้องเป็นตัวเลข 5 หลัก')
    if len(digits(phone)) not in (9, 10):
        errs.append('เบอร์โทรต้องเป็นตัวเลข 9–10 หลัก')
    if not EMAIL_RE.fullmatch(email):
        errs.append('รูปแบบอีเมลไม่ถูกต้อง')
    if len(pw1 or '') < 8 or pw1 != pw2:
        errs.append('รหัสผ่านต้องมีอย่างน้อย 8 ตัว และพิมพ์ยืนยันให้ตรงกัน')
    if not 10 <= len(digits(acct_no)) <= 15 or digits(acct_no) != digits(acct_no2):
        errs.append('เลขที่บัญชีต้องเป็นตัวเลข 10–15 หลัก และพิมพ์ยืนยันให้ตรงกัน')
    for fd in spec['fields']:
        if _missing(fd, details[fd['key']]):
            errs.append('กรุณากรอก' + fd['label'])
    if code == 'clinic' and details.get('applicant_is_doctor') and not (details.get('applicant_md') or '').strip():
        errs.append('กรุณากรอกเลข ว. ของผู้สมัคร (เลือกว่าจะออกตรวจเอง)')
    if book is None:
        errs.append('กรุณาแนบหน้าสมุดบัญชีธนาคาร')
    for dk, dl, req in docs:
        if req and uploads.get(dk) is None:
            errs.append('กรุณาแนบ' + dl)
    for up in [book] + list(uploads.values()):
        if up is not None and len(up.getvalue()) > MAX_DOC_BYTES:
            errs.append(f'ไฟล์ {up.name} ใหญ่เกิน 10 MB')
    if not (c_terms and c_pdpa and c_true):
        errs.append('กรุณายอมรับข้อตกลงและความยินยอมทั้ง 3 ข้อ')
    if errs:
        st.error('กรุณาแก้ไขข้อมูลต่อไปนี้\n\n' + '\n'.join('- ' + e for e in errs))
        return None

    role = spec['role']
    with core.db_session() as db:
        dup = db.execute(select(PartnerProfile.id).where(PartnerProfile.tax_id == tax,
                                                         PartnerProfile.partner_type == code,
                                                         PartnerProfile.status != 'REJECTED')).first()
        if dup:
            st.error(f'เลขผู้เสียภาษีนี้ลงทะเบียนเป็น{spec["label"]}ไว้แล้ว กรุณาเข้าสู่ระบบด้วยบัญชีเดิม')
            return None
        user = db.execute(select(core.User).where(core.User.email == email)).scalar_one_or_none()
        if user is not None and not core.verify_password(pw1, user.password_hash):
            st.error('อีเมลนี้มีบัญชีอยู่แล้ว กรุณาใช้รหัสผ่านเดิมของบัญชีนี้ หรือใช้อีเมลอื่น')
            return None
        if user is None:
            user = core.User(email=email, full_name=contact_name.strip(), password_hash=core.hash_password(pw1))
            db.add(user)
            db.flush()
        tenant = core.Tenant(slug=code.replace('_', '-') + '-' + secrets.token_hex(3), type=spec['tenant_type'],
                             name=display_name.strip(), status='PENDING_REVIEW', plan_code=spec['plan'],
                             share_pct=rule['platform_pct'], fulfillment_mode='NETWORK')
        db.add(tenant)
        db.flush()
        db.add(core.TenantMember(user_id=user.id, tenant_id=tenant.id, role_code=role))
        if code == 'solo_doctor' or (code == 'clinic' and details.get('applicant_is_doctor')):
            prov = db.execute(select(core.Provider).where(core.Provider.user_id == user.id)).scalars().first()
            if prov is None:
                prov = core.Provider(user_id=user.id, specialty=details.get('specialty') or 'เวชปฏิบัติทั่วไป',
                                     license_no=(details.get('license_no') or details.get('applicant_md') or '')[:64],
                                     license_verified=False)
                db.add(prov)
                db.flush()
            db.add(core.ProviderTenant(provider_id=prov.id, tenant_id=tenant.id,
                                       price=float(details.get('consult_price') or 500), fee_share_pct=100.0,
                                       contract_type='SOLO' if code == 'solo_doctor' else 'OWNER'))
        if code == 'pharmacy':
            db.add(core.Pharmacy(tenant_id=tenant.id, name=display_name.strip(), address=address.strip(),
                                 lat=_to_float(details.get('lat'), 13.7563), lng=_to_float(details.get('lng'), 100.5018),
                                 open_time=(details.get('open_time') or '08:00')[:5],
                                 close_time=(details.get('close_time') or '21:00')[:5], can_controlled=False))
        labels = []
        for dk, dl, _ in docs:
            if uploads.get(dk) is not None:
                _save_doc(db, tenant.id, user.id, dk, dl, uploads[dk])
                labels.append(dl)
        book_id = _save_doc(db, tenant.id, user.id, 'book_bank', EXTRA_DOCS['book_bank'], book)
        labels.append(EXTRA_DOCS['book_bank'])
        db.add(BankAccount(tenant_id=tenant.id, bank_code=bank_code, branch=bank_branch.strip(),
                           account_type=acct_type, account_name=acct_name.strip(), account_number=digits(acct_no),
                           promptpay=digits(promptpay) or None, book_doc_id=book_id, status='PENDING',
                           created_by=user.id))
        db.add(PartnerProfile(tenant_id=tenant.id, partner_type=code, entity_type=entity,
                              legal_name=legal_name.strip(), display_name=display_name.strip(), tax_id=tax,
                              branch_code=digits(branch), vat_registered=bool(vat), address=address.strip(),
                              province=province.strip(), postcode=digits(postcode), contact_name=contact_name.strip(),
                              contact_phone=phone.strip(), contact_email=email,
                              details_json=json.dumps(details, ensure_ascii=False), status='PENDING_REVIEW',
                              agreement_version=AGREEMENT_VERSION, accepted_rule_json=json.dumps(rule, ensure_ascii=False),
                              consent_at=_now(), submitted_by=user.id))
        db.add(core.KycSubmission(tenant_id=tenant.id, submitted_by=user.id,
                                  documents=json.dumps(labels, ensure_ascii=False)))
        core.audit(db, user.id, tenant.id, 'PARTNER_REGISTER', 'tenant', tenant.id, code)
        ctx = core.build_ctx(db, user.id, f'{tenant.id}|{role}')
    st.session_state['_flash'] = (True, 'ส่งใบสมัครเรียบร้อย ทีมงานจะตรวจสอบเอกสารและบัญชีธนาคารภายใน 2 วันทำการ '
                                        'ระหว่างนี้ดูสถานะได้ที่หน้านี้')
    return ctx


# =============================================================================
# 5. บัญชีพาร์ทเนอร์ของฉัน (Personal Account)
# =============================================================================
def _statement_rows(core, lines) -> list[dict]:
    out, bal = [], 0.0
    for l, e in lines:
        if l.account_code not in ('2110', '2130', '1130', '1140'):
            continue
        if l.account_code == '2110':
            bal += l.credit - l.debit
        out.append({'วันที่': core.fmt_dt(e.entry_date), 'เลขที่เอกสาร': e.entry_no,
                    'รายการ': EVENT_LABEL.get(e.event, e.event), 'คำอธิบาย': l.memo or e.memo or '',
                    'บัญชี': f'{l.account_code} {COA.get(l.account_code, "")}', 'เดบิต': l.debit, 'เครดิต': l.credit,
                    'ยอดเงินรอโอนคงเหลือ': round(bal, 2)})
    return out


def render_partner_account(core, ctx: dict) -> None:
    st.title('บัญชีและรายได้ของฉัน')
    core.show_flash()
    if ctx['role'] not in PARTNER_ROLES:
        st.info('หน้านี้สำหรับเจ้าของบัญชีพาร์ทเนอร์ (แพทย์อิสระ คลินิก ร้านยา และพาร์ทเนอร์ประเภทอื่น) '
                'แพทย์ในคลินิกดูส่วนแบ่งผ่านคลินิกที่สังกัด')
        return
    _safe_sync(core)
    with core.db_session() as db:
        tenant = db.get(core.Tenant, ctx['tenant_id'])
        ptype = TENANT_TO_PTYPE.get(tenant.type, 'solo_doctor')
        spec = PARTNER_TYPES[ptype]
        prof = db.execute(select(PartnerProfile).where(PartnerProfile.tenant_id == tenant.id)).scalars().first()
        banks = db.execute(select(BankAccount).where(BankAccount.tenant_id == tenant.id)
                           .order_by(BankAccount.created_at.desc())).scalars().all()
        wallet = partner_wallet(core, db, ctx)
        rule = effective_rule(db, ptype, tenant.id)
        summary = wallet_summary(db, wallet.id)
        ok_pay, why = can_payout(db, wallet, core.DEMO_MODE)
        vat_on, rate = vat_conf(db)
        records = db.execute(select(ServiceRecord).where(ServiceRecord.tenant_id == tenant.id)
                             .order_by(ServiceRecord.created_at.desc()).limit(200)).scalars().all()
        docs = db.execute(select(PartnerDocument.doc_type, PartnerDocument.label, PartnerDocument.filename,
                                 PartnerDocument.status, PartnerDocument.created_at)
                          .where(PartnerDocument.tenant_id == tenant.id)
                          .order_by(PartnerDocument.created_at.desc())).all()

    status = prof.status if prof else 'LEGACY'
    st.caption(f'{tenant.name} · {spec["label"]} · สถานะบัญชี: '
               + (STATUS_TH.get(status, status) if prof else 'ยังไม่ได้กรอกข้อมูลผู้ประกอบการ'))
    if status == 'PENDING_REVIEW':
        st.warning('บัญชีอยู่ระหว่างตรวจสอบเอกสาร เมื่ออนุมัติแล้วจะเปิดให้รับนัด/รับงานได้ทันที')
    elif status in ('REJECTED', 'SUSPENDED'):
        st.error('บัญชีนี้ไม่ผ่านการตรวจสอบหรือถูกระงับ' + (': ' + prof.review_note if prof.review_note else ''))
    elif not prof:
        st.info('บัญชีนี้สร้างก่อนเปิดระบบทะเบียนพาร์ทเนอร์ กรุณากรอกข้อมูลผู้ประกอบการและบัญชีธนาคารเพื่อรับโอนเงิน')

    names = ['ภาพรวมรายได้', 'รายการเดินบัญชี'] + (['บันทึกงานบริการ / เคลม'] if spec['records'] else []) + \
            ['ข้อมูลผู้ประกอบการ', 'บัญชีธนาคาร', 'ภาษีและเอกสาร']
    tabs = dict(zip(names, st.tabs(names)))

    with tabs['ภาพรวมรายได้']:
        st.info(rate_text(spec, rule) + f' · ที่มา: {rule["source"]}')
        if spec['model'] == 'EARNER':
            c = st.columns(4)
            c[0].metric('ยอดชำระรวม (Gross)', core.baht(summary['gross']))
            c[1].metric('ค่าธรรมเนียมแพลตฟอร์ม', core.baht(summary['fee']))
            c[2].metric('ภาษีหัก ณ ที่จ่าย', core.baht(summary['wht']))
            c[3].metric('รายได้สุทธิ', core.baht(summary['net']))
            c = st.columns(4)
            c[0].metric('ค้างรับ (Pending)', core.baht(wallet.pending))
            c[1].metric('พร้อมโอน (Available)', core.baht(wallet.available))
            c[2].metric('พักไว้ (On hold)', core.baht(wallet.on_hold))
            c[3].metric('โอนแล้วสะสม', core.baht(summary['paid']))
            if summary['monthly']:
                st.markdown('**รายได้สุทธิรายเดือน**')
                st.bar_chart(pd.DataFrame({'รายได้สุทธิ': summary['monthly']}))
            avail = float(max(money(wallet.available), 0.0))
            with st.form('pf_payout'):
                amount = st.number_input('ยอดที่ต้องการโอน (บาท)', min_value=0.0, max_value=avail, value=avail,
                                         step=100.0)
                go = st.form_submit_button('ขอโอนเงินเข้าบัญชีธนาคาร', type='primary', disabled=avail <= 0 or not ok_pay)
            if not ok_pay:
                st.warning(why)
            if go:
                with core.db_session() as db:
                    ok, msg = core.request_payout(db, ctx, wallet.id, amount)
                core.flash(ok, msg)
        else:
            c = st.columns(4)
            c[0].metric('ยอดเคลม/เบิกจ่ายที่บันทึก', core.baht(summary['claims']))
            c[1].metric('ค่าบริการที่เรียกเก็บ (รวม VAT)', core.baht(summary['fee']))
            c[2].metric('ภาษีที่ท่านหัก ณ ที่จ่าย', core.baht(summary['wht']))
            c[3].metric('ยอดค้างชำระ', core.baht(summary['receivable']))
            st.caption('ชำระค่าบริการตามใบแจ้งหนี้ที่แพลตฟอร์มออกให้ ทีมบัญชีบันทึกรับชำระให้เมื่อได้รับเงิน')

    with tabs['รายการเดินบัญชี']:
        rows = _statement_rows(core, summary['lines'])
        if rows:
            st.dataframe(rows, hide_index=True)
            st.download_button('ดาวน์โหลดรายการเดินบัญชี (CSV)', _csv(rows), file_name='statement.csv',
                               mime='text/csv', key='pf_stmt_csv')
        else:
            st.info('ยังไม่มีรายการ')

    if spec['records']:
        with tabs['บันทึกงานบริการ / เคลม']:
            kind = 'SERVICE' if spec['model'] == 'EARNER' else 'CLAIM'
            st.caption('บันทึกงานที่ให้บริการแล้ว ทีมงานตรวจและอนุมัติก่อนนำเข้ากระเป๋าเงิน' if kind == 'SERVICE'
                       else 'บันทึกยอดเคลม/เบิกจ่ายที่ผ่านระบบ ทีมงานตรวจแล้วออกใบแจ้งหนี้ค่าบริการ')
            with st.form('pf_record'):
                a, b = st.columns(2)
                sdate = a.date_input('วันที่ให้บริการ / วันที่เคลม', value=core.today_th(), max_value=core.today_th())
                ref = b.text_input('เลขที่อ้างอิง (ใบงาน / เลขเคลม) *', max_chars=64)
                cust = st.text_input('ผู้รับบริการ / เลขที่นัด (ไม่ต้องใส่ข้อมูลสุขภาพ)', max_chars=255)
                desc = st.text_area('รายละเอียดงาน', max_chars=1000)
                gross = st.number_input('จำนวนเงิน (บาท) *', min_value=0.0, max_value=10000000.0, step=100.0)
                send = st.form_submit_button('ส่งให้ทีมงานตรวจ', type='primary', disabled=status != 'ACTIVE')
            if kind == 'SERVICE':
                a = service_split(gross, rule)
                st.caption(f'ตัวอย่าง: ยอด {core.baht(a["gross"])} · ค่าธรรมเนียม {core.baht(a["fee"])} · '
                           f'ภาษีหัก ณ ที่จ่าย {core.baht(a["wht"])} · ท่านได้รับสุทธิ {core.baht(a["net"])}')
            else:
                a = claim_fee(gross, rule, vat_on, rate)
                st.caption(f'ตัวอย่าง: ยอดเคลม {core.baht(a["claim"])} · ค่าบริการ {core.baht(a["fee"])} · '
                           f'VAT {core.baht(a["vat"])} · หัก ณ ที่จ่าย {core.baht(a["wht"])} · '
                           f'ยอดชำระ {core.baht(a["receivable"])}')
            if status != 'ACTIVE':
                st.caption('บันทึกงานได้หลังบัญชีผ่านการอนุมัติ')
            if send:
                if not ref.strip() or gross <= 0:
                    st.error('กรุณากรอกเลขที่อ้างอิงและจำนวนเงิน')
                else:
                    with core.db_session() as db:
                        db.add(ServiceRecord(tenant_id=tenant.id, kind=kind, service_date=core.th_to_utc(sdate, '12:00'),
                                             reference_no=ref.strip(), customer_ref=cust.strip(),
                                             description=desc.strip(), gross_amount=money(gross),
                                             rule_json=json.dumps(rule, ensure_ascii=False), created_by=ctx['user_id']))
                        core.audit(db, ctx['user_id'], tenant.id, 'PF_RECORD_' + kind, 'tenant', tenant.id, ref.strip())
                    core.flash(True, 'ส่งรายการให้ทีมงานตรวจแล้ว')
            if records:
                st.dataframe([{'วันที่': core.fmt_dt(r.service_date), 'เลขอ้างอิง': r.reference_no,
                               'จำนวนเงิน': r.gross_amount, 'สถานะ': STATUS_TH.get(r.status, r.status),
                               'หมายเหตุทีมงาน': r.note or ''} for r in records], hide_index=True)

    with tabs['ข้อมูลผู้ประกอบการ']:
        if prof:
            st.dataframe([{'รายการ': k2, 'ข้อมูล': v or '-'} for k2, v in [
                ('ประเภทผู้ประกอบการ', ENTITY_TYPES.get(prof.entity_type)), ('ชื่อตามทะเบียน', prof.legal_name),
                ('เลขผู้เสียภาษี', prof.tax_id), ('สาขา', prof.branch_code),
                ('จด VAT', 'ใช่' if prof.vat_registered else 'ไม่'), ('ที่อยู่', prof.address),
                ('จังหวัด / รหัสไปรษณีย์', f'{prof.province} {prof.postcode}'),
                ('สัญญาฉบับ', prof.agreement_version), ('ยอมรับเมื่อ', core.fmt_dt(prof.consent_at))]],
                hide_index=True)
            with st.expander('ข้อมูลเฉพาะ' + spec['label']):
                det = json.loads(prof.details_json or '{}')
                st.dataframe([{'รายการ': fd['label'], 'ข้อมูล': str(det.get(fd['key'], '-'))} for fd in spec['fields']],
                             hide_index=True)
            st.caption('แก้ไขชื่อตามทะเบียน เลขผู้เสียภาษี หรือที่อยู่ กรุณาติดต่อทีมงานพร้อมเอกสาร เพื่อให้เอกสารภาษีถูกต้อง')
            with st.form('pf_contact'):
                a, b = st.columns(2)
                cn = a.text_input('ชื่อผู้ติดต่อ', value=prof.contact_name or '')
                cp = b.text_input('เบอร์โทร', value=prof.contact_phone or '')
                save = st.form_submit_button('บันทึกข้อมูลผู้ติดต่อ')
            if save:
                with core.db_session() as db:
                    p = db.get(PartnerProfile, prof.id)
                    p.contact_name, p.contact_phone, p.updated_at = cn.strip(), cp.strip(), _now()
                    core.audit(db, ctx['user_id'], tenant.id, 'PF_CONTACT_UPDATE', 'tenant', tenant.id)
                core.flash(True, 'บันทึกแล้ว')
        else:
            with st.form('pf_legacy_profile'):
                ent = st.selectbox('ประเภทผู้ประกอบการ', list(ENTITY_TYPES), format_func=ENTITY_TYPES.get,
                                   index=list(ENTITY_TYPES).index(spec['entity']))
                ln = st.text_input('ชื่อตามทะเบียน *')
                tx = st.text_input('เลขประจำตัวผู้เสียภาษี 13 หลัก *')
                br = st.text_input('รหัสสาขา', value='00000')
                vt = st.checkbox('จดทะเบียน VAT')
                ad = st.text_area('ที่อยู่ตามทะเบียน *')
                a, b = st.columns(2)
                pv = a.text_input('จังหวัด *')
                pc = b.text_input('รหัสไปรษณีย์ *')
                ok_terms = st.checkbox('ยอมรับสัญญาพาร์ทเนอร์และอัตราส่วนแบ่งรายได้ปัจจุบัน')
                go = st.form_submit_button('บันทึกข้อมูลผู้ประกอบการ', type='primary')
            if go:
                if not (ln.strip() and ad.strip() and pv.strip() and valid_tax_id(tx) and len(digits(pc)) == 5
                        and ok_terms):
                    st.error('กรุณากรอกข้อมูลให้ครบ ตรวจเลขผู้เสียภาษีและรหัสไปรษณีย์ และยอมรับสัญญา')
                else:
                    with core.db_session() as db:
                        db.add(PartnerProfile(tenant_id=tenant.id, partner_type=ptype, entity_type=ent,
                                              legal_name=ln.strip(), display_name=tenant.name, tax_id=digits(tx),
                                              branch_code=digits(br) or '00000', vat_registered=vt, address=ad.strip(),
                                              province=pv.strip(), postcode=digits(pc), contact_name=ctx['full_name'],
                                              contact_email=ctx['email'], details_json='{}',
                                              status='ACTIVE' if tenant.status == 'ACTIVE' else 'PENDING_REVIEW',
                                              agreement_version=AGREEMENT_VERSION,
                                              accepted_rule_json=json.dumps(rule, ensure_ascii=False),
                                              consent_at=_now(), submitted_by=ctx['user_id']))
                        core.audit(db, ctx['user_id'], tenant.id, 'PF_PROFILE_CREATE', 'tenant', tenant.id)
                    core.flash(True, 'บันทึกข้อมูลผู้ประกอบการแล้ว')

    with tabs['บัญชีธนาคาร']:
        if banks:
            st.dataframe([{'ธนาคาร': BANKS.get(b.bank_code, b.bank_code), 'สาขา': b.branch,
                           'ประเภท': ACCOUNT_TYPES.get(b.account_type), 'ชื่อบัญชี': b.account_name,
                           'เลขที่บัญชี': mask_account(b.account_number), 'สถานะ': STATUS_TH.get(b.status, b.status),
                           'ส่งเมื่อ': core.fmt_dt(b.created_at)} for b in banks], hide_index=True)
        else:
            st.info('ยังไม่มีบัญชีธนาคาร')
        st.caption('เพิ่มหรือเปลี่ยนบัญชีแล้ว ต้องรอทีมงานตรวจสอบก่อนใช้งาน ระหว่างนี้บัญชีเดิมที่ตรวจแล้วยังใช้รับเงินได้')
        with st.form('pf_bank_new'):
            a, b = st.columns(2)
            bc = a.selectbox('ธนาคาร', list(BANKS), format_func=lambda c: f'{BANKS[c]} ({c})')
            at = b.selectbox('ประเภทบัญชี', list(ACCOUNT_TYPES), format_func=ACCOUNT_TYPES.get)
            a, b = st.columns(2)
            bb = a.text_input('สาขา')
            an = b.text_input('ชื่อบัญชี', value=prof.legal_name if prof else '')
            a, b = st.columns(2)
            n1 = a.text_input('เลขที่บัญชี')
            n2 = b.text_input('ยืนยันเลขที่บัญชี')
            bk = st.file_uploader('หน้าสมุดบัญชี', type=UPLOAD_TYPES)
            go = st.form_submit_button('ส่งบัญชีใหม่ให้ตรวจสอบ', type='primary')
        if go:
            if not (bb.strip() and an.strip() and 10 <= len(digits(n1)) <= 15 and digits(n1) == digits(n2)
                    and bk is not None and len(bk.getvalue()) <= MAX_DOC_BYTES):
                st.error('กรุณากรอกข้อมูลให้ครบ เลขบัญชี 10–15 หลักที่ตรงกัน และแนบหน้าสมุดบัญชี (ไม่เกิน 10 MB)')
            else:
                with core.db_session() as db:
                    did = _save_doc(db, tenant.id, ctx['user_id'], 'book_bank', EXTRA_DOCS['book_bank'], bk)
                    db.add(BankAccount(tenant_id=tenant.id, bank_code=bc, branch=bb.strip(), account_type=at,
                                       account_name=an.strip(), account_number=digits(n1), book_doc_id=did,
                                       status='PENDING', created_by=ctx['user_id']))
                    core.audit(db, ctx['user_id'], tenant.id, 'PF_BANK_SUBMIT', 'tenant', tenant.id, mask_account(n1))
                core.flash(True, 'ส่งบัญชีธนาคารใหม่ให้ทีมงานตรวจสอบแล้ว')

    with tabs['ภาษีและเอกสาร']:
        form = WHT_FORM.get(prof.entity_type if prof else 'INDIVIDUAL', '-')
        yearly: dict[int, dict] = {}
        for l, e in summary['lines']:
            if e.event in ('SALE', 'SERVICE', 'REFUND') and l.account_code in ('2110', '2130'):
                y = core.to_th(e.entry_date).year + 543
                d = yearly.setdefault(y, {'income': 0.0, 'wht': 0.0})
                d['income'] += l.credit - l.debit
                if l.account_code == '2130':
                    d['wht'] += l.credit - l.debit
        if spec['model'] == 'EARNER':
            st.markdown(f'**สรุปเงินได้และภาษีหัก ณ ที่จ่าย** (ยื่นโดยแพลตฟอร์มด้วยแบบ {form})')
            if yearly:
                st.dataframe([{'ปีภาษี (พ.ศ.)': y, 'เงินได้ที่จ่าย': round(v['income'], 2),
                               'ภาษีหัก ณ ที่จ่าย': round(v['wht'], 2)} for y, v in sorted(yearly.items())],
                             hide_index=True)
                st.caption('หนังสือรับรองการหักภาษี ณ ที่จ่าย (50 ทวิ) ฉบับลงนาม ออกโดยฝ่ายบัญชีของแพลตฟอร์ม')
            else:
                st.caption('ยังไม่มีเงินได้ที่หักภาษี')
        st.markdown('**เอกสารที่ส่งไว้**')
        st.dataframe([{'เอกสาร': d.label or d.doc_type, 'ไฟล์': d.filename, 'สถานะ': STATUS_TH.get(d.status, d.status),
                       'ส่งเมื่อ': core.fmt_dt(d.created_at)} for d in docs] or [{'เอกสาร': '-'}], hide_index=True)
        with st.form('pf_doc_more'):
            dl = st.text_input('ชื่อเอกสาร')
            up = st.file_uploader('ไฟล์', type=UPLOAD_TYPES)
            go = st.form_submit_button('ส่งเอกสารเพิ่มเติม')
        if go and up is not None and dl.strip() and len(up.getvalue()) <= MAX_DOC_BYTES:
            with core.db_session() as db:
                _save_doc(db, tenant.id, ctx['user_id'], 'extra', dl.strip(), up)
            core.flash(True, 'ส่งเอกสารแล้ว')


# =============================================================================
# 6. หลังบ้าน admin
# =============================================================================
def _approve_partner(core, ctx, tid: str, action: str, note: str) -> tuple[bool, str]:
    with core.db_session() as db:
        prof = db.execute(select(PartnerProfile).where(PartnerProfile.tenant_id == tid)).scalars().first()
        tenant = db.get(core.Tenant, tid)
        if prof is None or tenant is None:
            return False, 'ไม่พบพาร์ทเนอร์'
        new = {'APPROVE': 'ACTIVE', 'REJECT': 'REJECTED', 'SUSPEND': 'SUSPENDED'}[action]
        prof.status, tenant.status = new, new
        prof.reviewed_by, prof.reviewed_at, prof.review_note = ctx['user_id'], _now(), note.strip()
        for sub in db.execute(select(core.KycSubmission).where(core.KycSubmission.tenant_id == tid,
                                                               core.KycSubmission.status == 'PENDING_REVIEW')).scalars():
            sub.status = 'APPROVED' if action == 'APPROVE' else 'REJECTED'
            sub.reviewer_id, sub.reviewed_at, sub.notes = ctx['user_id'], _now(), note.strip()
        if action == 'APPROVE':
            for pt in db.execute(select(core.ProviderTenant).where(core.ProviderTenant.tenant_id == tid)).scalars():
                prov = db.get(core.Provider, pt.provider_id)
                if prov is not None:
                    prov.license_verified = True
            db.execute(update(PartnerDocument).where(PartnerDocument.tenant_id == tid,
                                                     PartnerDocument.status == 'SUBMITTED').values(status='VERIFIED'))
        core.audit(db, ctx['user_id'], tid, 'PF_PARTNER_' + action, 'tenant', tid, note)
    return True, f'บันทึกสถานะ "{STATUS_TH[new]}" แล้ว'


def _review_bank(core, ctx, bid: str, approve: bool, note: str) -> tuple[bool, str]:
    with core.db_session() as db:
        b = db.get(BankAccount, bid)
        if b is None or b.status != 'PENDING':
            return False, 'รายการนี้ถูกจัดการไปแล้ว'
        if approve:
            db.execute(update(BankAccount).where(BankAccount.tenant_id == b.tenant_id, BankAccount.status == 'VERIFIED')
                       .values(status='INACTIVE'))
        b.status = 'VERIFIED' if approve else 'REJECTED'
        b.verified_by, b.verified_at, b.note = ctx['user_id'], _now(), note.strip()
        core.audit(db, ctx['user_id'], b.tenant_id, 'PF_BANK_' + ('VERIFY' if approve else 'REJECT'), 'tenant',
                   b.tenant_id, mask_account(b.account_number))
    return True, 'ยืนยันบัญชีธนาคารแล้ว' if approve else 'ปฏิเสธบัญชีธนาคารแล้ว'


def _review_record(core, ctx, rid: str, approve: bool, note: str) -> tuple[bool, str]:
    with core.db_session() as db:
        r = db.get(ServiceRecord, rid)
        if r is None or r.status != 'PENDING':
            return False, 'รายการนี้ถูกจัดการไปแล้ว'
        r.reviewed_by, r.reviewed_at, r.note = ctx['user_id'], _now(), note.strip()
        if not approve:
            r.status = 'REJECTED'
            core.audit(db, ctx['user_id'], r.tenant_id, 'PF_RECORD_REJECT', 'tenant', r.tenant_id, r.reference_no)
            return True, 'ปฏิเสธรายการแล้ว'
        tenant = db.get(core.Tenant, r.tenant_id)
        ptype = TENANT_TO_PTYPE.get(tenant.type)
        rule = json.loads(r.rule_json or '{}') or effective_rule(db, ptype, tenant.id)
        vat_on, rate = vat_conf(db)
        w = core.get_wallet(db, 'TENANT', tenant.id, tenant.id)
        memo = f'{r.reference_no} · {r.description or ""}'[:250]
        if r.kind == 'SERVICE':
            a = service_split(r.gross_amount, rule)
            fee_rev, vat = vat_inclusive(a['fee'], vat_on, rate)
            _post(db, 'service', r.id, 'SERVICE', r.service_date, tenant.id, w.id, ptype, a['gross'], a['fee'], vat,
                  a['wht'], memo, [('1120', a['gross'], 0, w.id, 'รับชำระค่าบริการ'),
                                   ('4110', 0, fee_rev, w.id, 'ค่าธรรมเนียมแพลตฟอร์ม'),
                                   ('2140', 0, vat, w.id, 'ภาษีขายของค่าธรรมเนียม'),
                                   ('2110', 0, a['net'], w.id, 'รายได้สุทธิพาร์ทเนอร์'),
                                   ('2130', 0, a['wht'], w.id, 'ภาษีหัก ณ ที่จ่าย')])
            core.wallet_move(db, w, 'pending', a['net'], 'SERVICE_EARNING', 'งานบริการ ' + r.reference_no, r.id)
            if a['wht'] > 0:
                core.wallet_move(db, w, 'withheld', a['wht'], 'TAX_WITHHELD', 'ภาษีหัก ณ ที่จ่าย', r.id)
        else:
            a = claim_fee(r.gross_amount, rule, vat_on, rate)
            _post(db, 'service', r.id, 'CLAIM', r.service_date, tenant.id, w.id, ptype, a['claim'], a['fee'], a['vat'],
                  a['wht'], memo, [('1130', a['receivable'], 0, w.id, 'ค่าบริการจัดการเคลมค้างรับ'),
                                   ('1140', a['wht'], 0, w.id, 'ภาษีถูกหัก ณ ที่จ่าย'),
                                   ('4120', 0, a['fee'], w.id, 'รายได้ค่าบริการจัดการเคลม'),
                                   ('2140', 0, a['vat'], w.id, 'ภาษีขาย')])
        r.status = 'APPROVED'
        core.audit(db, ctx['user_id'], tenant.id, 'PF_RECORD_APPROVE', 'tenant', tenant.id, r.reference_no)
    return True, 'อนุมัติและบันทึกบัญชีแล้ว'


def _export_rows(core, d1: date, d2: date, only_new: bool) -> tuple[list[dict], list[str]]:
    start, end = core.th_to_utc(d1, '00:00'), core.th_to_utc(d2, '00:00') + timedelta(days=1)
    with core.db_session() as db:
        q = (select(JournalLine, JournalEntry).join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
             .where(JournalEntry.entry_date >= start, JournalEntry.entry_date < end)
             .order_by(JournalEntry.entry_date, JournalEntry.entry_no, JournalLine.line_no))
        if only_new:
            q = q.where(JournalEntry.export_batch_id.is_(None))
        rows = db.execute(q).all()
        profs = {p.tenant_id: p for p in db.execute(select(PartnerProfile)).scalars()}
        tnames = dict(db.execute(select(core.Tenant.id, core.Tenant.name)).all())
    out, ids = [], []
    for l, e in rows:
        p = profs.get(l.tenant_id)
        ids.append(e.id)
        out.append({'entry_no': e.entry_no, 'entry_date': core.to_th(e.entry_date).strftime('%Y-%m-%d'),
                    'event': e.event, 'source_type': e.source_type, 'source_id': e.source_id, 'line_no': l.line_no,
                    'account_code': l.account_code, 'account_name': COA.get(l.account_code, ''),
                    'debit': l.debit, 'credit': l.credit, 'partner_tenant_id': l.tenant_id or '',
                    'partner_name': (p.legal_name if p else tnames.get(l.tenant_id, '')) or '',
                    'partner_tax_id': p.tax_id if p else '', 'partner_branch': p.branch_code if p else '',
                    'partner_type': e.partner_type or '', 'wht_form': WHT_FORM.get(p.entity_type, '') if p else '',
                    'wallet_id': l.wallet_id or '', 'memo': l.memo or ''})
    return out, sorted(set(ids))


def render_finance_admin(core, ctx: dict) -> None:
    st.caption('ทะเบียนพาร์ทเนอร์ ส่วนแบ่งรายได้ และสมุดบัญชีคู่ · ข้อมูลส่งต่อระบบบัญชีรวมผ่านเมนู "ส่งออกไประบบบัญชี"')
    _safe_sync(core)
    tabs = st.tabs(['ทะเบียนพาร์ทเนอร์', 'บัญชีธนาคารรอตรวจ', 'งานบริการ / เคลมรออนุมัติ', 'อัตราส่วนแบ่งรายได้',
                    'คำขอโอนเงิน', 'สมุดบัญชีและรายงาน', 'ส่งออกไประบบบัญชี', 'ตั้งค่าภาษีแพลตฟอร์ม'])
    ss = st.session_state

    with tabs[0]:
        flt = st.selectbox('สถานะ', ['ALL', 'PENDING_REVIEW', 'ACTIVE', 'SUSPENDED', 'REJECTED'], key='pfa_flt',
                           format_func=lambda s: 'ทั้งหมด' if s == 'ALL' else STATUS_TH[s])
        with core.db_session() as db:
            q = select(PartnerProfile).order_by(PartnerProfile.created_at.desc())
            if flt != 'ALL':
                q = q.where(PartnerProfile.status == flt)
            profs = db.execute(q).scalars().all()
        if not profs:
            st.info('ยังไม่มีพาร์ทเนอร์ในสถานะนี้')
        for p in profs:
            spec = PARTNER_TYPES.get(p.partner_type, {})
            with st.expander(f'[{STATUS_TH.get(p.status, p.status)}] {p.display_name} · {spec.get("label", "")} · '
                             f'{core.fmt_dt(p.created_at)}', expanded=p.status == 'PENDING_REVIEW'):
                det = json.loads(p.details_json or '{}')
                info = [('ชื่อตามทะเบียน', p.legal_name), ('ประเภท', ENTITY_TYPES.get(p.entity_type)),
                        ('เลขผู้เสียภาษี / สาขา', f'{p.tax_id} / {p.branch_code}'),
                        ('จด VAT', 'ใช่' if p.vat_registered else 'ไม่'), ('ที่อยู่', f'{p.address} {p.postcode}'),
                        ('ผู้ติดต่อ', f'{p.contact_name} · {p.contact_phone} · {p.contact_email}')]
                info += [(fd['label'], str(det.get(fd['key'], '-'))) for fd in spec.get('fields', [])]
                st.dataframe([{'รายการ': a, 'ข้อมูล': b or '-'} for a, b in info], hide_index=True)
                if st.button('แสดงเอกสารแนบ', key='pfa_docs_' + p.id):
                    ss['pfa_show_' + p.tenant_id] = True
                if ss.get('pfa_show_' + p.tenant_id):
                    with core.db_session() as db:
                        docs = db.execute(select(PartnerDocument).where(PartnerDocument.tenant_id == p.tenant_id)).scalars().all()
                    for d in docs:
                        st.download_button(f'⬇ {d.label} ({d.filename})', d.data or b'', file_name=d.filename or 'doc',
                                           mime=d.mime or 'application/octet-stream', key='pfa_dl_' + d.id)
                note = st.text_input('หมายเหตุผู้ตรวจ', key='pfa_note_' + p.id)
                c = st.columns(3)
                if p.status != 'ACTIVE' and c[0].button('อนุมัติ', type='primary', key='pfa_ok_' + p.id):
                    core.flash(*_approve_partner(core, ctx, p.tenant_id, 'APPROVE', note))
                if p.status == 'PENDING_REVIEW' and c[1].button('ไม่ผ่าน', key='pfa_no_' + p.id):
                    core.flash(*_approve_partner(core, ctx, p.tenant_id, 'REJECT', note))
                if p.status == 'ACTIVE' and c[2].button('ระงับบัญชี', key='pfa_sus_' + p.id):
                    core.flash(*_approve_partner(core, ctx, p.tenant_id, 'SUSPEND', note))

    with tabs[1]:
        with core.db_session() as db:
            banks = db.execute(select(BankAccount).where(BankAccount.status == 'PENDING')
                               .order_by(BankAccount.created_at)).scalars().all()
            tnames = dict(db.execute(select(core.Tenant.id, core.Tenant.name)).all())
            legal = {p.tenant_id: p.legal_name for p in db.execute(select(PartnerProfile)).scalars()}
        if not banks:
            st.success('ไม่มีบัญชีธนาคารรอตรวจ')
        for b in banks:
            with st.container(border=True):
                st.markdown(f'**{tnames.get(b.tenant_id, "-")}** · {BANKS.get(b.bank_code)} สาขา {b.branch} · '
                            f'{ACCOUNT_TYPES.get(b.account_type)}')
                st.write(f'ชื่อบัญชี: {b.account_name} · เลขที่ {b.account_number}'
                         + (f' · พร้อมเพย์ {b.promptpay}' if b.promptpay else ''))
                lg = legal.get(b.tenant_id)
                if lg and lg.strip() not in b.account_name:
                    st.warning(f'ชื่อบัญชีไม่ตรงกับชื่อผู้ประกอบการ ({lg}) กรุณาตรวจเพิ่มเติม')
                if b.book_doc_id and st.button('โหลดหน้าสมุดบัญชี', key='pfb_ld_' + b.id):
                    ss['pfb_show_' + b.id] = True
                if ss.get('pfb_show_' + b.id):
                    with core.db_session() as db:
                        d = db.get(PartnerDocument, b.book_doc_id)
                    if d is not None:
                        st.download_button('⬇ หน้าสมุดบัญชี', d.data or b'', file_name=d.filename or 'bookbank',
                                           mime=d.mime or 'application/octet-stream', key='pfb_dl_' + b.id)
                note = st.text_input('หมายเหตุ', key='pfb_note_' + b.id)
                c1, c2 = st.columns(2)
                if c1.button('ยืนยันบัญชี', type='primary', key='pfb_ok_' + b.id):
                    core.flash(*_review_bank(core, ctx, b.id, True, note))
                if c2.button('ปฏิเสธ', key='pfb_no_' + b.id):
                    core.flash(*_review_bank(core, ctx, b.id, False, note))

    with tabs[2]:
        with core.db_session() as db:
            recs = db.execute(select(ServiceRecord, core.Tenant.name).join(core.Tenant, core.Tenant.id == ServiceRecord.tenant_id)
                              .where(ServiceRecord.status == 'PENDING').order_by(ServiceRecord.created_at)).all()
        if not recs:
            st.success('ไม่มีรายการรออนุมัติ')
        for r, tname in recs:
            with st.container(border=True):
                rule = json.loads(r.rule_json or '{}')
                st.markdown(f'**{tname}** · {"งานบริการ" if r.kind == "SERVICE" else "เคลม"} {r.reference_no} · '
                            f'{core.fmt_dt(r.service_date)} · **{core.baht(r.gross_amount)}**')
                st.caption(f'{r.customer_ref or ""} · {r.description or ""} · อัตรา ณ วันบันทึก '
                           f'{rule.get("platform_pct", "-")}% / หัก ณ ที่จ่าย {rule.get("wht_pct", "-")}%')
                note = st.text_input('หมายเหตุ', key='pfr_note_' + r.id)
                c1, c2 = st.columns(2)
                if c1.button('อนุมัติและบันทึกบัญชี', type='primary', key='pfr_ok_' + r.id):
                    core.flash(*_review_record(core, ctx, r.id, True, note))
                if c2.button('ปฏิเสธ', key='pfr_no_' + r.id):
                    core.flash(*_review_record(core, ctx, r.id, False, note))

    with tabs[3]:
        with core.db_session() as db:
            current = [effective_rule(db, k) | {'code': k} for k in PARTNER_TYPES]
            history = db.execute(select(RevenueRule).order_by(RevenueRule.created_at.desc()).limit(200)).scalars().all()
            tenants = db.execute(select(core.Tenant).where(core.Tenant.type.in_(list(TENANT_TO_PTYPE)))
                                 .order_by(core.Tenant.name)).scalars().all()
        st.dataframe([{'ประเภท': PARTNER_TYPES[r['code']]['label'],
                       'รูปแบบ': 'รับรายได้' if r['model'] == 'EARNER' else 'ผู้จ่าย (ค่าบริการจัดการเคลม)',
                       '% แพลตฟอร์ม': r['platform_pct'], '% หัก ณ ที่จ่าย': r['wht_pct'], 'ที่มา': r['source'],
                       'มีผลตั้งแต่': r['effective_from'] or '-'} for r in current], hide_index=True)
        st.caption('อัตราใหม่ใช้กับธุรกรรมตั้งแต่วันที่มีผล ธุรกรรมเดิมใช้อัตราที่บันทึกไว้ ณ ตอนนั้น (snapshot) '
                   'ควรแจ้งพาร์ทเนอร์ล่วงหน้าตามสัญญาก่อนเปลี่ยนอัตรา')
        with st.form('pfa_rule'):
            st.markdown('**ตั้งอัตราตามประเภทพาร์ทเนอร์**')
            a, b, c = st.columns(3)
            code = a.selectbox('ประเภท', list(PARTNER_TYPES), format_func=lambda k: PARTNER_TYPES[k]['label'])
            pct = b.number_input('% แพลตฟอร์ม', 0.0, 100.0, 20.0, 0.5)
            wht = c.number_input('% หัก ณ ที่จ่าย', 0.0, 15.0, 3.0, 0.5)
            a, b = st.columns(2)
            eff = a.date_input('มีผลตั้งแต่', value=core.today_th())
            note = b.text_input('เหตุผล / เลขที่ประกาศ')
            save = st.form_submit_button('บันทึกอัตรา', type='primary')
        if save:
            with core.db_session() as db:
                db.add(RevenueRule(partner_type=code, platform_pct=pct, wht_pct=wht,
                                   effective_from=core.th_to_utc(eff, '00:00'), note=note, created_by=ctx['user_id']))
                if eff <= core.today_th():
                    overrides = {r.tenant_id for r in db.execute(select(RevenueRule).where(
                        RevenueRule.partner_type == code, RevenueRule.tenant_id.isnot(None))).scalars()}
                    for t in db.execute(select(core.Tenant).where(
                            core.Tenant.type == PARTNER_TYPES[code]['tenant_type'])).scalars():
                        if t.id not in overrides:
                            t.share_pct = pct
                core.audit(db, ctx['user_id'], None, 'PF_RULE_SET', 'partner_type', code,
                           f'{pct}% / WHT {wht}% / {eff.isoformat()} / {note}')
            core.flash(True, 'บันทึกอัตราแล้ว')
        if tenants:
            with st.form('pfa_override'):
                st.markdown('**ตั้งอัตราเฉพาะรายพาร์ทเนอร์ (ใช้แทนอัตราตามประเภท)**')
                tmap = {t.id: t for t in tenants}
                tid = st.selectbox('พาร์ทเนอร์', list(tmap), format_func=lambda i: f'{tmap[i].name} ({tmap[i].type})')
                a, b, c = st.columns(3)
                pct2 = a.number_input('% แพลตฟอร์ม', 0.0, 100.0, 15.0, 0.5, key='pfa_o_pct')
                wht2 = b.number_input('% หัก ณ ที่จ่าย', 0.0, 15.0, 3.0, 0.5, key='pfa_o_wht')
                eff2 = c.date_input('มีผลตั้งแต่', value=core.today_th(), key='pfa_o_eff')
                note2 = st.text_input('เหตุผล / เลขที่สัญญา', key='pfa_o_note')
                save2 = st.form_submit_button('บันทึกอัตราเฉพาะราย')
            if save2:
                t = tmap[tid]
                with core.db_session() as db:
                    db.add(RevenueRule(partner_type=TENANT_TO_PTYPE[t.type], tenant_id=t.id, platform_pct=pct2,
                                       wht_pct=wht2, effective_from=core.th_to_utc(eff2, '00:00'), note=note2,
                                       created_by=ctx['user_id']))
                    if eff2 <= core.today_th():
                        db.get(core.Tenant, t.id).share_pct = pct2
                    core.audit(db, ctx['user_id'], t.id, 'PF_RULE_OVERRIDE', 'tenant', t.id, f'{pct2}% / {wht2}%')
                core.flash(True, 'บันทึกอัตราเฉพาะรายแล้ว')
        if history:
            with st.expander('ประวัติการเปลี่ยนอัตรา'):
                st.dataframe([{'บันทึกเมื่อ': core.fmt_dt(h.created_at),
                               'ประเภท': PARTNER_TYPES.get(h.partner_type, {}).get('label', h.partner_type),
                               'เฉพาะราย': h.tenant_id[:8] if h.tenant_id else '-', '% แพลตฟอร์ม': h.platform_pct,
                               '% หัก ณ ที่จ่าย': h.wht_pct, 'มีผลตั้งแต่': core.fmt_dt(h.effective_from),
                               'เหตุผล': h.note or ''} for h in history], hide_index=True)

    with tabs[4]:
        with core.db_session() as db:
            reqs = db.execute(select(core.Payout, core.Wallet).join(core.Wallet, core.Wallet.id == core.Payout.wallet_id)
                              .where(core.Payout.status == 'REQUESTED').order_by(core.Payout.created_at)).all()
            info = []
            for po, w in reqs:
                bank = verified_bank(db, w.tenant_id) if w.tenant_id else None
                ok, why = can_payout(db, w, core.DEMO_MODE)
                info.append((po, core.party_name(db, w), bank, ok, why))
        if not info:
            st.success('ไม่มีคำขอโอนค้าง')
        for po, name, bank, ok, why in info:
            with st.container(border=True):
                st.markdown(f'**{name}** ขอโอน **{core.baht(po.amount)}** · {core.fmt_dt(po.created_at)}')
                if bank:
                    st.write(f'โอนเข้า: {BANKS.get(bank.bank_code)} สาขา {bank.branch} · {bank.account_name} · '
                             f'เลขที่ {bank.account_number}')
                else:
                    st.warning('ไม่มีบัญชีธนาคารที่ตรวจแล้ว' + (' (โหมดทดลองอนุญาตให้โอนได้)' if ok else ': ' + why))
                c1, c2 = st.columns(2)
                if c1.button('อนุมัติและโอนแล้ว', type='primary', key='pfp_ok_' + po.id, disabled=not ok):
                    with core.db_session() as db:
                        res = core.review_payout(db, ctx, po.id, True)
                    _safe_sync(core)
                    core.flash(*res)
                if c2.button('ปฏิเสธ', key='pfp_no_' + po.id):
                    with core.db_session() as db:
                        res = core.review_payout(db, ctx, po.id, False)
                    core.flash(*res)

    with tabs[5]:
        today = core.today_th()
        c1, c2, c3 = st.columns([1, 1, 1])
        d1 = c1.date_input('ตั้งแต่', value=today.replace(day=1), key='pfl_d1')
        d2 = c2.date_input('ถึง', value=today, key='pfl_d2')
        if c3.button('บันทึกรายการที่ค้างเข้าบัญชีตอนนี้'):
            core.flash(True, f'บันทึกเพิ่ม {sync_existing(core)} รายการ')
        start, end = core.th_to_utc(d1, '00:00'), core.th_to_utc(d2, '00:00') + timedelta(days=1)
        with core.db_session() as db:
            tb = db.execute(select(JournalLine.account_code, func.sum(JournalLine.debit), func.sum(JournalLine.credit))
                            .join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
                            .where(JournalEntry.entry_date >= start, JournalEntry.entry_date < end)
                            .group_by(JournalLine.account_code).order_by(JournalLine.account_code)).all()
            bal = db.execute(select(JournalLine.wallet_id, func.sum(JournalLine.credit - JournalLine.debit))
                             .where(JournalLine.account_code == '2110').group_by(JournalLine.wallet_id)).all()
            payables = []
            for wid, amt in bal:
                w = db.get(core.Wallet, wid) if wid else None
                if w is not None and abs(amt or 0) > 0.004:
                    payables.append({'พาร์ทเนอร์': core.party_name(db, w), 'ยอดค้างจ่าย': round(amt, 2)})
            wl = db.execute(select(JournalLine, JournalEntry).join(JournalEntry, JournalEntry.id == JournalLine.entry_id)
                            .where(JournalEntry.entry_date >= start, JournalEntry.entry_date < end,
                                   JournalLine.account_code.in_(['2110', '2130']),
                                   JournalEntry.event.in_(['SALE', 'SERVICE', 'REFUND']))).all()
            profs = {p.tenant_id: p for p in db.execute(select(PartnerProfile)).scalars()}
            tnames = dict(db.execute(select(core.Tenant.id, core.Tenant.name)).all())
            recent = db.execute(select(JournalEntry).order_by(JournalEntry.entry_date.desc()).limit(200)).scalars().all()
        st.subheader('งบทดลอง (ช่วงวันที่เลือก)')
        rows = [{'รหัสบัญชี': a, 'ชื่อบัญชี': COA.get(a, ''), 'เดบิต': round(d or 0, 2), 'เครดิต': round(c or 0, 2)}
                for a, d, c in tb]
        if rows:
            st.dataframe(rows, hide_index=True)
            td, tc = sum(r['เดบิต'] for r in rows), sum(r['เครดิต'] for r in rows)
            (st.success if abs(td - tc) < 0.05 else st.error)(f'รวมเดบิต {td:,.2f} · รวมเครดิต {tc:,.2f}')
        else:
            st.info('ไม่มีรายการในช่วงนี้')
        st.subheader('ยอดค้างจ่ายพาร์ทเนอร์ (บัญชี 2110 ณ ปัจจุบัน)')
        st.dataframe(payables or [{'พาร์ทเนอร์': '-', 'ยอดค้างจ่าย': 0}], hide_index=True)
        st.subheader('รายงานภาษีหัก ณ ที่จ่าย (ใช้เตรียม ภ.ง.ด.3 / ภ.ง.ด.53)')
        agg: dict[tuple, dict] = {}
        for l, e in wl:
            key = (core.to_th(e.entry_date).strftime('%Y-%m'), l.tenant_id)
            d = agg.setdefault(key, {'income': 0.0, 'wht': 0.0})
            d['income'] += l.credit - l.debit
            if l.account_code == '2130':
                d['wht'] += l.credit - l.debit
        wht_rows = []
        for (m, tid), v in sorted(agg.items()):
            if abs(v['wht']) < 0.005:
                continue
            p = profs.get(tid)
            wht_rows.append({'เดือน': m, 'ผู้มีเงินได้': p.legal_name if p else tnames.get(tid, '-'),
                             'เลขผู้เสียภาษี': p.tax_id if p else '-', 'สาขา': p.branch_code if p else '-',
                             'แบบ': WHT_FORM.get(p.entity_type, '-') if p else '-',
                             'เงินได้ที่จ่าย': round(v['income'], 2), 'ภาษีที่หัก': round(v['wht'], 2)})
        if wht_rows:
            st.dataframe(wht_rows, hide_index=True)
            st.download_button('ดาวน์โหลดรายงานภาษีหัก ณ ที่จ่าย (CSV)', _csv(wht_rows), file_name='wht_report.csv',
                               mime='text/csv', key='pfl_wht_csv')
        else:
            st.caption('ไม่มีรายการหักภาษีในช่วงนี้')
        with st.expander('สมุดรายวัน 200 รายการล่าสุด'):
            st.dataframe([{'วันที่': core.fmt_dt(e.entry_date), 'เลขที่': e.entry_no,
                           'รายการ': EVENT_LABEL.get(e.event, e.event), 'ยอด': e.gross_amount,
                           'ค่าธรรมเนียม': e.platform_fee, 'VAT': e.vat_amount, 'หัก ณ ที่จ่าย': e.wht_amount,
                           'คำอธิบาย': e.memo or '', 'ส่งออกแล้ว': 'ใช่' if e.export_batch_id else ''}
                          for e in recent], hide_index=True)
        with st.form('pfl_receipt'):
            st.markdown('**บันทึกรับชำระค่าบริการจากพาร์ทเนอร์ผู้จ่าย (ประกัน / ประกันสังคม / สปสช.)**')
            payers = [t for t in tenants_payer(core)]
            pmap = {t.id: t.name for t in payers}
            ptid = st.selectbox('พาร์ทเนอร์', list(pmap) or [''], format_func=lambda i: pmap.get(i, '-'))
            a, b = st.columns(2)
            amt = a.number_input('จำนวนเงินที่ได้รับ (บาท)', 0.0, 100000000.0, 0.0, 100.0)
            ref = b.text_input('เลขที่ใบเสร็จ / อ้างอิงธนาคาร')
            rec = st.form_submit_button('บันทึกรับชำระ')
        if rec and ptid and amt > 0:
            with core.db_session() as db:
                t = db.get(core.Tenant, ptid)
                w = core.get_wallet(db, 'TENANT', t.id, t.id)
                _post(db, 'receipt', _uid(), 'RECEIPT', _now(), t.id, w.id, TENANT_TO_PTYPE.get(t.type), amt, 0, 0, 0,
                      'รับชำระ ' + ref, [('1110', amt, 0, w.id, 'รับเงินเข้าบัญชี'),
                                         ('1130', 0, amt, w.id, 'ล้างลูกหนี้ค่าบริการ')])
                core.audit(db, ctx['user_id'], t.id, 'PF_RECEIPT', 'tenant', t.id, f'{amt} {ref}')
            core.flash(True, 'บันทึกรับชำระแล้ว')

    with tabs[6]:
        st.caption('ส่งออกรายการบัญชีคู่ให้ระบบบัญชีรวม (Back office) รูปแบบคอลัมน์คงที่ · ส่งออกแล้วกดยืนยันเพื่อล็อกชุดข้อมูล '
                   'ป้องกันการนำเข้าซ้ำ')
        today = core.today_th()
        c1, c2, c3 = st.columns(3)
        e1 = c1.date_input('ตั้งแต่', value=today.replace(day=1), key='pfe_d1')
        e2 = c2.date_input('ถึง', value=today, key='pfe_d2')
        only_new = c3.checkbox('เฉพาะรายการที่ยังไม่เคยส่งออก', value=True)
        rows, ids = _export_rows(core, e1, e2, only_new)
        td = round(sum(r['debit'] for r in rows), 2)
        tc = round(sum(r['credit'] for r in rows), 2)
        st.write(f'{len(ids)} รายการบัญชี · {len(rows)} บรรทัด · เดบิต {td:,.2f} · เครดิต {tc:,.2f}')
        if rows:
            st.dataframe(rows[:300], hide_index=True)
            fn = f'teleseven_journal_{e1.isoformat()}_{e2.isoformat()}'
            c1, c2 = st.columns(2)
            c1.download_button('ดาวน์โหลด CSV', _csv(rows), file_name=fn + '.csv', mime='text/csv', key='pfe_csv')
            payload = {'schema': 'teleseven.journal.v1', 'company': None, 'date_from': e1.isoformat(),
                       'date_to': e2.isoformat(), 'chart_of_accounts': COA, 'lines': rows}
            with core.db_session() as db:
                payload['company'] = get_settings(db)
            c2.download_button('ดาวน์โหลด JSON', json.dumps(payload, ensure_ascii=False, indent=1).encode('utf-8'),
                               file_name=fn + '.json', mime='application/json', key='pfe_json')
            if only_new and st.button('ยืนยันว่าส่งออกเข้าระบบบัญชีแล้ว (ล็อกชุดข้อมูล)', type='primary'):
                with core.db_session() as db:
                    batch = ExportBatch(created_by=ctx['user_id'], date_from=core.th_to_utc(e1, '00:00'),
                                        date_to=core.th_to_utc(e2, '00:00'), entry_count=len(ids), total_debit=td)
                    db.add(batch)
                    db.flush()
                    db.execute(update(JournalEntry).where(JournalEntry.id.in_(ids)).values(export_batch_id=batch.id))
                    core.audit(db, ctx['user_id'], None, 'PF_EXPORT_LOCK', 'export_batch', batch.id, str(len(ids)))
                core.flash(True, f'ล็อกชุดข้อมูลแล้ว {len(ids)} รายการ')
        with core.db_session() as db:
            batches = db.execute(select(ExportBatch).order_by(ExportBatch.created_at.desc()).limit(50)).scalars().all()
        if batches:
            st.markdown('**ประวัติการส่งออก**')
            st.dataframe([{'ส่งออกเมื่อ': core.fmt_dt(b.created_at), 'ชุด': b.id[:8], 'จำนวนรายการ': b.entry_count,
                           'ยอดเดบิต': b.total_debit} for b in batches], hide_index=True)
        with st.expander('รูปแบบข้อมูลสำหรับระบบบัญชีรวม (teleseven.journal.v1)'):
            st.markdown('- 1 แถว = 1 บรรทัดบัญชี · รายการเดียวกันใช้ `entry_no` เดียวกัน และเดบิตรวมเท่ากับเครดิตรวม\n'
                        '- `source_type` + `source_id` + `event` ไม่ซ้ำกัน ใช้ตรวจการนำเข้าซ้ำได้\n'
                        '- `entry_date` เป็นวันที่ตามเวลาประเทศไทย · จำนวนเงินเป็นบาท ทศนิยม 2 ตำแหน่ง\n'
                        '- `partner_tax_id` + `partner_branch` + `wht_form` ใช้ออก 50 ทวิ และยื่น ภ.ง.ด.3/53')
            st.dataframe([{'รหัส': k, 'ชื่อบัญชี': v} for k, v in COA.items()], hide_index=True)

    with tabs[7]:
        with core.db_session() as db:
            s = get_settings(db)
        with st.form('pfs_settings'):
            name = st.text_input('ชื่อนิติบุคคลผู้ให้บริการแพลตฟอร์ม', value=s['company_name'])
            a, b = st.columns([2, 1])
            tx = a.text_input('เลขประจำตัวผู้เสียภาษี', value=s['company_tax_id'])
            br = b.text_input('สาขา', value=s['company_branch'])
            addr = st.text_area('ที่อยู่', value=s['company_address'])
            a, b = st.columns(2)
            vr = a.checkbox('แพลตฟอร์มจดทะเบียนภาษีมูลค่าเพิ่ม', value=s['vat_registered'] == '1')
            rate = b.number_input('อัตรา VAT (%)', 0.0, 20.0, _to_float(s['vat_rate'], 7.0), 0.5)
            go = st.form_submit_button('บันทึกการตั้งค่า', type='primary')
        st.caption('เมื่อจด VAT: ค่าธรรมเนียมที่หักจากพาร์ทเนอร์ถือว่ารวม VAT แล้ว และค่าบริการจัดการเคลมคิด VAT เพิ่ม '
                   '· มีผลกับรายการที่บันทึกหลังจากนี้')
        if go:
            if tx.strip() and not valid_tax_id(tx):
                st.error('เลขประจำตัวผู้เสียภาษีไม่ถูกต้อง')
            else:
                with core.db_session() as db:
                    save_settings(db, {'company_name': name.strip(), 'company_tax_id': digits(tx),
                                       'company_branch': digits(br) or '00000', 'company_address': addr.strip(),
                                       'vat_registered': '1' if vr else '0', 'vat_rate': str(rate)})
                    core.audit(db, ctx['user_id'], None, 'PF_SETTINGS', 'settings', 'tax', f'VAT {vr} {rate}')
                core.flash(True, 'บันทึกการตั้งค่าแล้ว')


def tenants_payer(core) -> list:
    payer_types = [v['tenant_type'] for v in PARTNER_TYPES.values() if v['model'] == 'PAYER']
    with core.db_session() as db:
        return db.execute(select(core.Tenant).where(core.Tenant.type.in_(payer_types))
                          .order_by(core.Tenant.name)).scalars().all()