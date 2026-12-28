# =============================================================================
# partner_location.py — ที่ตั้งของพาร์ทเนอร์บนแผนที่ (ตามเอกสาร "แผนที่แสดงที่ตั้งของพาร์ทเนอร์")
#   พาร์ทเนอร์: ปักหมุดบนแผนที่ / ตำแหน่งปัจจุบัน / วางลิงก์ Google Maps
#   exact (z16) = คลินิก ร้านยา และพาร์ทเนอร์ที่มีสถานที่ · area_only (z12) = แพทย์อิสระ
#   แสดงต่อสาธารณะเมื่อ Super Admin ยืนยันแล้วเท่านั้น · แก้ที่ตั้ง = ต้องตรวจใหม่
# =============================================================================
from __future__ import annotations

import html
import re
from urllib.parse import unquote, urljoin, urlparse

import folium
import requests
import streamlit as st
from folium.plugins import LocateControl
from sqlalchemy import Boolean, Column, DateTime, Index, Numeric, String, Text, select, text
from sqlalchemy.orm import DeclarativeBase
from streamlit_folium import st_folium

import partner_finance as pf
import user_directory as ud

TH_LAT, TH_LNG = (5.5, 20.5), (97.3, 105.7)
BKK = (13.7563, 100.5018)
ZOOM = {'exact': 16, 'area_only': 12}
PRECISION_BY_TYPE = {'solo_doctor': 'area_only'}          # ประเภทอื่นทั้งหมด = exact
PRECISION_TH = {'exact': 'ที่ตั้งจริง (ระดับอาคาร)', 'area_only': 'ระดับเขต / อำเภอ (ไม่เปิดเผยที่อยู่จริง)'}
AREA_DECIMALS = 2                                          # ~1.1 กม.
MAPS_HOSTS = {'maps.app.goo.gl', 'goo.gl', 'www.google.com', 'maps.google.com'}
SHORT_HOSTS = {'maps.app.goo.gl', 'goo.gl'}
MAX_HOPS = 5
STATUS = {'PENDING': ('🟡', 'รอตรวจสอบ'), 'REJECTED': ('🔴', 'ไม่ผ่าน ต้องแก้ไข'),
          'MISSING': ('⚪', 'ยังไม่ระบุที่ตั้ง'), 'VERIFIED': ('🟢', 'ยืนยันแล้ว')}
HIDDEN_TENANT = ('SUSPENDED', 'REJECTED', 'CLOSED', 'INACTIVE')
TYPE_CODE = {v['tenant_type']: k for k, v in pf.PARTNER_TYPES.items()}
COORD_RE = re.compile(r'^\s*(-?\d{1,3}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)\s*$')

_URL_COORD_PATTERNS = (
    re.compile(r'!3d(-?\d{1,3}\.\d+)!4d(-?\d{1,3}\.\d+)'),
    re.compile(r'@(-?\d{1,3}\.\d+),(-?\d{1,3}\.\d+)'),
    re.compile(r'[?&](?:q|ll|query|destination|center)=(-?\d{1,3}\.\d+)(?:,|%2C)(-?\d{1,3}\.\d+)', re.I),
    re.compile(r'/place/(-?\d{1,3}\.\d+),(-?\d{1,3}\.\d+)'),
)

_MANAGER_ROLES = (
    {'SOLO_DOCTOR', 'CLINIC_OWNER', 'PHARMACY_PHARMACIST'}
    | set(getattr(pf, 'PARTNER_ROLES', ()))
    | set(getattr(pf, 'EXTRA_ROLES', ()))
) - {'PATIENT', 'SUPER_ADMIN', 'DOCTOR_IN_CLINIC'}


# =============================================================================
# 1. โมเดลฐานข้อมูล
# =============================================================================
class LBase(DeclarativeBase):
    pass


