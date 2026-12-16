# =============================================================================
# receipt_pdf.py — สร้างใบเสร็จรับเงินภาษาไทย (PDF) สำหรับเบิกประกัน / ประกันสังคม
# =============================================================================
from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import simpleSplit
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

# -----------------------------------------------------------------------------
# ตั้งค่าข้อมูลสถานพยาบาล / แพลตฟอร์ม (แก้ไขตรงนี้ หรือตั้งค่าผ่าน Environment Variable)
# -----------------------------------------------------------------------------
CLINIC_TAX_ID = os.getenv('CLINIC_TAX_ID', '[เลขประจำตัวผู้เสียภาษี 13 หลัก]')
CLINIC_ADDRESS = os.getenv('CLINIC_ADDRESS', '[ที่อยู่สถานพยาบาล / แพลตฟอร์ม]')
CLINIC_PHONE = os.getenv('CLINIC_PHONE', '[เบอร์โทรศัพท์ติดต่อ]')

MONTHS_TH = [
    'มกราคม', 'กุมภาพันธ์', 'มีนาคม', 'เมษายน', 'พฤษภาคม', 'มิถุนายน',
    'กรกฎาคม', 'สิงหาคม', 'กันยายน', 'ตุลาคม', 'พฤศจิกายน', 'ธันวาคม',
]

_FONT_REGISTERED = False
_FONT_REGULAR = 'Helvetica'
_FONT_BOLD = 'Helvetica-Bold'


def _register_thai_fonts() -> tuple[str, str]:
    """ลงทะเบียนฟอนต์ภาษาไทย (Sarabun) จากโฟลเดอร์ fonts/ พร้อมระบบสำรองหากไม่พบไฟล์"""
    global _FONT_REGISTERED, _FONT_REGULAR, _FONT_BOLD
    if _FONT_REGISTERED:
        return _FONT_REGULAR, _FONT_BOLD

    base_dir = Path(__file__).resolve().parent
    candidates = [
        (base_dir / 'fonts' / 'Sarabun-Regular.ttf', base_dir / 'fonts' / 'Sarabun-Bold.ttf'),
        (Path('/usr/share/fonts/truetype/tlwg/Garuda.ttf'), Path('/usr/share/fonts/truetype/tlwg/Garuda-Bold.ttf')),
    ]

    for reg_path, bold_path in candidates:
        if reg_path.exists():
            pdfmetrics.registerFont(TTFont('ThaiRegular', str(reg_path)))
            _FONT_REGULAR = 'ThaiRegular'
            if bold_path.exists():
                pdfmetrics.registerFont(TTFont('ThaiBold', str(bold_path)))
                _FONT_BOLD = 'ThaiBold'
            else:
                _FONT_BOLD = 'ThaiRegular'
            break

    _FONT_REGISTERED = True
    return _FONT_REGULAR, _FONT_BOLD


def _fmt_thai_date(d: date | datetime | None) -> str:
    if d is None:
        d = datetime.now(timezone(timedelta(hours=7))).date()
    elif isinstance(d, datetime):
        # แปลง UTC naive datetime จากฐานข้อมูลเป็นเวลาไทย (UTC+7)
        d = (d + timedelta(hours=7)).date()
    return f'{d.day} {MONTHS_TH[d.month - 1]} {d.year + 543}'


def _baht_text(amount: float) -> str:
    """แปลงจำนวนเงินเป็นคำอ่านภาษาไทย เช่น 800.00 -> แปดร้อยบาทถ้วน"""
    digits = ['', 'หนึ่ง', 'สอง', 'สาม', 'สี่', 'ห้า', 'หก', 'เจ็ด', 'แปด', 'เก้า']
    positions = ['', 'สิบ', 'ร้อย', 'พัน', 'หมื่น', 'แสน', 'ล้าน']

    def _read_int(n: int) -> str:
        if n == 0:
            return ''
        s = str(n)
        out = []
        length = len(s)
        for i, ch in enumerate(s):
            d = int(ch)
            pos = length - i - 1
            if d == 0:
                continue
            if pos >= 6:
                out.append(_read_int(int(s[:length - 6])) + 'ล้าน')
                out.append(_read_int(int(s[length - 6:])))
                return ''.join(out)
            if pos == 1 and d == 1:
                out.append('สิบ')
            elif pos == 1 and d == 2:
                out.append('ยี่สิบ')
            elif pos == 0 and d == 1 and length > 1:
                out.append('เอ็ด')
            else:
                out.append(digits[d] + positions[pos])
        return ''.join(out)

    baht = int(round(amount, 2))
    satang = int(round((round(amount, 2) - baht) * 100))
    baht_part = (_read_int(baht) or 'ศูนย์') + 'บาท'
    if satang == 0:
        return baht_part + 'ถ้วน'
    return baht_part + _read_int(satang) + 'สตางค์'


