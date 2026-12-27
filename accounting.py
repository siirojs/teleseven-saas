# =============================================================================
# accounting.py — ระบบบัญชีและการเงิน (Back office) · Teleseven: Health@7/24
#
#   แดชบอร์ดผู้บริหาร   : เงินสดใช้ได้จริง รายได้สุทธิ เคลมค้างรับ ยอดรอโอน GMV สัดส่วนผู้จ่าย อายุลูกหนี้ ศูนย์แจ้งเตือน
#   เคลมรับแทน         : ตั้งเบิก → รับเงิน / จ่ายไม่เต็ม / ถูกปฏิเสธ (4910) · โอนให้พาร์ทเนอร์เฉพาะเงินที่เข้าแล้ว
#   ค่าบริการซอฟต์แวร์ : ใบแจ้งหนี้รายเดือน · รายได้รับล่วงหน้า · รับรู้รายได้ตามงวดที่ให้บริการ (TFRS 15)
#   บันทึกบัญชี        : รับโอนจาก Gateway · รับชำระ · JV ทั่วไป · กลับรายการ (ห้ามแก้/ลบย้อนหลัง)
#   สมุดบัญชีและงบ      : งบทดลอง · กำไรขาดทุน · ฐานะการเงิน · บัญชีแยกประเภท · สมุดรายวัน
#   ภาษี               : ภ.พ.30 · รายงานภาษีขาย · ภ.ง.ด.3 / ภ.ง.ด.53 · หนังสือรับรอง 50 ทวิ
#   ปิดงวด             : กระทบยอด 5 ขั้นตอน แล้วล็อกงวด
#   ส่งออก             : PEAK / FlowAccount (จับคู่รหัสบัญชีได้) และ JSON
# ใช้สมุดรายวันชุดเดียวกับ partner_finance.py
# =============================================================================
from __future__ import annotations

import html
import json
from datetime import datetime, timedelta

import altair as alt
import pandas as pd
import streamlit as st
from sqlalchemy import Boolean, Column, DateTime, Float, String, Text, func, select, update
from sqlalchemy.orm import DeclarativeBase

import partner_finance as pf
from partner_finance import COA, PAYABLE_CODES, JournalEntry as JE, JournalLine as JL, money

PAYER_TYPES = {'INS': ('บริษัทประกันสุขภาพเอกชน', '1122'), 'GOV': ('สปสช. / กองทุนประกันสังคม', '1123'),
               'CGD': ('กรมบัญชีกลาง (สวัสดิการข้าราชการ)', '1124'),
               'SELF': ('ผู้ป่วยชำระภายหลัง (Self-Pay)', '1121')}
AR_CODES = ('1121', '1122', '1123', '1124')
REV_CODES = ('4110', '4120', '4130', '4910')
GMV_EVENTS = ('SALE', 'REFUND', 'SERVICE', 'CLAIM_SUB')
CLAIM_STATUS = {'SUBMITTED': 'ส่งเบิกแล้ว รอผล', 'PAID': 'ได้รับเงินครบ', 'PARTIAL': 'ได้รับบางส่วน',
                'DENIED': 'ถูกปฏิเสธทั้งหมด'}
REVERSIBLE = ('MANUAL', 'GW_SETTLE', 'RECEIPT', 'WHT_REMIT', 'VAT_REMIT')
MANUAL_BLOCKED = PAYABLE_CODES + ('2132',)
INCOME_TYPE = {'solo_doctor': 'ม.40(6) ค่าวิชาชีพอิสระ (เวชกรรม)', 'clinic': 'ค่าบริการ', 'caregiver': 'ค่าบริการ',
               'pharmacy': 'ค่าสินค้า (ยา)', 'ambulance': 'ค่าขนส่ง', 'logistics': 'ค่าขนส่ง'}
VAT_THRESHOLD = 1_800_000.0
AGING = ['0–30 วัน', '31–60 วัน', '61–90 วัน', 'มากกว่า 90 วัน']
TH_MON = ['ม.ค.', 'ก.พ.', 'มี.ค.', 'เม.ย.', 'พ.ค.', 'มิ.ย.', 'ก.ค.', 'ส.ค.', 'ก.ย.', 'ต.ค.', 'พ.ย.', 'ธ.ค.']
STEPS = [('1', 'กระทบยอดเงินสด / Payment Gateway (1110, 1111)'),
         ('2', 'กระทบยอดลูกหนี้เคลมรับแทน (1121–1124)'),
         ('3', 'กระทบยอดเจ้าหนี้เงินรับแทนพาร์ทเนอร์ (2151–2154)'),
         ('4', 'กระทบยอดภาษีมูลค่าเพิ่ม (2141, 2142, 1160)'),
         ('5', 'กระทบยอดภาษีหัก ณ ที่จ่าย (2131, 2132)')]


# =============================================================================
# 1. ตาราง (app.py สร้างให้ใน get_db())
# =============================================================================
class ABase(DeclarativeBase):
    pass


class Claim(ABase):
    __tablename__ = 'acc_claims'
    id = Column(String(32), primary_key=True, default=pf._uid)
    claim_no = Column(String(64), unique=True, nullable=False)
    payer_type = Column(String(8), nullable=False, index=True)
    payer_name = Column(String(255))
    appointment_id = Column(String(64))
    tenant_id = Column(String(32), index=True, nullable=False)
    wallet_id = Column(String(32), index=True)
    service_date = Column(DateTime)
    amount = Column(Float, default=0.0)
    platform_pct = Column(Float, default=0.0)
    wht_pct = Column(Float, default=0.0)
    fee = Column(Float, default=0.0)          # ค่าธรรมเนียมแพลตฟอร์ม (ไม่รวม VAT)
    vat = Column(Float, default=0.0)
    wht = Column(Float, default=0.0)
    partner_net = Column(Float, default=0.0)
    status = Column(String(12), default='SUBMITTED', index=True)
    paid_amount = Column(Float, default=0.0)
    denied_amount = Column(Float, default=0.0)
    deny_reason = Column(Text)
    created_by = Column(String(32))
    created_at = Column(DateTime, default=pf._now)
    settled_by = Column(String(32))
    settled_at = Column(DateTime)


class SaasInvoice(ABase):
    __tablename__ = 'acc_saas_invoices'
    id = Column(String(32), primary_key=True, default=pf._uid)
    invoice_no = Column(String(32), unique=True, nullable=False)
    tenant_id = Column(String(32), index=True, nullable=False)
    period = Column(String(7), index=True, nullable=False)
    plan_code = Column(String(32))
    amount = Column(Float, default=0.0)
    vat = Column(Float, default=0.0)
    total = Column(Float, default=0.0)
    wht = Column(Float, default=0.0)
    status = Column(String(10), default='ISSUED', index=True)
    recognized = Column(Boolean, default=False)
    issued_at = Column(DateTime, default=pf._now)
    paid_at = Column(DateTime)
    created_by = Column(String(32))


# =============================================================================
# 2. ตัวช่วย
# =============================================================================
def th_month(key: str) -> str:
    y, m = map(int, key.split('-'))
    return f'{TH_MON[m - 1]} {y + 543}'


def month_keys(core, n: int = 18) -> list[str]:
    t = core.today_th()
    y, m, out = t.year, t.month, []
    for _ in range(n):
        out.append(f'{y}-{m:02d}')
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out


def th_date(core, dt) -> str:
    if not dt:
        return '-'
    d = core.to_th(dt)
    return d.strftime('%d/%m/') + str(d.year + 543)


def _chart(chart) -> None:
    try:
        st.altair_chart(chart, width='stretch')
    except TypeError:
        st.altair_chart(chart, use_container_width=True)


def _clean(text) -> str:
    return ' '.join(str(text or '').replace(',', ' ').split())


def tenant_wallet(core, db, tenant):
    if tenant.type == 'SOLO_DOCTOR':
        pt = db.execute(select(core.ProviderTenant).where(core.ProviderTenant.tenant_id == tenant.id)).scalars().first()
        if pt is not None:
            return core.get_wallet(db, 'PROVIDER', pt.provider_id, tenant.id)
    if tenant.type == 'PHARMACY':
        ph = db.execute(select(core.Pharmacy).where(core.Pharmacy.tenant_id == tenant.id)).scalars().first()
        if ph is not None:
            return core.get_wallet(db, 'PHARMACY', ph.id, tenant.id)
    return core.get_wallet(db, 'TENANT', tenant.id, tenant.id)


def _profiles(db) -> dict:
    return {p.tenant_id: p for p in db.execute(select(pf.PartnerProfile)).scalars()}


# =============================================================================
# 3. การบันทึกบัญชี
# =============================================================================
def claim_submit(core, ctx, tenant_id, payer_type, payer_name, claim_no, day, amount, appt_ref):
    claim_no = (claim_no or '').strip()
    if not claim_no or amount <= 0:
        return False, 'กรุณากรอกเลขที่เคลมและยอดตั้งเบิก'
    with core.db_session() as db:
        if db.execute(select(Claim.id).where(Claim.claim_no == claim_no)).first():
            return False, 'เลขที่เคลมนี้มีอยู่แล้ว'
        tenant = db.get(core.Tenant, tenant_id)
        ptype = pf.TENANT_TO_PTYPE.get(tenant.type, 'clinic')
        rule = pf.effective_rule(db, ptype, tenant.id)
        a = pf.service_split(amount, rule)
        vat_on, rate = pf.vat_conf(db)
        fee_ex, vat = pf.vat_inclusive(a['fee'], vat_on, rate)
        w = tenant_wallet(core, db, tenant)
        pay = pf.payable_code(db, core, w)
        c = Claim(claim_no=claim_no, payer_type=payer_type, payer_name=(payer_name or '').strip(),
                  appointment_id=(appt_ref or '').strip(), tenant_id=tenant.id, wallet_id=w.id,
                  service_date=core.th_to_utc(day, '12:00'), amount=money(amount), platform_pct=rule['platform_pct'],
                  wht_pct=rule['wht_pct'], fee=fee_ex, vat=vat, wht=a['wht'], partner_net=a['net'],
                  created_by=ctx['user_id'])
        db.add(c)
        db.flush()
        ar = PAYER_TYPES[payer_type][1]
        pf._post(db, 'claim', c.id, 'CLAIM_SUB', c.service_date, tenant.id, w.id, ptype, amount, a['fee'], vat,
                 a['wht'], f'ตั้งเบิก {claim_no} · {c.payer_name or PAYER_TYPES[payer_type][0]}',
                 [(ar, amount, 0, w.id, 'ลูกหนี้เคลมรับแทน'),
                  ('4110', 0, fee_ex, w.id, 'ค่าธรรมเนียมแพลตฟอร์ม'),
                  ('2142', 0, vat, w.id, 'ภาษีขายรอรับชำระ'),
                  (pay, 0, a['net'], w.id, 'เงินรับแทนพาร์ทเนอร์ (รอเงินเคลมเข้า)'),
                  ('2132', 0, a['wht'], w.id, 'ภาษีหัก ณ ที่จ่ายตั้งค้าง')])
        core.wallet_move(db, w, 'on_hold', a['net'], 'CLAIM_HOLD', 'รอเงินเคลม ' + claim_no, c.id)
        if a['wht'] > 0:
            core.wallet_move(db, w, 'withheld', a['wht'], 'TAX_WITHHELD', 'ภาษีหัก ณ ที่จ่าย (เคลม)', c.id)
        core.audit(db, ctx['user_id'], tenant.id, 'ACC_CLAIM_SUBMIT', 'claim', c.id, f'{claim_no} {amount}')
    return True, f'ตั้งเบิก {claim_no} แล้ว ยอด {core.baht(amount)} · เงินส่วนพาร์ทเนอร์พักไว้จนกว่าจะได้รับเงินเคลม'