class PartnerLocation(LBase):
    __tablename__ = 'partner_locations'

    tenant_id = Column(String(32), primary_key=True)
    precision = Column(String(16), nullable=False, default='exact')
    lat = Column(Numeric(9, 6), nullable=True)
    lng = Column(Numeric(9, 6), nullable=True)
    address = Column(Text, nullable=True)
    district = Column(String(128), nullable=True)
    province = Column(String(128), nullable=True)
    source_url = Column(Text, nullable=True)
    status = Column(String(16), nullable=False, default='PENDING')  # PENDING / VERIFIED / REJECTED
    is_verified = Column(Boolean, nullable=False, default=False)
    verified_by = Column(String(32), nullable=True)
    verified_at = Column(DateTime, nullable=True)
    reject_reason = Column(Text, nullable=True)
    updated_by = Column(String(32), nullable=True)
    updated_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index('ix_partner_loc_status', 'status', 'is_verified'),
    )


# =============================================================================
# 2. ตัวช่วยคำนวณ / ตรวจสอบพิกัด และแกะลิงก์ Google Maps
# =============================================================================
def precision_for_type(tenant_type: str | None) -> str:
    code = TYPE_CODE.get(tenant_type or '', (tenant_type or '').lower())
    return PRECISION_BY_TYPE.get(code, 'exact')


def is_in_thailand(lat: float, lng: float) -> bool:
    return TH_LAT[0] <= lat <= TH_LAT[1] and TH_LNG[0] <= lng <= TH_LNG[1]


def parse_coords(raw: str | None) -> tuple[float, float] | None:
    m = COORD_RE.match(raw or '')
    if not m:
        return None
    lat, lng = float(m.group(1)), float(m.group(2))
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return None
    return round(lat, 6), round(lng, 6)


def public_coords(lat: float, lng: float, precision: str) -> tuple[float, float]:
    if precision == 'area_only':
        return round(float(lat), AREA_DECIMALS), round(float(lng), AREA_DECIMALS)
    return round(float(lat), 6), round(float(lng), 6)


def nav_url(lat: float, lng: float) -> str:
    return f'https://www.google.com/maps/dir/?api=1&destination={float(lat):.6f},{float(lng):.6f}'


def _is_allowed_maps_url(url: str) -> bool:
    try:
        parsed = urlparse((url or '').strip())
    except ValueError:
        return False
    host = (parsed.hostname or '').lower()
    return parsed.scheme in ('http', 'https') and host in MAPS_HOSTS


def extract_coords_from_text(blob: str | None) -> tuple[float, float] | None:
    decoded = unquote(blob or '')
    for pat in _URL_COORD_PATTERNS:
        m = pat.search(decoded)
        if m:
            lat, lng = float(m.group(1)), float(m.group(2))
            if -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0:
                return round(lat, 6), round(lng, 6)
    return None


def resolve_maps_url(url: str) -> tuple[tuple[float, float] | None, str]:
    """แกะพิกัดจากลิงก์ Google Maps เท่านั้น (ป้องกัน SSRF ด้วยการตรวจ host ทุก hop)"""
    cur = (url or '').strip()
    if not _is_allowed_maps_url(cur):
        return None, 'รองรับเฉพาะลิงก์จาก Google Maps (maps.app.goo.gl หรือ google.com/maps) เท่านั้น'

    coords = extract_coords_from_text(cur)
    if coords:
        return coords, 'ดึงพิกัดจากลิงก์สำเร็จ'

    headers = {'User-Agent': 'Mozilla/5.0 (compatible; TelesevenBot/1.0)'}
    body_sample = ''
    for _ in range(MAX_HOPS):
        if not _is_allowed_maps_url(cur):
            return None, 'ลิงก์ปลายทางไม่ใช่ Google Maps จึงถูกปฏิเสธเพื่อความปลอดภัย'
        try:
            resp = requests.get(cur, allow_redirects=False, timeout=(4, 8), headers=headers)
        except requests.RequestException:
            return None, 'ไม่สามารถเปิดลิงก์ Google Maps ได้ในขณะนี้ กรุณาลองใหม่หรือปักหมุดบนแผนที่แทน'

        if 300 <= resp.status_code < 400 and resp.headers.get('Location'):
            cur = urljoin(cur, resp.headers['Location'])
            coords = extract_coords_from_text(cur)
            if coords:
                return coords, 'ดึงพิกัดจากลิงก์สำเร็จ'
            continue

        body_sample = resp.text[:40000] if resp.text else ''
        break

    coords = extract_coords_from_text(cur) or extract_coords_from_text(body_sample)
    if coords:
        return coords, 'ดึงพิกัดจากลิงก์สำเร็จ'
    return None, 'ไม่พบพิกัดในลิงก์นี้ กรุณาคัดลอกลิงก์แชร์จากปุ่ม "แชร์" ใน Google Maps หรือคลิกปักหมุดบนแผนที่'