def generate_medical_receipt_pdf(r: dict) -> bytes:
    """
    สร้างใบเสร็จรับเงินภาษาไทย (PDF bytes) จากข้อมูลนัดหมาย r ของ Doctor_appointment.load_rows()
    """
    font_reg, font_bold = _register_thai_fonts()
    buffer = BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4
    margin = 48

    navy = colors.HexColor('#1B2A4A')
    slate = colors.HexColor('#4B5563')
    light_bg = colors.HexColor('#F3F4F6')
    border_col = colors.HexColor('#D1D5DB')

    # --- ส่วนหัวเอกสาร (Header) ---
    y = height - 52
    c.setFillColor(navy)
    c.setFont(font_bold, 18)
    c.drawCentredString(width / 2, y, 'ใบเสร็จรับเงิน / OFFICIAL RECEIPT')

    y -= 22
    c.setFillColor(colors.black)
    c.setFont(font_bold, 13)
    clinic_name = r.get('tenant_name') or 'สถานพยาบาล / แพลตฟอร์มการแพทย์ทางไกล'
    c.drawCentredString(width / 2, y, clinic_name)

    y -= 16
    c.setFillColor(slate)
    c.setFont(font_reg, 10)
    c.drawCentredString(width / 2, y, f'{CLINIC_ADDRESS} | โทร. {CLINIC_PHONE}')
    y -= 14
    c.drawCentredString(width / 2, y, f'เลขประจำตัวผู้เสียภาษี (Tax ID): {CLINIC_TAX_ID}')

    # เส้นคั่นหัวเอกสาร
    y -= 14
    c.setStrokeColor(navy)
    c.setLineWidth(1.2)
    c.line(margin, y, width - margin, y)

    # --- กล่องเลขที่ใบเสร็จและวันที่ออกเอกสาร ---
    y -= 24
    c.setFillColor(colors.black)
    c.setFont(font_bold, 11)
    c.drawString(margin, y, f"เลขที่ใบเสร็จ (Receipt No.): {r.get('receipt_no') or '-'}")
    c.drawRightString(width - margin, y, f"วันที่ออกเอกสาร: {_fmt_thai_date(r.get('receipt_issued_at'))}")

    # --- ข้อมูลผู้ป่วยและการตรวจรักษา ---
    y -= 18
    box_top = y
    diagnosis_text = (r.get('diagnosis') or '-').strip()
    diag_lines = simpleSplit(f'การวินิจฉัยโรค (Diagnosis): {diagnosis_text}', font_reg, 11, width - (margin * 2) - 24)
    box_height = 96 + (max(len(diag_lines) - 1, 0) * 16)

    c.setFillColor(light_bg)
    c.setStrokeColor(border_col)
    c.setLineWidth(0.7)
    c.roundRect(margin, box_top - box_height, width - (margin * 2), box_height, 6, fill=1, stroke=1)

    c.setFillColor(colors.black)
    ty = box_top - 20
    c.setFont(font_bold, 11)
    c.drawString(margin + 12, ty, f"ชื่อผู้ป่วย: {r.get('patient_name') or '-'}")
    c.drawRightString(width - margin - 12, ty, f"เลขประจำตัวผู้ป่วย (HN): {r.get('hn') or '-'}")

    ty -= 19
    c.setFont(font_reg, 11)
    doc_name = r.get('doctor_name') or '-'
    doc_lic = r.get('doctor_license') or '-'
    c.drawString(margin + 12, ty, f'แพทย์ผู้ตรวจ: {doc_name} (ใบประกอบวิชาชีพเวชกรรมเลขที่ {doc_lic})')

    ty -= 19
    appt_date_str = _fmt_thai_date(r.get('date'))
    appt_time_str = r.get('time') or '-'
    c.drawString(
        margin + 12, ty,
        f"วัน-เวลารับบริการ: {appt_date_str} เวลา {appt_time_str} น. | ช่องทาง: {r.get('mode_label') or '-'}",
    )

    ty -= 19
    for line in diag_lines:
        c.drawString(margin + 12, ty, line)
        ty -= 16

    # --- ตารางรายการค่ารักษาพยาบาล ---
    y = box_top - box_height - 26
    table_w = width - (margin * 2)

    # หัวตาราง
    c.setFillColor(navy)
    c.rect(margin, y - 24, table_w, 24, fill=1, stroke=0)
    c.setFillColor(colors.white)
    c.setFont(font_bold, 11)
    c.drawString(margin + 12, y - 16, 'ลำดับ')
    c.drawString(margin + 60, y - 16, 'รายการค่ารักษาพยาบาล / ค่าบริการ')
    c.drawRightString(width - margin - 12, y - 16, 'จำนวนเงิน (บาท)')

    # รายการที่ 1
    amount = float(r.get('price') or 0.0)
    visit_label = r.get('visit_label') or 'ปรึกษาแพทย์'
    row_y = y - 50
    c.setFillColor(colors.black)
    c.setStrokeColor(border_col)
    c.rect(margin, row_y - 8, table_w, 34, fill=0, stroke=1)
    c.setFont(font_reg, 11)
    c.drawString(margin + 20, row_y + 5, '1')
    c.drawString(margin + 60, row_y + 5, f'ค่าบริการปรึกษาแพทย์ทางไกล ({visit_label})')
    c.drawRightString(width - margin - 12, row_y + 5, f'{amount:,.2f}')

    # แถวสรุปยอดรวม
    sum_y = row_y - 38
    c.setFillColor(light_bg)
    c.rect(margin, sum_y - 8, table_w, 30, fill=1, stroke=1)
    c.setFillColor(colors.black)
    c.setFont(font_bold, 11)
    c.drawString(margin + 12, sum_y + 3, f'จำนวนเงินตัวอักษร: ({_baht_text(amount)})')
    c.drawRightString(width - margin - 12, sum_y + 3, f'ยอดชำระสุทธิ ฿{amount:,.2f}')

    # --- ข้อมูลอ้างอิงการชำระเงินและส่วนท้าย (Footer) ---
    fy = sum_y - 36
    c.setFillColor(slate)
    c.setFont(font_reg, 10)
    stripe_ref = r.get('stripe_session_id') or '-'
    c.drawString(margin, fy, 'ช่องทางการชำระเงิน: ชำระออนไลน์ผ่านระบบ Stripe (Paid)')
    fy -= 15
    c.drawString(margin, fy, f'รหัสอ้างอิงการชำระเงิน (Payment Ref): {stripe_ref}')

    # ช่องลายเซ็นผู้รับเงิน / ระบบอิเล็กทรอนิกส์
    sig_y = fy - 52
    c.setStrokeColor(border_col)
    c.line(width - margin - 190, sig_y, width - margin, sig_y)
    c.setFillColor(colors.black)
    c.setFont(font_reg, 10)
    c.drawCentredString(width - margin - 95, sig_y - 15, 'ผู้รับเงิน / ระบบออกใบเสร็จอิเล็กทรอนิกส์')
    c.setFillColor(slate)
    c.drawCentredString(width - margin - 95, sig_y - 30, '(เอกสารฉบับนี้สมบูรณ์โดยระบบอิเล็กทรอนิกส์)')

    # หมายเหตุด้านล่างสุดของหน้า
    c.setFont(font_reg, 9)
    c.drawCentredString(
        width / 2, 40,
        'เอกสารฉบับนี้ออกเมื่อการตรวจรักษาเสร็จสมบูรณ์ สามารถใช้เป็นหลักฐานประกอบการเบิกค่ารักษาพยาบาลได้',
    )

    c.showPage()
    c.save()
    return buffer.getvalue()