def claim_settle(core, ctx, claim_id, paid, reason, day):
    with core.db_session() as db:
        c = db.get(Claim, claim_id)
        if c is None or c.status != 'SUBMITTED':
            return False, 'เคลมนี้ปิดไปแล้ว'
        paid = money(min(max(paid, 0.0), c.amount))
        d = round(c.amount - paid, 2)
        if d > 0 and not (reason or '').strip():
            return False, 'กรุณาระบุเหตุผลที่จ่ายไม่เต็มหรือถูกปฏิเสธ'
        w = db.get(core.Wallet, c.wallet_id)
        pay = pf.payable_code(db, core, w)
        ar = PAYER_TYPES[c.payer_type][1]
        r = d / c.amount if c.amount else 0.0
        fee_d, vat_d, wht_d = round(c.fee * r, 2), round(c.vat * r, 2), round(c.wht * r, 2)
        net_d = round(d - fee_d - vat_d - wht_d, 2)
        vat_p = round(c.vat - vat_d, 2)
        when = core.th_to_utc(day, '12:00')
        tenant = db.get(core.Tenant, c.tenant_id)
        ptype = pf.TENANT_TO_PTYPE.get(tenant.type)
        if paid > 0:
            pf._post(db, 'claim', c.id, 'CLAIM_PAY', when, c.tenant_id, w.id, ptype, paid, 0, vat_p, 0,
                     f'รับเงินเคลม {c.claim_no}',
                     [('1111', paid, 0, w.id, 'รับเงินเคลมเข้าบัญชี'), (ar, 0, paid, w.id, 'ล้างลูกหนี้เคลม'),
                      ('2142', vat_p, 0, w.id, 'ภาษีขายถึงกำหนด'), ('2141', 0, vat_p, w.id, 'ภาษีขาย')])
        if d > 0:
            pf._post(db, 'claim', c.id, 'CLAIM_DENY', when, c.tenant_id, w.id, ptype, -d, -(fee_d + vat_d), -vat_d,
                     -wht_d, f'เคลม {c.claim_no} ไม่ได้รับ {d:,.2f} บาท: {reason.strip()}',
                     [('4910', fee_d, 0, w.id, 'ปรับลดรายได้ – เคลมถูกปฏิเสธ'),
                      ('2142', vat_d, 0, w.id, 'กลับภาษีขายรอรับชำระ'),
                      (pay, net_d, 0, w.id, 'ลดเงินรับแทนพาร์ทเนอร์'),
                      ('2132', wht_d, 0, w.id, 'กลับภาษีหัก ณ ที่จ่ายตั้งค้าง'),
                      (ar, 0, d, w.id, 'ตัดลูกหนี้เคลมส่วนที่ไม่ได้รับ')])
        core.wallet_move(db, w, 'on_hold', -c.partner_net, 'CLAIM_RELEASE', 'ปิดเคลม ' + c.claim_no, c.id)
        if c.partner_net - net_d > 0:
            core.wallet_move(db, w, 'pending', round(c.partner_net - net_d, 2), 'CLAIM_EARNING',
                             'เงินเคลมเข้าแล้ว ' + c.claim_no, c.id)
        if wht_d > 0:
            core.wallet_move(db, w, 'withheld', -wht_d, 'TAX_REVERSED', 'กลับภาษีส่วนเคลมถูกปฏิเสธ', c.id)
        c.status = 'PAID' if d == 0 else ('DENIED' if paid == 0 else 'PARTIAL')
        c.paid_amount, c.denied_amount, c.deny_reason = paid, d, (reason or '').strip()
        c.settled_by, c.settled_at = ctx['user_id'], pf._now()
        core.audit(db, ctx['user_id'], c.tenant_id, 'ACC_CLAIM_' + c.status, 'claim', c.id, f'paid {paid} denied {d}')
    return True, f'ปิดเคลมแล้ว: ได้รับ {core.baht(paid)} · ไม่ได้รับ {core.baht(d)}'


def saas_issue(core, ctx, key):
    start, _ = pf.period_bounds(key)
    n = 0
    with core.db_session() as db:
        vat_on, rate = pf.vat_conf(db)
        plans = {p.code: p for p in db.execute(select(core.Plan)).scalars()}
        tenants = db.execute(select(core.Tenant).where(core.Tenant.status == 'ACTIVE',
                                                       core.Tenant.type != 'PLATFORM')).scalars().all()
        count = db.execute(select(func.count()).select_from(SaasInvoice).where(SaasInvoice.period == key)).scalar_one()
        for t in tenants:
            p = plans.get(t.plan_code or '')
            if p is None or not p.monthly_price:
                continue
            if db.execute(select(SaasInvoice.id).where(SaasInvoice.tenant_id == t.id, SaasInvoice.period == key)).first():
                continue
            count += 1
            amt = money(p.monthly_price)
            vat = round(amt * rate / 100, 2) if vat_on else 0.0
            inv = SaasInvoice(invoice_no=f'INV{key.replace("-", "")}-{count:04d}', tenant_id=t.id, period=key,
                              plan_code=p.code, amount=amt, vat=vat, total=round(amt + vat, 2), created_by=ctx['user_id'])
            db.add(inv)
            db.flush()
            pf._post(db, 'saas', inv.id, 'SAAS_INV', start, t.id, None, pf.TENANT_TO_PTYPE.get(t.type),
                     inv.total, inv.total, vat, 0, f'{inv.invoice_no} ค่าบริการ {p.name} งวด {th_month(key)}',
                     [('1126', inv.total, 0, None, 'ลูกหนี้ค่าบริการซอฟต์แวร์'),
                      ('2160', 0, amt, None, 'รายได้รับล่วงหน้า'), ('2142', 0, vat, None, 'ภาษีขายรอรับชำระ')])
            n += 1
        core.audit(db, ctx['user_id'], None, 'ACC_SAAS_ISSUE', 'period', key, str(n))
    return True, f'ออกใบแจ้งหนี้ {n} ฉบับ สำหรับงวด {th_month(key)}'


def saas_pay(core, ctx, inv_id, method, wht, day):
    with core.db_session() as db:
        inv = db.get(SaasInvoice, inv_id)
        if inv is None or inv.status != 'ISSUED':
            return False, 'ใบแจ้งหนี้นี้ชำระหรือยกเลิกไปแล้ว'
        wht = money(min(max(wht, 0.0), inv.amount))
        received = round(inv.total - wht, 2)
        tenant = db.get(core.Tenant, inv.tenant_id)
        dr_acc, w_id = '1111', None
        if method == 'OFFSET':
            w = tenant_wallet(core, db, tenant)
            if (w.available or 0.0) < received:
                return False, 'ยอดพร้อมโอนของพาร์ทเนอร์ไม่พอหักชำระ'
            dr_acc, w_id = pf.payable_code(db, core, w), w.id
            core.wallet_move(db, w, 'available', -received, 'SAAS_OFFSET', 'หักชำระ ' + inv.invoice_no, inv.id)
        pf._post(db, 'saas', inv.id, 'SAAS_PAY', core.th_to_utc(day, '12:00'), inv.tenant_id, w_id,
                 pf.TENANT_TO_PTYPE.get(tenant.type), inv.total, 0, inv.vat, wht, 'รับชำระ ' + inv.invoice_no,
                 [(dr_acc, received, 0, w_id, 'รับชำระค่าบริการซอฟต์แวร์' + (' (หักจากเงินรอโอน)' if w_id else '')),
                  ('1150', wht, 0, None, 'ภาษีถูกหัก ณ ที่จ่าย'), ('1126', 0, inv.total, None, 'ล้างลูกหนี้'),
                  ('2142', inv.vat, 0, None, 'ภาษีขายถึงกำหนด'), ('2141', 0, inv.vat, None, 'ภาษีขาย')])
        inv.status, inv.wht, inv.paid_at = 'PAID', wht, pf._now()
        core.audit(db, ctx['user_id'], inv.tenant_id, 'ACC_SAAS_PAY', 'saas_invoice', inv.id, method)
    return True, f'บันทึกรับชำระ {core.baht(received)} แล้ว'


def saas_void(core, ctx, inv_id, reason):
    with core.db_session() as db:
        inv = db.get(SaasInvoice, inv_id)
        if inv is None or inv.status != 'ISSUED' or inv.recognized:
            return False, 'ยกเลิกได้เฉพาะใบแจ้งหนี้ที่ยังไม่ชำระและยังไม่รับรู้รายได้'
        orig = db.execute(select(JE).where(JE.source_type == 'saas', JE.source_id == inv.id,
                                           JE.event == 'SAAS_INV')).scalars().first()
        if orig is not None:
            lines = db.execute(select(JL).where(JL.entry_id == orig.id)).scalars().all()
            pf._post(db, 'saas', inv.id, 'SAAS_VOID', pf._now(), inv.tenant_id, None, orig.partner_type,
                     -orig.gross_amount, -orig.platform_fee, -orig.vat_amount, 0,
                     f'ยกเลิก {inv.invoice_no}: {reason}',
                     [(l.account_code, l.credit, l.debit, l.wallet_id, 'ยกเลิกใบแจ้งหนี้') for l in lines])
        inv.status = 'VOID'
        core.audit(db, ctx['user_id'], inv.tenant_id, 'ACC_SAAS_VOID', 'saas_invoice', inv.id, reason)
    return True, 'ยกเลิกใบแจ้งหนี้แล้ว (บันทึกกลับรายการ)'


def saas_recognize(core, ctx, key) -> int:
    _, end = pf.period_bounds(key)
    when = end - timedelta(seconds=1)
    n = 0
    with core.db_session() as db:
        for inv in db.execute(select(SaasInvoice).where(SaasInvoice.period <= key, SaasInvoice.recognized.is_(False),
                                                        SaasInvoice.status != 'VOID')).scalars().all():
            pf._post(db, 'saas', inv.id, 'SAAS_REV', when, inv.tenant_id, None, None, inv.amount, 0, 0, 0,
                     f'รับรู้รายได้ {inv.invoice_no} งวด {th_month(inv.period)}',
                     [('2160', inv.amount, 0, None, 'ตัดรายได้รับล่วงหน้า'),
                      ('4120', 0, inv.amount, None, 'รายได้ค่าบริการซอฟต์แวร์')])
            inv.recognized = True
            n += 1
        if n:
            core.audit(db, ctx['user_id'], None, 'ACC_SAAS_RECOGNIZE', 'period', key, str(n))
    return n


def gateway_settle(core, ctx, day, gross, fee_incl, input_vat, ref):
    if gross <= 0 or fee_incl < 0 or fee_incl >= gross:
        return False, 'ยอดไม่ถูกต้อง'
    with core.db_session() as db:
        clearing = pf.ledger_balance(db, ('1110',))
        if gross > clearing + 0.01:
            return False, f'ยอดเกินเงินพักรับชำระคงเหลือ ({clearing:,.2f} บาท)'
        vat_on, rate = pf.vat_conf(db)
        fee_ex, vin = pf.vat_inclusive(fee_incl, input_vat and vat_on, rate)
        net = money(gross - fee_incl)
        pf._post(db, 'gateway', pf._uid(), 'GW_SETTLE', core.th_to_utc(day, '12:00'), None, None, None, gross, 0, vin,
                 0, 'รับโอนจาก Payment Gateway ' + _clean(ref),
                 [('1111', net, 0, None, 'เงินเข้าบัญชีธนาคาร'), ('5110', fee_ex, 0, None, 'ค่าธรรมเนียม Payment Gateway'),
                  ('1160', vin, 0, None, 'ภาษีซื้อ'), ('1110', 0, gross, None, 'ล้างเงินพักรับชำระ')])
        core.audit(db, ctx['user_id'], None, 'ACC_GW_SETTLE', 'gateway', ref, str(gross))
    return True, f'บันทึกรับโอน {core.baht(net)} (ค่าธรรมเนียม {core.baht(fee_incl)}) แล้ว'


def payer_receipt(core, ctx, tid, amount, ref, day):
    with core.db_session() as db:
        t = db.get(core.Tenant, tid)
        w = core.get_wallet(db, 'TENANT', t.id, t.id)
        rec = pf.ledger_balance(db, ('1125',), wallet_id=w.id)
        if rec <= 0:
            return False, 'ไม่มียอดค้างรับจากพาร์ทเนอร์รายนี้'
        amt = money(min(amount, rec))
        vat_def = -pf.ledger_balance(db, ('2142',), wallet_id=w.id)
        release = round(max(vat_def, 0.0) * min(1.0, amt / rec), 2)
        pf._post(db, 'receipt', pf._uid(), 'RECEIPT', core.th_to_utc(day, '12:00'), t.id, w.id,
                 pf.TENANT_TO_PTYPE.get(t.type), amt, 0, release, 0, 'รับชำระค่าบริการ ' + _clean(ref),
                 [('1111', amt, 0, w.id, 'รับเงินเข้าบัญชี'), ('1125', 0, amt, w.id, 'ล้างลูกหนี้ค่าบริการจัดการเคลม'),
                  ('2142', release, 0, w.id, 'ภาษีขายถึงกำหนด'), ('2141', 0, release, w.id, 'ภาษีขาย')])
        core.audit(db, ctx['user_id'], t.id, 'ACC_RECEIPT', 'tenant', t.id, f'{amt} {ref}')
    return True, f'บันทึกรับชำระ {core.baht(amt)} แล้ว'