# =============================================================================
# 3. สิทธิ์พาร์ทเนอร์ / การแจ้งเตือน / สรุปบรรทัดที่ตั้ง
# =============================================================================
def partner_tenant(core, ctx: dict | None) -> dict | None:
    """คืนข้อมูลเทนแนนต์ของพาร์ทเนอร์ที่มีสิทธิ์จัดการที่ตั้ง (คืน None หากไม่ใช่พาร์ทเนอร์)"""
    if not ctx:
        return None
    if ctx.get('role') not in _MANAGER_ROLES or ctx.get('tenant_type') == 'PLATFORM':
        return None
    tid = ctx.get('tenant_id')
    if not tid:
        return None
    with core.db_session() as db:
        tenant = db.get(core.Tenant, tid)
        if tenant is None or tenant.type == 'PLATFORM':
            return None
        return {'id': tenant.id, 'name': tenant.name, 'type': tenant.type, 'status': tenant.status}


def reminder(core, ctx: dict | None, loc_page=None) -> None:
    """แสดงแบนเนอร์เตือนพาร์ทเนอร์ที่ยังไม่ระบุที่ตั้ง หรือไม่ผ่านการตรวจสอบ"""
    pt = partner_tenant(core, ctx)
    if not pt:
        return
    with core.db_session() as db:
        loc = db.get(PartnerLocation, pt['id'])

    if loc is None or loc.lat is None or loc.lng is None:
        c1, c2 = st.columns([4, 1])
        c1.warning('📍 คุณยังไม่ได้ระบุที่ตั้งบนแผนที่ — กรุณาปักหมุดที่ตั้งเพื่อให้ผู้รับบริการค้นหาพบ')
        if loc_page is not None:
            with c2:
                st.page_link(loc_page, label='ระบุที่ตั้งเลย', icon='📍')
    elif loc.status == 'REJECTED':
        reason = f' ({loc.reject_reason})' if loc.reject_reason else ''
        c1, c2 = st.columns([4, 1])
        c1.error(f'🔴 ที่ตั้งของคุณไม่ผ่านการตรวจสอบ{reason} — กรุณาแก้ไขและส่งตรวจใหม่')
        if loc_page is not None:
            with c2:
                st.page_link(loc_page, label='แก้ไขที่ตั้ง', icon='📍')


def location_line(core, tenant_id: str, as_html: bool = False) -> str:
    """สร้างข้อความสรุปที่ตั้งสำหรับวางในการ์ดแพทย์ (คืน '' หากยังไม่ผ่านการยืนยัน)"""
    with core.db_session() as db:
        loc = db.get(PartnerLocation, tenant_id)
    if loc is None or not loc.is_verified or loc.status != 'VERIFIED' or loc.lat is None or loc.lng is None:
        return ''

    area = ' '.join(p for p in [loc.district, loc.province] if p).strip() or 'ประเทศไทย'
    if loc.precision == 'area_only':
        text_out = f'📍 {area} · ✓ ยืนยันพื้นที่แล้ว'
        return html.escape(text_out) if as_html else text_out

    url = nav_url(float(loc.lat), float(loc.lng))
    if as_html:
        return (
            f'📍 {html.escape(area)} · ✓ ยืนยันที่ตั้งแล้ว · '
            f'<a href="{html.escape(url)}" target="_blank" rel="noopener">นำทาง</a>'
        )
    return f'📍 {area} · ✓ ยืนยันที่ตั้งแล้ว · [นำทาง]({url})'


