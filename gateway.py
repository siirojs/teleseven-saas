# =============================================================================
# gateway.py — ประตูเข้าระบบ app.teleseven.org (เชื่อมกับหน้า Landing www.teleseven.org)
#
#   /login                               เข้าสู่ระบบ (User / Password / Login / ลงทะเบียน)
#   /login?tab=register&type=<code>      ลงทะเบียนตามประเภทที่เลือกจาก Landing
#   จำการเข้าสู่ระบบด้วย cookie 7 วัน    รีเฟรช เปิดแท็บใหม่ หรือกลับจาก Stripe ไม่หลุด
#   ใบสมัครพาร์ทเนอร์                    Admin อนุมัติแล้วระบบสร้างบัญชีให้อัตโนมัติ
#
# ไฟล์นี้ไม่ import app.py — app.py ส่งทุกอย่างมาให้ผ่านตัวแปร core
# =============================================================================
from __future__ import annotations

import json
import re
import secrets
import time as _time
import uuid
from datetime import datetime, timedelta, timezone

import streamlit as st
import streamlit.components.v1 as components
from sqlalchemy import Column, DateTime, Integer, LargeBinary, String, Text, select
from sqlalchemy.orm import DeclarativeBase

COOKIE_NAME = 't7_session'
SESSION_DAYS = 7
MAX_DOC_BYTES = 10 * 1024 * 1024
EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+

---

## แก้ `app.py` (7 จุด แต่ละจุดแทนทั้งฟังก์ชันหรือทั้งบรรทัด)

**จุดที่ 1:** ใต้บรรทัด `import Doctor_appointment as da` ให้เพิ่ม
```python
import gateway as gw