def manual_jv(core, ctx, day, memo, lines):
    if not (memo or '').strip():
        return False, 'กรุณาระบุคำอธิบายรายการและเอกสารอ้างอิง'
    clean = []
    for code, d, c, m in lines:
        d, c = money(d), money(c)
        if not code or (d == 0 and c == 0):
            continue
        if code not in COA:
            return False, f'ไม่พบรหัสบัญชี {code}'
        if code in MANUAL_BLOCKED:
            return False, f'บัญชี {code} เป็นบัญชีคุมของระบบ กรุณาใช้เมนูเฉพาะ (โอนเงิน / เคลม / งานบริการ)'
        if d and c:
            return False, 'แต่ละบรรทัดใส่ได้เฉพาะเดบิตหรือเครดิตอย่างใดอย่างหนึ่ง'
        clean.append((code, d, c, None, m or memo))
    td, tc = round(sum(x[1] for x in clean), 2), round(sum(x[2] for x in clean), 2)
    if len(clean) < 2 or td <= 0 or abs(td - tc) > 0.005:
        return False, f'รายการไม่สมดุล (เดบิต {td:,.2f} · เครดิต {tc:,.2f})'
    with core.db_session() as db:
        je = pf._post(db, 'manual', pf._uid(), 'MANUAL', core.th_to_utc(day, '12:00'), None, None, None, td, 0, 0, 0,
                      memo.strip(), clean)
        core.audit(db, ctx['user_id'], None, 'ACC_MANUAL_JV', 'journal', je.id, memo[:200])
        no = je.entry_no
    return True, f'บันทึกรายการ {no} แล้ว'


def reverse_entry(core, ctx, entry_id, reason):
    if not (reason or '').strip():
        return False, 'กรุณาระบุเหตุผลการกลับรายการ'
    with core.db_session() as db:
        o = db.get(JE, entry_id)
        if o is None or o.event not in REVERSIBLE:
            return False, 'รายการนี้กลับรายการจากเมนูนี้ไม่ได้'
        lines = db.execute(select(JL).where(JL.entry_id == o.id).order_by(JL.line_no)).scalars().all()
        je = pf._post(db, 'reversal', o.id, 'REVERSAL', pf._now(), o.tenant_id, o.primary_wallet_id, o.partner_type,
                      -o.gross_amount, -o.platform_fee, -o.vat_amount, -o.wht_amount,
                      f'กลับรายการ {o.entry_no}: {reason.strip()}',
                      [(l.account_code, l.credit, l.debit, l.wallet_id, 'กลับรายการ ' + o.entry_no) for l in lines])
        if je is None:
            return False, 'รายการนี้ถูกกลับรายการไปแล้ว'
        core.audit(db, ctx['user_id'], o.tenant_id, 'ACC_REVERSAL', 'journal', o.id, reason)
    return True, f'กลับรายการ {o.entry_no} แล้ว'


def remit_wht(core, ctx, key, form, day):
    with core.db_session() as db:
        amt = round(sum(r['wht'] for r in wht_rows(core, db, key) if r['form'] == form), 2)
        if amt <= 0:
            return False, 'ไม่มีภาษีที่ต้องนำส่งในแบบนี้'
        je = pf._post(db, 'wht', f'{key}-{form}', 'WHT_REMIT', core.th_to_utc(day, '12:00'), None, None, None, amt, 0,
                      0, amt, f'นำส่ง {form} งวด {th_month(key)}',
                      [('2131', amt, 0, None, 'นำส่งภาษีหัก ณ ที่จ่าย'), ('1111', 0, amt, None, 'จ่ายกรมสรรพากร')])
        if je is None:
            return False, 'บันทึกนำส่งแบบนี้ของงวดนี้ไปแล้ว'
        core.audit(db, ctx['user_id'], None, 'ACC_WHT_REMIT', 'period', key, f'{form} {amt}')
    return True, f'บันทึกนำส่ง {form} {core.baht(amt)} แล้ว'


def vat_summary(db, key) -> dict:
    start, end = pf.period_bounds(key)
    out_vat = -pf.ledger_balance(db, ('2141',), start=start, end=end, exclude=('VAT_REMIT',))
    in_vat = pf.ledger_balance(db, ('1160',), start=start, end=end, exclude=('VAT_REMIT',))
    return {'output': round(out_vat, 2), 'input': round(in_vat, 2), 'net': round(out_vat - in_vat, 2),
            'deferred': round(-pf.ledger_balance(db, ('2142',), end=end), 2)}


def remit_vat(core, ctx, key, day):
    with core.db_session() as db:
        s = vat_summary(db, key)
        if s['output'] <= 0 and s['input'] <= 0:
            return False, 'ไม่มีภาษีขายหรือภาษีซื้อในงวดนี้'
        lines = [('2141', s['output'], 0, None, 'ล้างภาษีขาย'), ('1160', 0, s['input'], None, 'ล้างภาษีซื้อ')]
        lines.append(('1111', 0, s['net'], None, 'ชำระภาษีมูลค่าเพิ่ม') if s['net'] >= 0
                     else ('1170', -s['net'], 0, None, 'ภาษีซื้อเกินภาษีขาย (ขอคืน/ยกไป)'))
        je = pf._post(db, 'vat', key, 'VAT_REMIT', core.th_to_utc(day, '12:00'), None, None, None, s['output'], 0,
                      s['net'], 0, f'ยื่น ภ.พ.30 งวด {th_month(key)}', lines)
        if je is None:
            return False, 'บันทึก ภ.พ.30 ของงวดนี้ไปแล้ว'
        core.audit(db, ctx['user_id'], None, 'ACC_VAT_REMIT', 'period', key, str(s))
    return True, f'บันทึก ภ.พ.30 แล้ว ยอดสุทธิ {core.baht(s["net"])}'


# =============================================================================
# 4. รายงาน
# =============================================================================
def wht_rows(core, db, key) -> list[dict]:
    start, end = pf.period_bounds(key)
    profs = _profiles(db)
    names = dict(db.execute(select(core.Tenant.id, core.Tenant.name)).all())
    out = []
    for e in db.execute(select(JE).where(JE.event == 'PAYOUT', JE.entry_date >= start, JE.entry_date < end,
                                         JE.wht_amount > 0).order_by(JE.entry_date)).scalars():
        p = profs.get(e.tenant_id)
        ent = p.entity_type if p else ('INDIVIDUAL' if e.partner_type == 'solo_doctor' else 'JURISTIC')
        out.append({'form': pf.WHT_FORM.get(ent, '-'), 'date': th_date(core, e.entry_date), 'tenant_id': e.tenant_id,
                    'name': p.legal_name if p else names.get(e.tenant_id, '-'), 'tax_id': p.tax_id if p else '',
                    'branch': p.branch_code if p else '',
                    'address': f'{p.address} {p.province} {p.postcode}' if p else '',
                    'type': INCOME_TYPE.get(e.partner_type or '', 'ค่าบริการ'),
                    'rate': round(e.wht_amount / e.gross_amount * 100, 2) if e.gross_amount else 0.0,
                    'income': e.gross_amount, 'wht': e.wht_amount, 'ref': e.entry_no})
    return out


def output_vat_rows(core, db, key) -> list[dict]:
    start, end = pf.period_bounds(key)
    _, rate = pf.vat_conf(db)
    profs = _profiles(db)
    names = dict(db.execute(select(core.Tenant.id, core.Tenant.name)).all())
    rows = db.execute(select(JL, JE).join(JE, JE.id == JL.entry_id)
                      .where(JL.account_code == '2141', JE.entry_date >= start, JE.entry_date < end,
                             JE.event != 'VAT_REMIT').order_by(JE.entry_date, JE.entry_no)).all()
    out = []
    for l, e in rows:
        vat = round(l.credit - l.debit, 2)
        tid = l.tenant_id or e.tenant_id
        p = profs.get(tid)
        out.append({'วันที่': th_date(core, e.entry_date), 'เลขที่เอกสาร': e.entry_no,
                    'ผู้ซื้อ / ผู้รับบริการ': p.legal_name if p else names.get(tid, '-'),
                    'เลขผู้เสียภาษี': p.tax_id if p else '', 'สาขา': p.branch_code if p else '',
                    'รายการ': pf.EVENT_LABEL.get(e.event, e.event),
                    'มูลค่าสินค้า/บริการ': round(vat * 100 / rate, 2) if rate else 0.0, 'ภาษีขาย': vat})
    return out


def tb_rows(db, start, end) -> list[dict]:
    op = dict(db.execute(select(JL.account_code, func.sum(JL.debit - JL.credit)).join(JE, JE.id == JL.entry_id)
                         .where(JE.entry_date < start).group_by(JL.account_code)).all())
    mv = {a: (d, c) for a, d, c in db.execute(
        select(JL.account_code, func.sum(JL.debit), func.sum(JL.credit)).join(JE, JE.id == JL.entry_id)
        .where(JE.entry_date >= start, JE.entry_date < end).group_by(JL.account_code)).all()}
    rows = []
    for a in sorted(set(op) | set(mv)):
        o = float(op.get(a) or 0.0)
        d, c = mv.get(a, (0.0, 0.0))
        d, c = float(d or 0.0), float(c or 0.0)
        cl = o + d - c
        rows.append({'รหัสบัญชี': a, 'ชื่อบัญชี': COA.get(a, ''), 'ยอดยกมา': round(o, 2), 'เดบิตงวดนี้': round(d, 2),
                     'เครดิตงวดนี้': round(c, 2), 'คงเหลือเดบิต': round(cl, 2) if cl > 0 else 0.0,
                     'คงเหลือเครดิต': round(-cl, 2) if cl < 0 else 0.0})
    return rows


def pnl(db, start, end) -> dict:
    b = lambda codes: pf.ledger_balance(db, codes, start=start, end=end, exclude=('YEAR_END',))
    rev = {a: -b((a,)) for a in ('4110', '4120', '4130')}
    contra = b(('4910',))
    exp = {a: b((a,)) for a in COA if a.startswith('5')}
    net_rev = round(sum(rev.values()) - contra, 2)
    total_exp = round(sum(exp.values()), 2)
    return {'rev': rev, 'contra': contra, 'net_rev': net_rev, 'exp': exp, 'total_exp': total_exp,
            'profit': round(net_rev - total_exp, 2)}


def balance_sheet(db, end) -> dict:
    b = lambda codes: pf.ledger_balance(db, codes, end=end)
    assets = {a: b((a,)) for a in COA if a.startswith('1')}
    liab = {a: -b((a,)) for a in COA if a.startswith('2')}
    earnings = -b(tuple(a for a in COA if a[0] in '45'))
    equity = {'3100': -b(('3100',)), '3200': -b(('3200',)), 'CY': round(earnings, 2)}
    return {'assets': assets, 'liab': liab, 'equity': equity, 'ta': round(sum(assets.values()), 2),
            'tl': round(sum(liab.values()), 2), 'te': round(sum(equity.values()), 2)}