# =============================================================================
# 4. หน้าจัดการที่ตั้งของพาร์ทเนอร์ (/my-location)
# =============================================================================
def _build_picker_map(lat: float, lng: float, precision: str) -> folium.Map:
    m = folium.Map(location=[lat, lng], zoom_start=ZOOM.get(precision, 15), tiles='OpenStreetMap')
    LocateControl(auto_start=False, strings={'title': 'ไปยังตำแหน่งปัจจุบันของฉัน'}).add_to(m)
    if precision == 'area_only':
        p_lat, p_lng = public_coords(lat, lng, 'area_only')
        folium.Circle(
            location=[p_lat, p_lng],
            radius=1200,
            color='#4B2FD6',
            fill=True,
            fill_opacity=0.18,
            tooltip='ขอบเขตพื้นที่ที่จะแสดงต่อสาธารณะ (~1 กม.)',
        ).add_to(m)
    folium.Marker(
        location=[lat, lng],
        tooltip='ตำแหน่งที่ตั้งที่เลือก',
        icon=folium.Icon(color='purple', icon='map-marker', prefix='fa'),
    ).add_to(m)
    return m


def render_partner_page(core, ctx: dict) -> None:
    st.title('📍 ที่ตั้งของฉันบนแผนที่')
    core.show_flash()

    pt = partner_tenant(core, ctx)
    if not pt:
        st.info('หน้านี้สำหรับพาร์ทเนอร์ (คลินิก ร้านยา แพทย์อิสระ และผู้ให้บริการในเครือข่าย) เท่านั้น')
        return

    tid = pt['id']
    precision = precision_for_type(pt['type'])

    with core.db_session() as db:
        loc = db.get(PartnerLocation, tid)

    st.caption(f"{pt['name']} · รูปแบบการแสดงผล: **{PRECISION_TH[precision]}**")

    cur_status = 'MISSING' if (loc is None or loc.lat is None or loc.lng is None) else loc.status
    icon, label = STATUS.get(cur_status, ('⚪', cur_status))
    if cur_status == 'VERIFIED':
        st.success(f'{icon} สถานะที่ตั้ง: **{label}** (แสดงบนแผนที่สาธารณะ `/map` แล้ว)')
    elif cur_status == 'PENDING':
        st.warning(f'{icon} สถานะที่ตั้ง: **{label}** (รอผู้ดูแลแพลตฟอร์มยืนยันก่อนแสดงต่อสาธารณะ)')
    elif cur_status == 'REJECTED':
        st.error(f"{icon} สถานะที่ตั้ง: **{label}** — เหตุผล: {loc.reject_reason or '-'}")
    else:
        st.info(f'{icon} สถานะที่ตั้ง: **{label}** — เลือกวิธีระบุพิกัดด้านล่างแล้วกดบันทึก')

    if precision == 'area_only':
        st.info('🔒 สำหรับแพทย์อิสระ ระบบจะแสดงเฉพาะ **วงกลมระดับเขต/อำเภอ** บนแผนที่สาธารณะ ไม่เปิดเผยที่อยู่จริงและไม่มีลิงก์นำทาง')

    # เตรียมค่าพิกัดใน session_state
    k_lat = f'pl_lat_{tid}'
    k_lng = f'pl_lng_{tid}'
    k_coord = f'pl_coord_{tid}'
    k_click = f'pl_click_{tid}'

    if k_lat not in st.session_state:
        init_lat = float(loc.lat) if (loc and loc.lat is not None) else BKK[0]
        init_lng = float(loc.lng) if (loc and loc.lng is not None) else BKK[1]
        st.session_state[k_lat] = init_lat
        st.session_state[k_lng] = init_lng
        st.session_state[k_coord] = f'{init_lat:.6f}, {init_lng:.6f}'

    # วิธีที่ 1: วางลิงก์ Google Maps
    st.subheader('1) ดึงพิกัดจากลิงก์ Google Maps (ทางเลือก)')
    c_url, c_btn = st.columns([4, 1])
    maps_url = c_url.text_input(
        'วางลิงก์แชร์จาก Google Maps',
        value=(loc.source_url or '') if loc else '',
        placeholder='https://maps.app.goo.gl/... หรือ https://www.google.com/maps/...',
        key=f'pl_url_{tid}',
    )
    if c_btn.button('ดึงพิกัด', key=f'pl_fetch_{tid}', use_container_width=True):
        coords, msg = resolve_maps_url(maps_url)
        if coords:
            st.session_state[k_lat], st.session_state[k_lng] = coords
            st.session_state[k_coord] = f'{coords[0]:.6f}, {coords[1]:.6f}'
            st.success(f'{msg}: {coords[0]:.6f}, {coords[1]:.6f}')
            st.rerun()
        else:
            st.error(msg)

    # วิธีที่ 2: คลิกปักหมุดบนแผนที่ / ใช้ตำแหน่งปัจจุบัน (◎)
    st.subheader('2) คลิกปักหมุดบนแผนที่ หรือกดปุ่ม ◎ เพื่อใช้ตำแหน่งปัจจุบัน')
    fmap = _build_picker_map(st.session_state[k_lat], st.session_state[k_lng], precision)
    map_out = st_folium(fmap, height=420, use_container_width=True, key=f'pl_map_{tid}',
                        returned_objects=['last_clicked'])
    clicked = (map_out or {}).get('last_clicked')
    if clicked and clicked.get('lat') is not None and clicked.get('lng') is not None:
        click_pair = (round(float(clicked['lat']), 6), round(float(clicked['lng']), 6))
        if st.session_state.get(k_click) != click_pair:
            st.session_state[k_click] = click_pair
            st.session_state[k_lat], st.session_state[k_lng] = click_pair
            st.session_state[k_coord] = f'{click_pair[0]:.6f}, {click_pair[1]:.6f}'
            st.rerun()

    # วิธีที่ 3: ตรวจ/พิมพ์พิกัดและรายละเอียดที่อยู่แล้วบันทึก
    st.subheader('3) ตรวจสอบพิกัดและบันทึก')
    with st.form(f'pl_form_{tid}'):
        coord_text = st.text_input('พิกัด (ละติจูด, ลองจิจูด)', key=k_coord,
                                   help='พิมพ์เองได้ เช่น 13.756300, 100.501800 (ต้องอยู่ในประเทศไทย)')
        c1, c2 = st.columns(2)
        district = c1.text_input('เขต / อำเภอ', value=(loc.district or '') if loc else '', max_chars=120)
        province = c2.text_input('จังหวัด', value=(loc.province or '') if loc else '', max_chars=120)
        addr_label = 'ที่อยู่สำหรับแสดงบนแผนที่' if precision == 'exact' else 'หมายเหตุที่อยู่ (เก็บไว้ให้ผู้ดูแลตรวจ ไม่แสดงต่อสาธารณะ)'
        address = st.text_area(addr_label, value=(loc.address or '') if loc else '', height=80)
        submitted = st.form_submit_button('บันทึกที่ตั้ง (ส่งให้ผู้ดูแลตรวจสอบ)', type='primary')

    if submitted:
        parsed = parse_coords(coord_text)
        if not parsed:
            st.error('รูปแบบพิกัดไม่ถูกต้อง กรุณาระบุเป็น "ละติจูด, ลองจิจูด" เช่น 13.7563, 100.5018')
            return
        lat_val, lng_val = parsed
        if not is_in_thailand(lat_val, lng_val):
            st.error('พิกัดอยู่นอกประเทศไทย กรุณาตรวจสอบและปักหมุดใหม่อีกครั้ง')
            return
        if maps_url.strip() and not _is_allowed_maps_url(maps_url):
            st.error('ลิงก์ที่กรอกไม่ใช่ลิงก์ Google Maps กรุณาลบออกหรือใส่ลิงก์ Google Maps ที่ถูกต้อง')
            return

        with core.db_session() as db:
            rec = db.get(PartnerLocation, tid)
            if rec is None:
                rec = PartnerLocation(tenant_id=tid)
                db.add(rec)
            rec.precision = precision
            rec.lat = lat_val
            rec.lng = lng_val
            rec.district = core.clip(district, 128)
            rec.province = core.clip(province, 128)
            rec.address = (address or '').strip()
            rec.source_url = maps_url.strip() or None
            # ทุกครั้งที่แก้ไขพิกัด/ที่ตั้ง ต้องกลับไปรอตรวจใหม่และซ่อนจาก /map ทันที
            rec.status = 'PENDING'
            rec.is_verified = False
            rec.verified_by = None
            rec.verified_at = None
            rec.reject_reason = None
            rec.updated_by = ctx['user_id']
            rec.updated_at = core.utc_now()
            core.audit(db, ctx['user_id'], tid, 'LOCATION_SUBMIT', 'partner_location', tid,
                       f'{lat_val:.6f},{lng_val:.6f} ({precision})')

        st.session_state[k_lat], st.session_state[k_lng] = lat_val, lng_val
        core.flash(True, 'บันทึกที่ตั้งเรียบร้อยแล้ว (สถานะ: รอผู้ดูแลแพลตฟอร์มตรวจสอบ)')


