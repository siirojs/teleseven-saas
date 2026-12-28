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
COORD_RE = re.compile(r'^\s*(-?\d{1,3}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)\s*

---

## ขั้นที่ 3: เชื่อมกับ `app.py` (6 จุด)

**จุดที่ 1 · import**
**ค้นหา:** `import user_directory as ud` แล้ววางบรรทัดนี้ไว้**ใต้**บรรทัดนั้น
```python
import partner_location as pl