def cert_html(company: dict, payee: dict, rows: list[dict], form: str, scope: str) -> str:
    e = html.escape
    body = ''
    for r in rows:
        body += (f'<tr><td>{e(r["type"])}</td><td>{e(r["date"])}</td><td class="n">{r["income"]:,.2f}</td>'
                 f'<td class="n">{r["wht"]:,.2f}</td></tr>')
    ti, tw = sum(r['income'] for r in rows), sum(r['wht'] for r in rows)
    css = ('body{font-family:Sarabun,"TH Sarabun New",Tahoma,sans-serif;max-width:820px;margin:24px auto;font-size:15px}'
           'table{width:100%;border-collapse:collapse}td,th{border:1px solid #333;padding:6px}.n{text-align:right}'
           '.box{border:1px solid #333;padding:10px;margin:8px 0}')
    return ('<!DOCTYPE html><html lang="th"><head><meta charset="utf-8"><title>หนังสือรับรองการหักภาษี ณ ที่จ่าย</title>'
            f'<style>{css}</style></head><body>'
            '<h2 style="text-align:center">หนังสือรับรองการหักภาษี ณ ที่จ่าย<br>'
            '<small>ตามมาตรา 50 ทวิ แห่งประมวลรัษฎากร</small></h2>'
            f'<p>ช่วงการจ่ายเงิน: {e(scope)}</p>'
            f'<div class="box"><b>ผู้มีหน้าที่หักภาษี ณ ที่จ่าย:</b> {e(company.get("company_name") or "-")}<br>'
            f'เลขประจำตัวผู้เสียภาษีอากร {e(company.get("company_tax_id") or "-")} สาขา '
            f'{e(company.get("company_branch") or "00000")}<br>ที่อยู่ {e(company.get("company_address") or "-")}</div>'
            f'<div class="box"><b>ผู้ถูกหักภาษี ณ ที่จ่าย:</b> {e(payee["name"])}<br>'
            f'เลขประจำตัวผู้เสียภาษีอากร {e(payee["tax_id"] or "-")} สาขา {e(payee["branch"] or "-")}<br>'
            f'ที่อยู่ {e(payee["address"] or "-")}</div>'
            f'<p>ลำดับที่ ............ ในแบบ ☑ {e(form)}</p>'
            '<table><tr><th>ประเภทเงินได้ที่จ่าย</th><th>วันที่จ่าย</th><th>จำนวนเงินที่จ่าย</th>'
            f'<th>ภาษีที่หักและนำส่งไว้</th></tr>{body}<tr><th colspan="2">รวม</th>'
            f'<th class="n">{ti:,.2f}</th><th class="n">{tw:,.2f}</th></tr></table>'
            '<p>รวมเงินภาษีที่หักนำส่ง (ตัวอักษร) ..............................................................</p>'
            '<p>ผู้จ่ายเงิน ☑ หัก ณ ที่จ่าย</p>'
            '<p style="margin-top:48px;text-align:right">ลงชื่อ ........................................ ผู้จ่ายเงิน<br>'
            'วันที่ออกหนังสือรับรอง ..................................</p>'
            '<p style="font-size:12px">คำเตือน: ผู้มีหน้าที่ออกหนังสือรับรองการหักภาษี ณ ที่จ่าย ฝ่าฝืนไม่ปฏิบัติตามมาตรา 50 ทวิ '
            'แห่งประมวลรัษฎากร ต้องรับโทษทางอาญาตามมาตรา 35 แห่งประมวลรัษฎากร</p></body></html>')


# =============================================================================
# 5. แดชบอร์ดผู้บริหาร
# =============================================================================
def render_dashboard(core) -> None:
    today = core.today_th()
    c1, c2, _ = st.columns([1, 1, 2])
    d1 = c1.date_input('ตั้งแต่', value=today.replace(day=1), key='acd_d1')
    d2 = c2.date_input('ถึง', value=today, key='acd_d2')
    if d2 < d1:
        st.error('ช่วงวันที่ไม่ถูกต้อง')
        return
    start, end = core.th_to_utc(d1, '00:00'), core.th_to_utc(d2, '00:00') + timedelta(days=1)
    pstart = start - (end - start)
    k12 = month_keys(core, 12)[::-1]
    s12, _ = pf.period_bounds(k12[0])
    since = min(s12, pstart)
    cur_start, _ = pf.period_bounds(month_keys(core, 1)[0])
    with core.db_session() as db:
        b = lambda codes, **kw: pf.ledger_balance(db, codes, exclude=('YEAR_END',), **kw)
        cash = b(('1110', '1111'))
        payables = -b(PAYABLE_CODES)
        tax_due = -b(('2131', '2132', '2141')) - b(('1160',))
        avail = round(cash - payables - max(tax_due, 0.0), 2)
        rev, rev_prev = -b(REV_CODES, start=start, end=end), -b(REV_CODES, start=pstart, end=start)
        claims_ar, other_ar, deferred = b(AR_CODES), b(('1125', '1126')), -b(('2160',))
        req_n, req_sum = db.execute(select(func.count(), func.coalesce(func.sum(core.Payout.amount), 0.0))
                                    .where(core.Payout.status == 'REQUESTED')).one()
        gmv_e = db.execute(select(JE.entry_date, JE.gross_amount, JE.event, JE.source_id)
                           .where(JE.event.in_(GMV_EVENTS), JE.entry_date >= since)).all()
        rev_l = db.execute(select(JL.debit, JL.credit, JE.entry_date, JE.partner_type).join(JE, JE.id == JL.entry_id)
                           .where(JL.account_code.in_(REV_CODES), JE.entry_date >= since,
                                  JE.event != 'YEAR_END')).all()
        claims = db.execute(select(Claim)).scalars().all()
        tnames = dict(db.execute(select(core.Tenant.id, core.Tenant.name)).all())
        banks_p = db.execute(select(func.count()).select_from(pf.BankAccount).where(pf.BankAccount.status == 'PENDING')).scalar_one()
        kyc_p = db.execute(select(func.count()).select_from(pf.PartnerProfile)
                           .where(pf.PartnerProfile.status == 'PENDING_REVIEW')).scalar_one()
        saas_over = db.execute(select(func.count(), func.coalesce(func.sum(SaasInvoice.total), 0.0))
                               .where(SaasInvoice.status == 'ISSUED',
                                      SaasInvoice.issued_at < pf._now() - timedelta(days=30))).one()
        prev_key = month_keys(core, 2)[1]
        prev_per = db.get(pf.AcctPeriod, prev_key)
        prev_chk = json.loads(prev_per.checklist_json) if prev_per and prev_per.checklist_json else {}
        wht_unpaid = -b(('2131',), end=cur_start)
        vat_on, _ = pf.vat_conf(db)
        rev12 = -b(REV_CODES, start=pf._now() - timedelta(days=365))
        total_bal = round(float(db.execute(select(func.coalesce(func.sum(JL.debit - JL.credit), 0.0))).scalar_one()), 2)
        unexported = db.execute(select(func.count()).select_from(JE).where(JE.export_batch_id.is_(None))).scalar_one()

    gmv = sum(g for d, g, _, _ in gmv_e if start <= d < end)
    gmv_prev = sum(g for d, g, _, _ in gmv_e if pstart <= d < start)
    take = (rev / gmv * 100) if gmv else 0.0

    st.markdown('#### 1 · ตัวชี้วัดหลัก')
    k = st.columns(4)
    k[0].metric('เงินสดสุทธิที่ใช้ได้จริง', core.baht(avail),
                help=f'เงินสดและเงินพัก Gateway {cash:,.2f} − เงินรับแทนพาร์ทเนอร์ {payables:,.2f} − ภาษีค้างนำส่ง '
                     f'{max(tax_due, 0):,.2f}')
    k[1].metric('รายได้สุทธิของแพลตฟอร์ม', core.baht(rev), delta=f'{rev - rev_prev:,.2f} เทียบช่วงก่อน',
                help='4110 + 4120 + 4130 − 4910 (ไม่รวมเงินรับแทน)')
    k[2].metric('ยอดเคลมค้างรับ', core.baht(claims_ar), help='ลูกหนี้ 1121–1124')
    k[3].metric('ยอดรอโอนจ่ายพาร์ทเนอร์', core.baht(payables),
                help=f'เจ้าหนี้เงินรับแทน 2151–2154 · คำขอโอนรออนุมัติ {req_n} รายการ {req_sum:,.2f} บาท')
    k = st.columns(4)
    k[0].metric('มูลค่าธุรกรรม (GMV)', core.baht(gmv), delta=f'{gmv - gmv_prev:,.2f} เทียบช่วงก่อน')
    k[1].metric('Take rate', f'{take:.2f}%')
    k[2].metric('รายได้รับล่วงหน้า (SaaS)', core.baht(deferred))
    k[3].metric('ลูกหนี้ค่าบริการอื่น', core.baht(other_ar), help='1125 ค่าจัดการเคลม + 1126 ค่าบริการซอฟต์แวร์')

    st.markdown('#### 2 · วิเคราะห์รายได้')
    monthly = {key: {'gmv': 0.0, 'rev': 0.0} for key in k12}
    for d, g, _, _ in gmv_e:
        key = pf.period_key(d)
        if key in monthly:
            monthly[key]['gmv'] += g
    by_ptype: dict[str, float] = {}
    for dr, cr, d, pt in rev_l:
        key = pf.period_key(d)
        if key in monthly:
            monthly[key]['rev'] += cr - dr
        if start <= d < end:
            label = pf.PARTNER_TYPES.get(pt or '', {}).get('label', 'ค่าบริการซอฟต์แวร์ / อื่น ๆ')
            by_ptype[label] = by_ptype.get(label, 0.0) + cr - dr
    mdf = pd.DataFrame([{'month': th_month(key), 'series': s, 'amount': round(v[f], 2)}
                        for key, v in monthly.items() for s, f in (('GMV', 'gmv'), ('รายได้สุทธิ', 'rev'))])
    g1, g2 = st.columns([3, 2])
    with g1:
        st.caption('GMV เทียบรายได้สุทธิของแพลตฟอร์ม (12 เดือน)')
        _chart(alt.Chart(mdf).mark_line(point=True).encode(
            x=alt.X('month:N', sort=None, title=None), y=alt.Y('amount:Q', title='บาท'),
            color=alt.Color('series:N', title=None, scale=alt.Scale(range=['#4B2FD6', '#2E9E62'])),
            tooltip=['month:N', 'series:N', alt.Tooltip('amount:Q', format=',.2f')]).properties(height=300))
    cmap = {c.id: c.payer_type for c in claims}
    mix: dict[str, float] = {}
    for d, g, ev, sid in gmv_e:
        if start <= d < end:
            label = PAYER_TYPES[cmap[sid]][0] if ev == 'CLAIM_SUB' and sid in cmap else 'ผู้ป่วยชำระผ่านแพลตฟอร์ม'
            mix[label] = mix.get(label, 0.0) + g
    with g2:
        st.caption('สัดส่วนรายได้ตามแหล่งเงิน (Payer mix)')
        mix_rows = [{'payer': a, 'amount': round(v, 2)} for a, v in mix.items() if v > 0]
        if mix_rows:
            _chart(alt.Chart(pd.DataFrame(mix_rows)).mark_arc(innerRadius=60).encode(
                theta='amount:Q', color=alt.Color('payer:N', title=None, legend=alt.Legend(orient='bottom')),
                tooltip=['payer:N', alt.Tooltip('amount:Q', format=',.2f')]).properties(height=300))
        else:
            st.info('ยังไม่มีธุรกรรมในช่วงนี้')
    if by_ptype:
        st.caption('รายได้สุทธิของแพลตฟอร์มแยกตามประเภทพาร์ทเนอร์')
        _chart(alt.Chart(pd.DataFrame([{'type': a, 'amount': round(v, 2)} for a, v in by_ptype.items()]))
               .mark_bar(color='#4B2FD6', cornerRadiusEnd=4).encode(
                   x=alt.X('amount:Q', title='บาท'), y=alt.Y('type:N', sort='-x', title=None),
                   tooltip=['type:N', alt.Tooltip('amount:Q', format=',.2f')]).properties(height=220))

    st.markdown('#### 3 · อายุลูกหนี้เคลม (Claims Aging)')
    open_claims = [c for c in claims if c.status == 'SUBMITTED']
    aging = {p: [0.0] * 4 for p in PAYER_TYPES}
    detail = []
    for c in open_claims:
        age = (today - core.to_th(c.service_date).date()).days
        i = 0 if age <= 30 else 1 if age <= 60 else 2 if age <= 90 else 3
        aging[c.payer_type][i] += c.amount
        detail.append({'เลขที่เคลม': c.claim_no, 'ผู้จ่าย': c.payer_name or PAYER_TYPES[c.payer_type][0],
                       'ผู้ให้บริการ': tnames.get(c.tenant_id, '-'), 'วันที่ให้บริการ': th_date(core, c.service_date),
                       'อายุ (วัน)': age, 'ยอด': c.amount})
    arows = [{'ผู้จ่าย': PAYER_TYPES[p][0], **{AGING[i]: round(v[i], 2) for i in range(4)}, 'รวม': round(sum(v), 2)}
             for p, v in aging.items() if sum(v) > 0]
    if arows:
        st.dataframe(arows, hide_index=True)
        with st.expander(f'รายละเอียดเคลมค้างรับ ({len(detail)} รายการ)'):
            st.dataframe(sorted(detail, key=lambda x: -x['อายุ (วัน)']), hide_index=True)
    else:
        st.success('ไม่มีเคลมค้างรับ')

    st.markdown('#### 4 · ศูนย์แจ้งเตือน (Exception Center)')
    alerts = []
    denied = [c for c in claims if c.status in ('DENIED', 'PARTIAL') and c.settled_at and start <= c.settled_at < end]
    if denied:
        alerts.append(('warning', f'เคลมถูกปฏิเสธ / จ่ายไม่เต็ม {len(denied)} รายการ รวม '
                                  f'{sum(c.denied_amount for c in denied):,.2f} บาท'))
    if abs(total_bal) > 0.01:
        alerts.append(('error', f'สมุดบัญชีไม่สมดุล ผลต่าง {total_bal:,.2f} บาท กรุณาตรวจสอบทันที'))
    if not vat_on and rev12 >= VAT_THRESHOLD:
        alerts.append(('error', f'รายได้ 12 เดือนล่าสุด {rev12:,.2f} บาท เกิน 1.8 ล้านบาท ต้องจดทะเบียนภาษีมูลค่าเพิ่ม'))
    elif not vat_on and rev12 >= VAT_THRESHOLD * 0.8:
        alerts.append(('warning', f'รายได้ 12 เดือนล่าสุด {rev12:,.2f} บาท ใกล้เกณฑ์จด VAT 1.8 ล้านบาท'))
    if wht_unpaid > 0.01 and today.day > 7:
        alerts.append(('warning', f'ภาษีหัก ณ ที่จ่ายงวดก่อนยังไม่บันทึกนำส่ง {wht_unpaid:,.2f} บาท'))
    if (prev_per is None or prev_per.status != 'CLOSED') and today.day > 15:
        alerts.append(('warning', f'งวด {th_month(prev_key)} ยังไม่ปิด (กระทบยอดแล้ว '
                                  f'{sum(1 for s, _ in STEPS if prev_chk.get(s, {}).get("ok"))}/5 ขั้น)'))
    if req_n:
        alerts.append(('info', f'คำขอโอนเงินรออนุมัติ {req_n} รายการ {req_sum:,.2f} บาท'))
    if banks_p or kyc_p:
        alerts.append(('info', f'บัญชีธนาคารรอตรวจ {banks_p} · พาร์ทเนอร์รอตรวจเอกสาร {kyc_p}'))
    if saas_over[0]:
        alerts.append(('warning', f'ใบแจ้งหนี้ค่าบริการซอฟต์แวร์ค้างชำระเกิน 30 วัน {saas_over[0]} ฉบับ '
                                  f'{saas_over[1]:,.2f} บาท'))
    if unexported:
        alerts.append(('info', f'รายการบัญชีที่ยังไม่ส่งออกไปโปรแกรมบัญชี {unexported} รายการ'))
    if not alerts:
        st.success('ไม่มีรายการผิดปกติ')
    for level, text in alerts:
        getattr(st, level)(text)
    if denied:
        with st.expander('รายละเอียดเคลมถูกปฏิเสธ (Denied claims)'):
            st.dataframe([{'เลขที่เคลม': c.claim_no, 'ผู้จ่าย': c.payer_name or PAYER_TYPES[c.payer_type][0],
                           'ผู้ให้บริการ': tnames.get(c.tenant_id, '-'), 'ยอดเบิก': c.amount, 'ได้รับ': c.paid_amount,
                           'ไม่ได้รับ': c.denied_amount, 'เหตุผล': c.deny_reason or ''} for c in denied], hide_index=True)