# =============================================================================
# 5. แผนที่สาธารณะ (/map)
# =============================================================================
def render_public_map(core) -> None:
    st.title('🗺️ แผนที่พาร์ทเนอร์ Teleseven')
    st.caption('แสดงเฉพาะคลินิก ร้านยา แพทย์อิสระ และพาร์ทเนอร์ที่ผ่านการยืนยันที่ตั้งแล้วเท่านั้น')

    with core.db_session() as db:
        rows = db.execute(
            select(PartnerLocation, core.Tenant)
            .join(core.Tenant, core.Tenant.id == PartnerLocation.tenant_id)
            .where(
                PartnerLocation.status == 'VERIFIED',
                PartnerLocation.is_verified.is_(True),
                PartnerLocation.lat.isnot(None),
                PartnerLocation.lng.isnot(None),
                core.Tenant.status.notin_(HIDDEN_TENANT),
            )
            .order_by(core.Tenant.name)
        ).all()

    if not rows:
        st.info('ยังไม่มีพาร์ทเนอร์ที่ผ่านการยืนยันที่ตั้งในขณะนี้')
        return

    type_labels = core.TENANT_TYPE_LABEL
    avail_types = sorted({t.type for _, t in rows})
    c1, c2 = st.columns([2, 1])
    q = c1.text_input('ค้นหาชื่อพาร์ทเนอร์ เขต/อำเภอ หรือจังหวัด', placeholder='เช่น คลินิกสมิติ, บางกะปิ, กรุงเทพฯ')
    chosen_types = c2.multiselect(
        'ประเภทพาร์ทเนอร์',
        avail_types,
        default=avail_types,
        format_func=lambda x: type_labels.get(x, x),
    )

    q_low = (q or '').strip().lower()
    filtered = []
    for loc, tenant in rows:
        if tenant.type not in chosen_types:
            continue
        if q_low:
            hay = ' '.join([
                tenant.name or '',
                loc.district or '',
                loc.province or '',
                loc.address or '' if loc.precision == 'exact' else '',
            ]).lower()
            if q_low not in hay:
                continue
        filtered.append((loc, tenant))

    if not filtered:
        st.warning('ไม่พบพาร์ทเนอร์ที่ตรงกับเงื่อนไขการค้นหา')
        return

    # คำนวณจุดกึ่งกลางแผนที่
    pts = [public_coords(float(loc.lat), float(loc.lng), loc.precision) for loc, _ in filtered]
    center_lat = sum(p[0] for p in pts) / len(pts)
    center_lng = sum(p[1] for p in pts) / len(pts)
    zoom_start = 13 if len(filtered) == 1 else 11

    fmap = folium.Map(location=[center_lat, center_lng], zoom_start=zoom_start, tiles='OpenStreetMap')
    LocateControl(auto_start=False, strings={'title': 'ตำแหน่งของฉัน'}).add_to(fmap)

    for (loc, tenant), (p_lat, p_lng) in zip(filtered, pts):
        t_label = type_labels.get(tenant.type, tenant.type)
        area = ' '.join(p for p in [loc.district, loc.province] if p).strip()

        if loc.precision == 'area_only':
            popup_html = (
                f"<b>{html.escape(tenant.name)}</b><br>"
                f"<small>{html.escape(t_label)} · พื้นที่ให้บริการระดับเขต/อำเภอ</small>"
                + (f"<br>{html.escape(area)}" if area else '')
            )
            folium.Circle(
                location=[p_lat, p_lng],
                radius=1200,
                color='#4B2FD6',
                fill=True,
                fill_opacity=0.22,
                tooltip=f'{tenant.name} ({t_label})',
                popup=folium.Popup(popup_html, max_width=280),
            ).add_to(fmap)
        else:
            addr_line = f"<br>{html.escape(loc.address)}" if loc.address else (f"<br>{html.escape(area)}" if area else '')
            gmaps = nav_url(p_lat, p_lng)
            popup_html = (
                f"<b>{html.escape(tenant.name)}</b><br>"
                f"<small>{html.escape(t_label)}</small>"
                f"{addr_line}<br>"
                f'<a href="{html.escape(gmaps)}" target="_blank" rel="noopener">🧭 นำทางด้วย Google Maps</a>'
            )
            pin_color = 'green' if tenant.type == 'PHARMACY' else 'purple'
            folium.Marker(
                location=[p_lat, p_lng],
                tooltip=f'{tenant.name} ({t_label})',
                popup=folium.Popup(popup_html, max_width=300),
                icon=folium.Icon(color=pin_color, icon='plus-sign'),
            ).add_to(fmap)

    st_folium(fmap, height=500, use_container_width=True, key='pl_public_map', returned_objects=[])

    st.subheader(f'รายชื่อพาร์ทเนอร์ ({len(filtered)} แห่ง)')
    for loc, tenant in filtered:
        t_label = type_labels.get(tenant.type, tenant.type)
        area = ' '.join(p for p in [loc.district, loc.province] if p).strip() or '-'
        with st.container(border=True):
            c_info, c_act = st.columns([4, 1])
            c_info.markdown(f"**{tenant.name}** · {t_label}")
            if loc.precision == 'area_only':
                c_info.caption(f'📍 พื้นที่ให้บริการ: {area} (แสดงระดับเขต/อำเภอเพื่อความเป็นส่วนตัว)')
            else:
                addr_show = loc.address or area
                c_info.caption(f'📍 {addr_show}')
                c_act.link_button('🧭 นำทาง', nav_url(float(loc.lat), float(loc.lng)), use_container_width=True)


# =============================================================================
# 6. แท็บหลังบ้าน Super Admin (ตรวจสอบที่ตั้งพาร์ทเนอร์)
# =============================================================================
def render_admin(core, ctx: dict) -> None:
    st.subheader('📍 ตรวจสอบและยืนยันที่ตั้งพาร์ทเนอร์')
    if ctx.get('role') != 'SUPER_ADMIN':
        st.error('สำหรับผู้ดูแลแพลตฟอร์มเท่านั้น')
        return

    with core.db_session() as db:
        rows = db.execute(
            select(PartnerLocation, core.Tenant)
            .join(core.Tenant, core.Tenant.id == PartnerLocation.tenant_id)
            .order_by(PartnerLocation.updated_at.desc())
        ).all()

    pending = [(loc, t) for loc, t in rows if loc.status == 'PENDING']
    verified = [(loc, t) for loc, t in rows if loc.status == 'VERIFIED']
    rejected = [(loc, t) for loc, t in rows if loc.status == 'REJECTED']

    m = st.columns(3)
    m[0].metric('🟡 รอตรวจสอบ', len(pending))
    m[1].metric('🟢 ยืนยันแล้ว', len(verified))
    m[2].metric('🔴 ไม่ผ่าน / รอแก้ไข', len(rejected))

    st.markdown('#### คิวรอตรวจสอบ')
    if not pending:
        st.success('ไม่มีรายการที่ตั้งค้างตรวจสอบ')

    for loc, tenant in pending:
        t_label = core.TENANT_TYPE_LABEL.get(tenant.type, tenant.type)
        lat_val, lng_val = float(loc.lat), float(loc.lng)
        with st.container(border=True):
            st.markdown(f"**{tenant.name}** ({t_label}) · รูปแบบ: {PRECISION_TH.get(loc.precision, loc.precision)}")
            st.caption(
                f"พิกัด: `{lat_val:.6f}, {lng_val:.6f}` · เขต/จังหวัด: {loc.district or '-'} / {loc.province or '-'} · "
                f"อัปเดตเมื่อ {core.fmt_dt(loc.updated_at)}"
            )
            if loc.address:
                st.write(f'ที่อยู่: {loc.address}')
            if loc.source_url:
                st.caption(f'ลิงก์ต้นทาง: {loc.source_url}')

            preview_map = _build_picker_map(lat_val, lng_val, loc.precision)
            st_folium(preview_map, height=240, use_container_width=True,
                      key=f'pl_adm_map_{tenant.id}', returned_objects=[])

            chk = st.checkbox('ยืนยันว่าตรวจสอบพิกัดและที่ตั้งของพาร์ทเนอร์นี้ถูกต้องแล้ว',
                              key=f'pl_adm_chk_{tenant.id}')
            reason = st.text_input('เหตุผล (กรอกเฉพาะกรณีไม่อนุมัติ)', key=f'pl_adm_rsn_{tenant.id}')
            b1, b2 = st.columns(2)
            do_approve = b1.button('ยืนยันที่ตั้ง', key=f'pl_adm_ok_{tenant.id}', type='primary', disabled=not chk)
            do_reject = b2.button('ไม่อนุมัติ (ให้แก้ไข)', key=f'pl_adm_no_{tenant.id}')

            if do_approve or do_reject:
                with core.db_session() as db:
                    rec = db.get(PartnerLocation, tenant.id)
                    if do_approve:
                        rec.status = 'VERIFIED'
                        rec.is_verified = True
                        rec.verified_by = ctx['user_id']
                        rec.verified_at = core.utc_now()
                        rec.reject_reason = None
                        core.audit(db, ctx['user_id'], tenant.id, 'LOCATION_VERIFY', 'partner_location', tenant.id)
                        msg = f'ยืนยันที่ตั้งของ {tenant.name} แล้ว (แสดงบน /map ทันที)'
                    else:
                        rec.status = 'REJECTED'
                        rec.is_verified = False
                        rec.verified_by = None
                        rec.verified_at = None
                        rec.reject_reason = core.clip(reason, 500) or 'ข้อมูลพิกัดหรือที่อยู่ไม่ชัดเจน'
                        core.audit(db, ctx['user_id'], tenant.id, 'LOCATION_REJECT', 'partner_location',
                                   tenant.id, rec.reject_reason)
                        msg = f'ส่งกลับให้ {tenant.name} แก้ไขที่ตั้งแล้ว'
            