# =============================================================================
# 6. หน้าจอการทำงาน
# =============================================================================
def render_claims(core, ctx) -> None:
    st.caption('เคลมที่แพลตฟอร์มเบิกแทนคลินิก/แพทย์จากประกัน สปสช. ประกันสังคม หรือกรมบัญชีกลาง · '
               'เงินส่วนพาร์ทเนอร์พักไว้จนกว่าได้รับเงินจริง · ยอดที่ไม่ได้รับลงบัญชี 4910 และลดเงินรับแทนตามสัดส่วน')
    with core.db_session() as db:
        provs = db.execute(select(core.Tenant).where(core.Tenant.type.in_(['SOLO_DOCTOR', 'CLINIC', 'CAREGIVER']),
                                                     core.Tenant.status == 'ACTIVE').order_by(core.Tenant.name)).scalars().all()
        claims = db.execute(select(Claim).order_by(Claim.created_at.desc()).limit(300)).scalars().all()
        tnames = dict(db.execute(select(core.Tenant.id, core.Tenant.name)).all())
    if provs:
        tmap = {t.id: t for t in provs}
        with st.form('acc_claim_new'):
            a, b = st.columns(2)
            tid = a.selectbox('ผู้ให้บริการ', list(tmap), format_func=lambda i: tmap[i].name)
            ptype = b.selectbox('ผู้จ่ายเงิน (สิทธิการรักษา)', list(PAYER_TYPES), format_func=lambda k: PAYER_TYPES[k][0])
            a, b = st.columns(2)
            payer = a.text_input('ชื่อผู้จ่าย (เช่น ชื่อบริษัทประกัน / สปสช. เขต)')
            no = b.text_input('เลขที่เคลม / เลขอ้างอิงการเบิก *')
            a, b, c = st.columns(3)
            day = a.date_input('วันที่ให้บริการ', value=core.today_th(), max_value=core.today_th())
            amt = b.number_input('ยอดตั้งเบิก (บาท) *', 0.0, 10000000.0, 0.0, 100.0)
            appt = c.text_input('รหัสนัดหมาย (ถ้ามี)')
            go = st.form_submit_button('ตั้งเบิกและบันทึกบัญชี', type='primary')
        if go:
            core.flash(*claim_submit(core, ctx, tid, ptype, payer, no, day, amt, appt))
    else:
        st.info('ยังไม่มีผู้ให้บริการที่เปิดใช้งาน')
    open_c = [c for c in claims if c.status == 'SUBMITTED']
    st.markdown(f'**เคลมรอผล ({len(open_c)})**')
    for c in open_c:
        with st.expander(f'{c.claim_no} · {tnames.get(c.tenant_id, "-")} · {PAYER_TYPES[c.payer_type][0]} · '
                         f'{core.baht(c.amount)}'):
            st.caption(f'ค่าธรรมเนียม {c.fee:,.2f} + VAT {c.vat:,.2f} · หัก ณ ที่จ่าย {c.wht:,.2f} · '
                       f'พาร์ทเนอร์ได้สุทธิ {c.partner_net:,.2f}')
            with st.form('acc_cs_' + c.id):
                a, b = st.columns(2)
                paid = a.number_input('ยอดที่ได้รับจริง (บาท)', 0.0, float(c.amount), float(c.amount), 100.0)
                day = b.date_input('วันที่ได้รับเงิน / แจ้งผล', value=core.today_th())
                reason = st.text_input('เหตุผลกรณีจ่ายไม่เต็มหรือถูกปฏิเสธ')
                go = st.form_submit_button('บันทึกผลการเบิก', type='primary')
            if go:
                core.flash(*claim_settle(core, ctx, c.id, paid, reason, day))
    if claims:
        with st.expander('ประวัติเคลมทั้งหมด'):
            st.dataframe([{'เลขที่เคลม': c.claim_no, 'ผู้ให้บริการ': tnames.get(c.tenant_id, '-'),
                           'ผู้จ่าย': PAYER_TYPES[c.payer_type][0], 'วันที่ให้บริการ': th_date(core, c.service_date),
                           'ยอดเบิก': c.amount, 'ได้รับ': c.paid_amount, 'ไม่ได้รับ': c.denied_amount,
                           'สถานะ': CLAIM_STATUS.get(c.status, c.status), 'เหตุผล': c.deny_reason or ''}
                          for c in claims], hide_index=True)


def render_saas(core, ctx) -> None:
    st.caption('ค่าบริการซอฟต์แวร์รายเดือนตามแพ็กเกจของพาร์ทเนอร์ · ออกใบแจ้งหนี้ต้นงวดเป็นรายได้รับล่วงหน้า (2160) · '
               'รับรู้เป็นรายได้ 4120 เมื่อสิ้นงวดที่ให้บริการ (TFRS 15)')
    key = st.selectbox('งวดบริการ', month_keys(core, 12), format_func=th_month, key='acs_key')
    c1, c2 = st.columns(2)
    if c1.button('ออกใบแจ้งหนี้ทุกพาร์ทเนอร์ที่มีแพ็กเกจ', type='primary', key='acs_issue'):
        core.flash(*saas_issue(core, ctx, key))
    if c2.button('รับรู้รายได้ถึงงวดนี้', key='acs_rec'):
        core.flash(True, f'รับรู้รายได้ {saas_recognize(core, ctx, key)} ใบแจ้งหนี้')
    with core.db_session() as db:
        invs = db.execute(select(SaasInvoice).where(SaasInvoice.period == key).order_by(SaasInvoice.invoice_no)).scalars().all()
        tnames = dict(db.execute(select(core.Tenant.id, core.Tenant.name)).all())
    if not invs:
        st.info('ยังไม่มีใบแจ้งหนี้ในงวดนี้')
        return
    st.dataframe([{'เลขที่': i.invoice_no, 'พาร์ทเนอร์': tnames.get(i.tenant_id, '-'), 'แพ็กเกจ': i.plan_code,
                   'ค่าบริการ': i.amount, 'VAT': i.vat, 'รวม': i.total, 'หัก ณ ที่จ่าย': i.wht,
                   'สถานะ': {'ISSUED': 'รอชำระ', 'PAID': 'ชำระแล้ว', 'VOID': 'ยกเลิก'}.get(i.status, i.status),
                   'รับรู้รายได้': 'แล้ว' if i.recognized else '-'} for i in invs], hide_index=True)
    unpaid = {i.id: i for i in invs if i.status == 'ISSUED'}
    if unpaid:
        with st.form('acs_pay'):
            iid = st.selectbox('ใบแจ้งหนี้ที่รับชำระ', list(unpaid),
                               format_func=lambda x: f'{unpaid[x].invoice_no} · {tnames.get(unpaid[x].tenant_id, "-")} · '
                                                     f'{unpaid[x].total:,.2f}')
            a, b, c = st.columns(3)
            method = a.selectbox('วิธีรับชำระ', ['BANK', 'OFFSET'],
                                 format_func=lambda m: 'โอนเข้าบัญชี' if m == 'BANK' else 'หักจากเงินรอโอนของพาร์ทเนอร์')
            wht = b.number_input('ภาษีที่พาร์ทเนอร์หัก ณ ที่จ่าย (บาท)', 0.0, 1000000.0, 0.0, 10.0,
                                 help='นิติบุคคลที่จ่ายค่าบริการต้องหัก 3% ของค่าบริการก่อน VAT')
            day = c.date_input('วันที่รับชำระ', value=core.today_th())
            pay = st.form_submit_button('บันทึกรับชำระ', type='primary')
        if pay:
            core.flash(*saas_pay(core, ctx, iid, method, wht, day))
        with st.form('acs_void'):
            vid = st.selectbox('ใบแจ้งหนี้ที่ต้องการยกเลิก', list(unpaid), format_func=lambda x: unpaid[x].invoice_no)
            reason = st.text_input('เหตุผล')
            void = st.form_submit_button('ยกเลิกใบแจ้งหนี้')
        if void:
            core.flash(*saas_void(core, ctx, vid, reason))


def render_postings(core, ctx) -> None:
    t1, t2, t3, t4 = st.tabs(['รับโอนจาก Payment Gateway', 'รับชำระจากพาร์ทเนอร์ผู้จ่าย', 'บันทึกบัญชีทั่วไป (JV)',
                              'กลับรายการ'])
    with t1:
        with core.db_session() as db:
            clearing = pf.ledger_balance(db, ('1110',))
        st.caption(f'เงินพักรับชำระ (1110) คงเหลือ {clearing:,.2f} บาท · บันทึกเมื่อ Gateway โอนเงินเข้าบัญชีธนาคาร')
        with st.form('acp_gw'):
            a, b = st.columns(2)
            day = a.date_input('วันที่เงินเข้าบัญชี', value=core.today_th())
            ref = b.text_input('เลขที่รายงานการโอน (Settlement report)')
            a, b = st.columns(2)
            gross = a.number_input('ยอดรับชำระที่ตัดจากเงินพัก (บาท)', 0.0, 100000000.0, 0.0, 100.0)
            fee = b.number_input('ค่าธรรมเนียม Gateway รวม VAT (บาท)', 0.0, 10000000.0, 0.0, 10.0)
            ivat = st.checkbox('มีใบกำกับภาษีค่าธรรมเนียม (ขอเครดิตภาษีซื้อ)', value=True)
            go = st.form_submit_button('บันทึก', type='primary')
        if go:
            core.flash(*gateway_settle(core, ctx, day, gross, fee, ivat, ref))
    with t2:
        payers = pf.tenants_payer(core)
        if not payers:
            st.info('ยังไม่มีพาร์ทเนอร์ผู้จ่าย')
        else:
            pmap = {t.id: t.name for t in payers}
            with st.form('acp_rcpt'):
                tid = st.selectbox('พาร์ทเนอร์', list(pmap), format_func=pmap.get)
                a, b, c = st.columns(3)
                amt = a.number_input('จำนวนเงินที่ได้รับ (บาท)', 0.0, 100000000.0, 0.0, 100.0)
                ref = b.text_input('เลขที่ใบเสร็จ / อ้างอิงธนาคาร')
                day = c.date_input('วันที่รับเงิน', value=core.today_th())
                go = st.form_submit_button('บันทึกรับชำระ', type='primary')
            if go:
                core.flash(*payer_receipt(core, ctx, tid, amt, ref, day))
    with t3:
        st.caption('ใช้บันทึกค่าใช้จ่าย ทุน หรือรายการปรับปรุงที่ไม่มีเมนูเฉพาะ · บัญชีคุมของระบบ (2151–2154, 2132) '
                   'บันทึกจากเมนูนี้ไม่ได้ · ต้องแนบเอกสารประกอบตาม พ.ร.บ.การบัญชี')
        opts = [''] + [f'{k} {v}' for k, v in COA.items()]
        df = pd.DataFrame([{'account': '', 'debit': 0.0, 'credit': 0.0, 'memo': ''} for _ in range(4)])
        ed = st.data_editor(df, num_rows='dynamic', hide_index=True, key='acp_jv_ed', column_config={
            'account': st.column_config.SelectboxColumn('บัญชี', options=opts, width='large'),
            'debit': st.column_config.NumberColumn('เดบิต', min_value=0.0, format='%.2f'),
            'credit': st.column_config.NumberColumn('เครดิต', min_value=0.0, format='%.2f'),
            'memo': st.column_config.TextColumn('คำอธิบายบรรทัด')})
        recs = ed.to_dict('records')
        td = round(sum(float(r.get('debit') or 0) for r in recs), 2)
        tc = round(sum(float(r.get('credit') or 0) for r in recs), 2)
        (st.success if td == tc and td > 0 else st.warning)(f'รวมเดบิต {td:,.2f} · รวมเครดิต {tc:,.2f}')
        a, b = st.columns([1, 3])
        day = a.date_input('วันที่รายการ', value=core.today_th(), key='acp_jv_day')
        memo = b.text_input('คำอธิบายรายการและเลขที่เอกสารอ้างอิง *', key='acp_jv_memo')
        if st.button('บันทึกรายการ', type='primary', key='acp_jv_go'):
            lines = [(str(r.get('account') or '').split(' ')[0], r.get('debit') or 0, r.get('credit') or 0,
                      r.get('memo') or '') for r in recs]
            core.flash(*manual_jv(core, ctx, day, memo, lines))
    with t4:
        st.caption('ระบบไม่อนุญาตให้แก้ไขหรือลบรายการ หากผิดให้กลับรายการแล้วบันทึกใหม่ · '
                   'รายการขาย เคลม และโอนเงิน กลับรายการผ่านเมนูของรายการนั้น')
        with core.db_session() as db:
            ents = db.execute(select(JE).where(JE.event.in_(REVERSIBLE)).order_by(JE.entry_date.desc()).limit(200)).scalars().all()
        if ents:
            emap = {e.id: e for e in ents}
            with st.form('acp_rev'):
                eid = st.selectbox('รายการ', list(emap), format_func=lambda i: f'{emap[i].entry_no} · '
                                   f'{pf.EVENT_LABEL.get(emap[i].event, emap[i].event)} · {emap[i].memo or ""}'[:120])
                reason = st.text_input('เหตุผล *')
                go = st.form_submit_button('กลับรายการ')
            if go:
                core.flash(*reverse_entry(core, ctx, eid, reason))
        else:
            st.info('ยังไม่มีรายการที่กลับรายการได้')


def render_books(core) -> None:
    today = core.today_th()
    c1, c2 = st.columns(2)
    d1 = c1.date_input('ตั้งแต่', value=today.replace(day=1), key='acb_d1')
    d2 = c2.date_input('ถึง', value=today, key='acb_d2')
    start, end = core.th_to_utc(d1, '00:00'), core.th_to_utc(d2, '00:00') + timedelta(days=1)
    t1, t2, t3, t4, t5 = st.tabs(['งบทดลอง', 'งบกำไรขาดทุน', 'งบแสดงฐานะการเงิน', 'บัญชีแยกประเภท', 'สมุดรายวัน'])
    with core.db_session() as db:
        tb = tb_rows(db, start, end)
        pl = pnl(db, start, end)
        bs = balance_sheet(db, end)
    with t1:
        if tb:
            st.dataframe(tb, hide_index=True)
            dr, cr = sum(r['คงเหลือเดบิต'] for r in tb), sum(r['คงเหลือเครดิต'] for r in tb)
            (st.success if abs(dr - cr) < 0.05 else st.error)(f'รวมคงเหลือเดบิต {dr:,.2f} · รวมคงเหลือเครดิต {cr:,.2f}')
            st.download_button('ดาวน์โหลดงบทดลอง (CSV)', pf._csv(tb), file_name='trial_balance.csv', mime='text/csv',
                               key='acb_tb_csv')
        else:
            st.info('ยังไม่มีรายการบัญชี')
    with t2:
        rows = [{'รายการ': COA[a], 'จำนวนเงิน': round(v, 2)} for a, v in pl['rev'].items()]
        rows += [{'รายการ': 'หัก ' + COA['4910'], 'จำนวนเงิน': -round(pl['contra'], 2)},
                 {'รายการ': 'รายได้สุทธิ', 'จำนวนเงิน': pl['net_rev']}]
        rows += [{'รายการ': COA[a], 'จำนวนเงิน': -round(v, 2)} for a, v in pl['exp'].items() if v]
        rows += [{'รายการ': 'รวมค่าใช้จ่าย', 'จำนวนเงิน': -pl['total_exp']},
                 {'รายการ': 'กำไร (ขาดทุน) ก่อนภาษีเงินได้', 'จำนวนเงิน': pl['profit']}]
        st.dataframe(rows, hide_index=True)
        st.caption('แสดงเฉพาะรายได้และค่าใช้จ่ายของบริษัท เงินรับแทนพาร์ทเนอร์ไม่ถือเป็นรายได้ '
                   '· ค่าใช้จ่ายดำเนินงานอื่นบันทึกผ่าน JV หรือโปรแกรมบัญชีหลัก')
    with t3:
        a_rows = [{'บัญชี': f'{a} {COA[a]}', 'จำนวนเงิน': round(v, 2)} for a, v in bs['assets'].items() if abs(v) > 0.004]
        l_rows = [{'บัญชี': f'{a} {COA[a]}', 'จำนวนเงิน': round(v, 2)} for a, v in bs['liab'].items() if abs(v) > 0.004]
        e_rows = [{'บัญชี': '3100 ' + COA['3100'], 'จำนวนเงิน': round(bs['equity']['3100'], 2)},
                  {'บัญชี': '3200 ' + COA['3200'], 'จำนวนเงิน': round(bs['equity']['3200'], 2)},
                  {'บัญชี': 'กำไร (ขาดทุน) ที่ยังไม่ได้ปิดบัญชี', 'จำนวนเงิน': bs['equity']['CY']}]
        c1, c2 = st.columns(2)
        with c1:
            st.markdown(f'**สินทรัพย์ รวม {bs["ta"]:,.2f}**')
            st.dataframe(a_rows or [{'บัญชี': '-', 'จำนวนเงิน': 0}], hide_index=True)
        with c2:
            st.markdown(f'**หนี้สิน รวม {bs["tl"]:,.2f}**')
            st.dataframe(l_rows or [{'บัญชี': '-', 'จำนวนเงิน': 0}], hide_index=True)
            st.markdown(f'**ส่วนของผู้ถือหุ้น รวม {bs["te"]:,.2f}**')
            st.dataframe(e_rows, hide_index=True)
        diff = round(bs['ta'] - bs['tl'] - bs['te'], 2)
        (st.success if abs(diff) < 0.05 else st.error)(f'สินทรัพย์ − (หนี้สิน + ส่วนของผู้ถือหุ้น) = {diff:,.2f}')
    with t4:
        acct = st.selectbox('บัญชี', list(COA), format_func=lambda a: f'{a} {COA[a]}', key='acb_gl_acct')
        with core.db_session() as db:
            opening = pf.ledger_balance(db, (acct,), end=start)
            lines = db.execute(select(JL, JE).join(JE, JE.id == JL.entry_id)
                               .where(JL.account_code == acct, JE.entry_date >= start, JE.entry_date < end)
                               .order_by(JE.entry_date, JE.entry_no, JL.line_no)).all()
        run, rows = opening, [{'วันที่': '', 'เลขที่': '', 'คำอธิบาย': 'ยอดยกมา', 'เดบิต': 0.0, 'เครดิต': 0.0,
                               'คงเหลือ': round(opening, 2)}]
        for l, e in lines:
            run += l.debit - l.credit
            rows.append({'วันที่': th_date(core, e.entry_date), 'เลขที่': e.entry_no, 'คำอธิบาย': l.memo or e.memo or '',
                         'เดบิต': l.debit, 'เครดิต': l.credit, 'คงเหลือ': round(run, 2)})
        st.dataframe(rows, hide_index=True)
    with t5:
        with core.db_session() as db:
            res = db.execute(select(JL, JE).join(JE, JE.id == JL.entry_id)
                             .where(JE.entry_date >= start, JE.entry_date < end)
                             .order_by(JE.entry_date, JE.entry_no, JL.line_no).limit(3000)).all()
        rows = [{'วันที่': th_date(core, e.entry_date), 'เลขที่': e.entry_no,
                 'รายการ': pf.EVENT_LABEL.get(e.event, e.event), 'บัญชี': f'{l.account_code} {COA.get(l.account_code, "")}',
                 'เดบิต': l.debit, 'เครดิต': l.credit, 'คำอธิบาย': l.memo or e.memo or ''} for l, e in res]
        if rows:
            st.dataframe(rows, hide_index=True)
            st.download_button('ดาวน์โหลดสมุดรายวัน (CSV)', pf._csv(rows), file_name='journal.csv', mime='text/csv',
                               key='acb_jr_csv')
        else:
            st.info('ไม่มีรายการในช่วงนี้')


def render_tax(core, ctx) -> None:
    key = st.selectbox('งวดภาษี (เดือนที่เกิดรายการ)', month_keys(core, 18), index=1, format_func=th_month, key='act_key')
    t1, t2, t3 = st.tabs(['ภาษีมูลค่าเพิ่ม (ภ.พ.30)', 'ภาษีหัก ณ ที่จ่าย (ภ.ง.ด.3 / 53)', 'หนังสือรับรอง 50 ทวิ'])
    with core.db_session() as db:
        vs = vat_summary(db, key)
        vrows = output_vat_rows(core, db, key)
        wrows = wht_rows(core, db, key)
        vat_done = db.execute(select(JE.id).where(JE.source_type == 'vat', JE.source_id == key)).first() is not None
        wht_done = {f: db.execute(select(JE.id).where(JE.source_type == 'wht', JE.source_id == f'{key}-{f}')).first()
                    is not None for f in ('ภ.ง.ด.3', 'ภ.ง.ด.53')}
        company = pf.get_settings(db)
    with t1:
        c = st.columns(4)
        c[0].metric('ภาษีขาย', core.baht(vs['output']))
        c[1].metric('ภาษีซื้อ', core.baht(vs['input']))
        c[2].metric('ภาษีที่ต้องชำระ (ขอคืน)', core.baht(vs['net']))
        c[3].metric('ภาษีขายรอรับชำระ (2142)', core.baht(vs['deferred']))
        st.caption('ยื่น ภ.พ.30 ภายในวันที่ 15 ของเดือนถัดไป (ยื่นทางอินเทอร์เน็ตได้ถึงวันที่ 23) · '
                   'บริการรักษาพยาบาลของพาร์ทเนอร์ได้รับยกเว้น VAT ตามมาตรา 81 จึงไม่อยู่ในรายงานนี้')
        if vrows:
            st.markdown('**รายงานภาษีขาย**')
            st.dataframe(vrows, hide_index=True)
            st.download_button('ดาวน์โหลดรายงานภาษีขาย (CSV)', pf._csv(vrows), file_name=f'output_vat_{key}.csv',
                               mime='text/csv', key='act_vat_csv')
        if vat_done:
            st.success('บันทึกยื่น ภ.พ.30 ของงวดนี้แล้ว')
        else:
            a, b = st.columns([1, 2])
            day = a.date_input('วันที่ชำระภาษี', value=core.today_th(), key='act_vat_day')
            if b.button('บันทึกยื่นและชำระ ภ.พ.30', type='primary', key='act_vat_go'):
                core.flash(*remit_vat(core, ctx, key, day))
    with t2:
        st.caption('รายงานตามเดือนที่จ่ายเงินได้จริง · ยื่นภายในวันที่ 7 ของเดือนถัดไป (ยื่นทางอินเทอร์เน็ตได้ถึงวันที่ 15)')
        for form in ('ภ.ง.ด.3', 'ภ.ง.ด.53'):
            rows = [r for r in wrows if r['form'] == form]
            st.markdown(f'**{form}** · {len(rows)} รายการ · ภาษี {sum(r["wht"] for r in rows):,.2f} บาท')
            if not rows:
                continue
            show = [{'ลำดับ': i + 1, 'เลขผู้เสียภาษี': r['tax_id'], 'สาขา': r['branch'], 'ชื่อผู้มีเงินได้': r['name'],
                     'ที่อยู่': r['address'], 'วันที่จ่าย': r['date'], 'ประเภทเงินได้': r['type'], 'อัตรา %': r['rate'],
                     'จำนวนเงินที่จ่าย': r['income'], 'ภาษีที่หัก': r['wht'], 'เงื่อนไข': 1, 'อ้างอิง': r['ref']}
                    for i, r in enumerate(rows)]
            st.dataframe(show, hide_index=True)
            st.download_button(f'ดาวน์โหลด {form} (CSV)', pf._csv(show), file_name=f'wht_{form}_{key}.csv',
                               mime='text/csv', key='act_w_csv_' + form)
            if wht_done[form]:
                st.success(f'บันทึกนำส่ง {form} แล้ว')
            elif st.button(f'บันทึกนำส่ง {form}', key='act_w_go_' + form):
                core.flash(*remit_wht(core, ctx, key, form, core.today_th()))
    with t3:
        if not company.get('company_name') or not company.get('company_tax_id'):
            st.warning('กรุณากรอกข้อมูลบริษัทที่แท็บ "ตั้งค่า" ก่อนออกหนังสือรับรอง')
        scope = st.radio('ช่วงเวลา', ['MONTH', 'YEAR'], horizontal=True, key='act_cert_scope',
                         format_func=lambda s: 'เดือนที่เลือก' if s == 'MONTH' else 'ทั้งปีภาษี')
        y = key.split('-')[0]
        with core.db_session() as db:
            rows = wrows if scope == 'MONTH' else [r for k in (f'{y}-{m:02d}' for m in range(1, 13))
                                                   for r in wht_rows(core, db, k)]
        payees = {}
        for r in rows:
            payees.setdefault(r['tenant_id'], []).append(r)
        if not payees:
            st.info('ไม่มีการจ่ายเงินที่หักภาษีในช่วงนี้')
        else:
            tid = st.selectbox('ผู้ถูกหักภาษี', list(payees), format_func=lambda t: payees[t][0]['name'], key='act_cert_t')
            label = th_month(key) if scope == 'MONTH' else f'ปีภาษี {int(y) + 543}'
            doc = cert_html(company, payees[tid][0], payees[tid], payees[tid][0]['form'], label)
            st.download_button('ดาวน์โหลดหนังสือรับรอง 50 ทวิ (เปิดแล้วสั่งพิมพ์ / บันทึกเป็น PDF)', doc.encode('utf-8'),
                               file_name=f'50tawi_{payees[tid][0]["tax_id"] or tid[:8]}_{key}.html', mime='text/html',
                               key='act_cert_dl')


def _save_check(core, ctx, key, step, note) -> None:
    with core.db_session() as db:
        per = db.get(pf.AcctPeriod, key)
        if per is None:
            per = pf.AcctPeriod(period=key, status='OPEN', checklist_json='{}')
            db.add(per)
        chk = json.loads(per.checklist_json or '{}')
        chk[step] = {'ok': True, 'by': ctx['email'], 'at': pf._now().isoformat(timespec='minutes'), 'note': note}
        per.checklist_json = json.dumps(chk, ensure_ascii=False)
        core.audit(db, ctx['user_id'], None, 'ACC_RECON_STEP', 'period', key, f'{step} {note}')
    core.flash(True, f'ยืนยันขั้นที่ {step} แล้ว')


def render_close(core, ctx) -> None:
    key = st.selectbox('งวดบัญชี', month_keys(core, 18), index=1, format_func=th_month, key='acc_close_key')
    start, end = pf.period_bounds(key)
    with core.db_session() as db:
        b = lambda codes, **kw: pf.ledger_balance(db, codes, **kw)
        per = db.get(pf.AcctPeriod, key)
        chk = json.loads(per.checklist_json) if per and per.checklist_json else {}
        status = per.status if per else 'OPEN'
        gw, bank = b(('1110',), end=end), b(('1111',), end=end)
        ar = b(AR_CODES, end=end)
        sub_ar = round(sum(c.amount for c in db.execute(select(Claim)).scalars()
                           if c.service_date and c.service_date < end and (c.settled_at is None or c.settled_at >= end)), 2)
        pay_now = -b(PAYABLE_CODES)
        wsum = db.execute(select(func.coalesce(func.sum(core.Wallet.pending + core.Wallet.available
                                                         + core.Wallet.on_hold), 0.0))).scalar_one()
        req = db.execute(select(func.coalesce(func.sum(core.Payout.amount), 0.0))
                         .where(core.Payout.status == 'REQUESTED')).scalar_one()
        vs = vat_summary(db, key)
        wht_credit = -b(('2131',), start=start, end=end, exclude=('WHT_REMIT',))
        wht_paid = round(sum(r['wht'] for r in wht_rows(core, db, key)), 2)
        tb_diff = round(float(db.execute(select(func.coalesce(func.sum(JL.debit - JL.credit), 0.0))
                                         .join(JE, JE.id == JL.entry_id).where(JE.entry_date < end)).scalar_one()), 2)
        unrec = db.execute(select(func.count()).select_from(SaasInvoice)
                           .where(SaasInvoice.period <= key, SaasInvoice.recognized.is_(False),
                                  SaasInvoice.status != 'VOID')).scalar_one()
    st.markdown(f'สถานะงวด **{th_month(key)}**: ' + ('🔒 ปิดแล้ว' if status == 'CLOSED' else '🟢 เปิดอยู่'))
    if status == 'CLOSED':
        st.caption(f'ปิดโดย {per.closed_by} เมื่อ {core.fmt_dt(per.closed_at)} · รายการใหม่ที่ลงวันที่ในงวดนี้จะถูกบันทึกในงวดถัดไป')
    data = {
        '1': [('เงินพัก Gateway (1110) ตามบัญชี', gw), ('เงินฝากธนาคาร (1111) ตามบัญชี', bank)],
        '2': [('ลูกหนี้เคลมตามบัญชี', ar), ('เคลมค้างรับตามทะเบียนเคลม', sub_ar), ('ผลต่าง', round(ar - sub_ar, 2))],
        '3': [('เจ้าหนี้เงินรับแทนตามบัญชี (ปัจจุบัน)', pay_now),
              ('กระเป๋าเงินพาร์ทเนอร์ + คำขอโอนรออนุมัติ', round(wsum + req, 2)),
              ('ผลต่าง', round(pay_now - wsum - req, 2))],
        '4': [('ภาษีขาย', vs['output']), ('ภาษีซื้อ', vs['input']), ('สุทธิ', vs['net']),
              ('ภาษีขายรอรับชำระ (2142) สิ้นงวด', vs['deferred'])],
        '5': [('ภาษีหัก ณ ที่จ่ายถึงกำหนดตามบัญชี (2131)', wht_credit),
              ('ภาษีจากรายการโอนเงินในงวด', wht_paid), ('ผลต่าง', round(wht_credit - wht_paid, 2))],
    }
    for step, title in STEPS:
        done = chk.get(step, {})
        with st.expander(('✅ ' if done.get('ok') else '⬜ ') + f'ขั้นที่ {step} · {title}', expanded=not done.get('ok')):
            st.dataframe([{'รายการ': a, 'จำนวนเงิน': v} for a, v in data[step]], hide_index=True)
            if step == '1':
                st.caption('เทียบกับรายงานโอนเงินของ Payment Gateway และ statement ธนาคาร ณ สิ้นเดือน')
            if step == '3':
                st.caption('กระเป๋าเงินเป็นบัญชีย่อยของเจ้าหนี้เงินรับแทน ยอดควรเท่ากัน ผลต่างจากข้อมูลก่อนเปิดระบบบัญชีให้ปรับด้วย JV')
            if done.get('ok'):
                st.caption(f'ยืนยันโดย {done.get("by")} เมื่อ {done.get("at")} · {done.get("note") or ""}')
            elif status != 'CLOSED':
                note = st.text_input('หมายเหตุ / เลขที่เอกสารกระทบยอด', key=f'acc_cl_note_{key}_{step}')
                if st.button(f'ยืนยันกระทบยอดขั้นที่ {step}', key=f'acc_cl_ok_{key}_{step}'):
                    _save_check(core, ctx, key, step, note)
    ok_all = all(chk.get(s, {}).get('ok') for s, _ in STEPS)
    st.markdown('**ก่อนปิดงวด**')
    st.write(('✅' if unrec == 0 else '⬜') + f' รับรู้รายได้ค่าบริการซอฟต์แวร์ที่ถึงกำหนด (ค้าง {unrec} ฉบับ)')
    st.write(('✅' if abs(tb_diff) < 0.05 else '❌') + f' งบทดลองสมดุล (ผลต่าง {tb_diff:,.2f})')
    st.write(('✅' if ok_all else '⬜') + ' กระทบยอดครบ 5 ขั้น')
    if status != 'CLOSED':
        if st.button(f'ปิดงวด {th_month(key)}', type='primary', disabled=not ok_all or abs(tb_diff) >= 0.05,
                     key='acc_close_go'):
            n = saas_recognize(core, ctx, key)
            with core.db_session() as db:
                per = db.get(pf.AcctPeriod, key)
                per.status, per.closed_by, per.closed_at = 'CLOSED', ctx['email'], pf._now()
                core.audit(db, ctx['user_id'], None, 'ACC_PERIOD_CLOSE', 'period', key, f'recognized {n}')
            core.flash(True, f'ปิดงวด {th_month(key)} แล้ว (รับรู้รายได้เพิ่ม {n} ฉบับ)')
    else:
        with st.form('acc_reopen'):
            reason = st.text_input('เหตุผลการเปิดงวดใหม่ (บันทึกใน Audit log)')
            go = st.form_submit_button('เปิดงวดใหม่')
        if go:
            if not reason.strip():
                st.error('กรุณาระบุเหตุผล')
            else:
                with core.db_session() as db:
                    per = db.get(pf.AcctPeriod, key)
                    per.status, per.note = 'OPEN', reason.strip()
                    core.audit(db, ctx['user_id'], None, 'ACC_PERIOD_REOPEN', 'period', key, reason)
                core.flash(True, 'เปิดงวดแล้ว')
                st.divider()
    st.markdown('**ปิดบัญชีสิ้นปี · โอนรายได้และค่าใช้จ่ายทั้งปีเข้ากำไรสะสม (3200)**')
    st.caption('ลำดับที่ถูกต้อง: กระทบยอดเดือน ธ.ค. ครบ 5 ขั้น → ปิดบัญชีสิ้นปี → กดปิดงวด ธ.ค. · ทำได้ปีละครั้ง')
    years = sorted({int(k[:4]) for k in month_keys(core, 24)}, reverse=True)
    a, b = st.columns([1, 2])
    ye = a.selectbox('ปีบัญชี', years, format_func=lambda y: f'พ.ศ. {y + 543}', key='acc_ye_year')
    ok_ye = b.checkbox('ยืนยันว่าบันทึกรายได้และค่าใช้จ่ายของปีนี้ครบแล้ว', key='acc_ye_ok')
    if st.button('ปิดบัญชีสิ้นปี', type='primary', disabled=not ok_ye, key='acc_ye_go'):
        core.flash(*year_end_close(core, ctx, ye))


def render_export(core, ctx) -> None:
    with core.db_session() as db:
        s = pf.get_settings(db)
    amap = json.loads(s.get('acct_map') or '{}')
    with st.expander('จับคู่รหัสบัญชีกับโปรแกรมบัญชี (PEAK / FlowAccount / อื่น ๆ)'):
        df = pd.DataFrame([{'code': k, 'name': v, 'ext': amap.get(k, k)} for k, v in COA.items()])
        ed = st.data_editor(df, hide_index=True, disabled=['code', 'name'], key='ace_map', column_config={
            'code': st.column_config.TextColumn('รหัสในระบบ'), 'name': st.column_config.TextColumn('ชื่อบัญชี'),
            'ext': st.column_config.TextColumn('รหัสในโปรแกรมบัญชี')})
        if st.button('บันทึกการจับคู่', key='ace_map_save'):
            new = {r['code']: (str(r['ext'] or '').strip() or r['code']) for r in ed.to_dict('records')}
            with core.db_session() as db:
                pf.save_settings(db, {'acct_map': json.dumps(new, ensure_ascii=False)})
                core.audit(db, ctx['user_id'], None, 'ACC_MAP_SAVE', 'settings', 'acct_map')
            core.flash(True, 'บันทึกการจับคู่แล้ว')
    today = core.today_th()
    c1, c2, c3 = st.columns(3)
    d1 = c1.date_input('ตั้งแต่', value=today.replace(day=1), key='ace_d1')
    d2 = c2.date_input('ถึง', value=today, key='ace_d2')
    only_new = c3.checkbox('เฉพาะรายการที่ยังไม่เคยส่งออก', value=True, key='ace_new')
    start, end = core.th_to_utc(d1, '00:00'), core.th_to_utc(d2, '00:00') + timedelta(days=1)
    with core.db_session() as db:
        q = (select(JL, JE).join(JE, JE.id == JL.entry_id).where(JE.entry_date >= start, JE.entry_date < end)
             .order_by(JE.entry_date, JE.entry_no, JL.line_no))
        if only_new:
            q = q.where(JE.export_batch_id.is_(None))
        res = db.execute(q).all()
        profs = _profiles(db)
        slugs = dict(db.execute(select(core.Tenant.id, core.Tenant.slug)).all())
    rows, ids, sums = [], set(), {}
    for l, e in res:
        tid = l.tenant_id or e.tenant_id
        p = profs.get(tid)
        ids.add(e.id)
        rows.append({'วันที่เอกสาร': core.to_th(e.entry_date).strftime('%d/%m/%Y'), 'เลขที่เอกสาร': e.entry_no,
                     'รหัสบัญชี': amap.get(l.account_code, l.account_code), 'ชื่อบัญชี': COA.get(l.account_code, ''),
                     'คำอธิบายรายการ': _clean(l.memo or e.memo), 'เดบิต': f'{l.debit:.2f}', 'เครดิต': f'{l.credit:.2f}',
                     'รหัสผู้ติดต่อ': (p.tax_id if p else slugs.get(tid, '')) or ''})
        sm = sums.setdefault(e.entry_no, [0.0, 0.0])
        sm[0] += l.debit
        sm[1] += l.credit
    bad = [k for k, (d, c) in sums.items() if abs(d - c) > 0.005]
    td = round(sum(v[0] for v in sums.values()), 2)
    st.write(f'{len(ids)} เอกสาร · {len(rows)} บรรทัด · เดบิต {td:,.2f} · เครดิต '
             f'{round(sum(v[1] for v in sums.values()), 2):,.2f}')
    if bad:
        st.error('เอกสารไม่สมดุล: ' + ', '.join(bad[:20]))
    if not rows:
        st.info('ไม่มีรายการ')
        return
    st.dataframe(rows[:300], hide_index=True)
    fn = f'teleseven_gl_{d1.isoformat()}_{d2.isoformat()}'
    c1, c2 = st.columns(2)
    c1.download_button('ดาวน์โหลดไฟล์นำเข้า PEAK / FlowAccount (CSV)', pf._csv(rows), file_name=fn + '.csv',
                       mime='text/csv', key='ace_csv', disabled=bool(bad))
    payload = {'schema': 'teleseven.journal.v2', 'company': {k: s.get(k) for k in
               ('company_name', 'company_tax_id', 'company_branch', 'vat_registered')},
               'date_from': d1.isoformat(), 'date_to': d2.isoformat(), 'chart_of_accounts': COA, 'lines': rows}
    c2.download_button('ดาวน์โหลด JSON', json.dumps(payload, ensure_ascii=False, indent=1).encode('utf-8'),
                       file_name=fn + '.json', mime='application/json', key='ace_json')
    if only_new and not bad and st.button('ยืนยันว่านำเข้าโปรแกรมบัญชีแล้ว (ล็อกชุดข้อมูล)', type='primary', key='ace_lock'):
        with core.db_session() as db:
            batch = pf.ExportBatch(created_by=ctx['user_id'], date_from=start, date_to=end, entry_count=len(ids),
                                   total_debit=td, note='PEAK/FlowAccount')
            db.add(batch)
            db.flush()
            db.execute(update(JE).where(JE.id.in_(list(ids))).values(export_batch_id=batch.id))
            core.audit(db, ctx['user_id'], None, 'ACC_EXPORT_LOCK', 'export_batch', batch.id, str(len(ids)))
        core.flash(True, f'ล็อกชุดข้อมูลแล้ว {len(ids)} เอกสาร')


def render_settings(core, ctx) -> None:
    with core.db_session() as db:
        s = pf.get_settings(db)
        flag = s.get('coa_version', '-')
    with st.form('acc_settings'):
        name = st.text_input('ชื่อนิติบุคคลผู้ให้บริการแพลตฟอร์ม', value=s['company_name'])
        a, b = st.columns([2, 1])
        tx = a.text_input('เลขประจำตัวผู้เสียภาษี', value=s['company_tax_id'])
        br = b.text_input('สาขา', value=s['company_branch'])
        addr = st.text_area('ที่อยู่', value=s['company_address'])
        a, b = st.columns(2)
        vr = a.checkbox('จดทะเบียนภาษีมูลค่าเพิ่มแล้ว', value=s['vat_registered'] == '1')
        rate = b.number_input('อัตรา VAT (%)', 0.0, 20.0, pf._to_float(s['vat_rate'], 7.0), 0.5)
        go = st.form_submit_button('บันทึก', type='primary')
    if go:
        if tx.strip() and not pf.valid_tax_id(tx):
            st.error('เลขประจำตัวผู้เสียภาษีไม่ถูกต้อง')
        else:
            with core.db_session() as db:
                pf.save_settings(db, {'company_name': name.strip(), 'company_tax_id': pf.digits(tx),
                                      'company_branch': pf.digits(br) or '00000', 'company_address': addr.strip(),
                                      'vat_registered': '1' if vr else '0', 'vat_rate': str(rate)})
                core.audit(db, ctx['user_id'], None, 'ACC_SETTINGS', 'settings', 'company', f'VAT {vr} {rate}')
            core.flash(True, 'บันทึกแล้ว')
    st.caption(f'ผังบัญชีรุ่น {flag} · ค่าธรรมเนียมที่หักจากพาร์ทเนอร์ถือว่ารวม VAT แล้ว ค่าบริการอื่นคิด VAT เพิ่ม '
               '· มีผลกับรายการหลังจากนี้')
    st.dataframe([{'รหัส': k, 'ชื่อบัญชี': v, 'หมวด': {'1': 'สินทรัพย์', '2': 'หนี้สิน', '3': 'ส่วนของผู้ถือหุ้น',
                                                        '4': 'รายได้', '5': 'ค่าใช้จ่าย'}[k[0]]} for k, v in COA.items()],
                 hide_index=True)


def render_backoffice(core, ctx) -> None:
    st.title('ระบบบัญชีและการเงิน')
    st.caption('Platform model: เงินรับแทนพาร์ทเนอร์บันทึกเป็นหนี้สิน รายได้ของบริษัทคือค่าธรรมเนียมและค่าบริการเท่านั้น '
               '· บัญชีคู่ทุกรายการ ห้ามแก้ไขย้อนหลัง')
    core.show_flash()
    pf._safe_sync(core)
    tabs = st.tabs(['แดชบอร์ดผู้บริหาร', 'เคลมรับแทน', 'ค่าบริการซอฟต์แวร์', 'บันทึกบัญชี', 'สมุดบัญชีและงบการเงิน',
                    'ภาษี', 'ปิดงวดบัญชี', 'ส่งออกโปรแกรมบัญชี', 'ตั้งค่า'])
    with tabs[0]:
        render_dashboard(core)
    with tabs[1]:
        render_claims(core, ctx)
    with tabs[2]:
        render_saas(core, ctx)
    with tabs[3]:
        render_postings(core, ctx)
    with tabs[4]:
        render_books(core)
    with tabs[5]:
        render_tax(core, ctx)
    with tabs[6]:
        render_close(core, ctx)
    with tabs[7]:
        render_export(core, ctx)
    with tabs[8]:
        render_settings(core, ctx)

pf.EVENT_LABEL.setdefault('YEAR_END', 'ปิดบัญชีสิ้นปี')


def year_end_close(core, ctx, year: int) -> tuple[bool, str]:
    """ปิดบัญชีสิ้นปี: โอนรายได้และค่าใช้จ่ายทั้งปีเข้ากำไรสะสม (3200)"""
    start, _ = pf.period_bounds(f'{year}-01')
    _, end = pf.period_bounds(f'{year}-12')
    with core.db_session() as db:
        dec = db.get(pf.AcctPeriod, f'{year}-12')
        if dec is not None and dec.status == 'CLOSED':
            return False, (f'งวด ธ.ค. {year + 543} ปิดแล้ว ต้องปิดบัญชีสิ้นปีก่อนปิดงวด ธ.ค. '
                           '(เปิดงวด ธ.ค. ใหม่ก่อน แล้วจึงปิดบัญชีสิ้นปี)')
    saas_recognize(core, ctx, f'{year}-12')
    label = f'ปิดบัญชีสิ้นปี {year + 543}'
    with core.db_session() as db:
        pl = pnl(db, start, end)
        if not any(abs(v) > 0.004 for v in [*pl['rev'].values(), pl['contra'], *pl['exp'].values()]):
            return False, f'ไม่พบรายได้หรือค่าใช้จ่ายของปี {year + 543}'
        lines = [(a, v, 0, None, label + ' – รายได้') for a, v in pl['rev'].items()]
        lines.append(('4910', 0, pl['contra'], None, label + ' – รายการลดรายได้'))
        lines += [(a, 0, v, None, label + ' – ค่าใช้จ่าย') for a, v in pl['exp'].items()]
        lines.append(('3200', 0, pl['profit'], None, 'โอนกำไร (ขาดทุน) สุทธิเข้ากำไรสะสม'))
        je = pf._post(db, 'year_end', str(year), 'YEAR_END', end - timedelta(seconds=1), None, None, None,
                      pl['profit'], 0, 0, 0, label, lines)
        if je is None:
            return False, f'ปี {year + 543} ปิดบัญชีไปแล้ว'
        core.audit(db, ctx['user_id'], None, 'ACC_YEAR_END_CLOSE', 'year', str(year), str(pl['profit']))
    return True, f'ปิดบัญชีปี {year + 543} แล้ว กำไร (ขาดทุน) สุทธิ {core.baht(pl["profit"])} โอนเข้ากำไรสะสมเรียบร้อย'