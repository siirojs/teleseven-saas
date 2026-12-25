# =============================================================================
# brand.py — โลโก้และเครื่องหมายการค้า Teleseven HEALTH (แหล่งเดียวของเว็บและแอป)
#   แอปใช้ค่าในไฟล์นี้โดยตรง
#   เว็บไซต์: รัน  python3 brand.py  เพื่อสร้างไฟล์ SVG ใน website/static/brand/
# สีตาม Brand Guidelines Rev 1.0
# =============================================================================
from __future__ import annotations

import base64
from pathlib import Path

DEEP = '#231158'      # Deep Royal Indigo (Primary)
INDIGO = '#3B1E8A'    # Brand Indigo (Accent)
VIOLET = '#6C47FF'    # Electric Violet
WHITE = '#FFFFFF'
LILAC = '#D8CEFF'
FONT = "'Plus Jakarta Sans','Inter','Segoe UI',system-ui,-apple-system,Helvetica,Arial,sans-serif"

# สัญลักษณ์ หัวใจ + ชีพจร + เลข 7 (สำหรับโลโก้แนวนอน)
_MARK = ('<path d="M12 43 H19 L25 32 L31 53 L36 43 H41"/>'
         '<path d="M12 43 C8 34 10 21 21 16 C30 12 38 17 42 24 C46 17 54 12 63 16 C74 21 76 34 72 43"/>'
         '<path d="M13.5 46.5 L42 73 L70.5 46.5"/>'
         '<path d="M29 27 H53 L39 60"/>'
         '<path d="M47 43 H52 L56 36 L60 49 L64 43 H72"/>')

# สัญลักษณ์ขนาดไอคอน 64x64
_ICON = ('<path d="M10 33 H15 L19.5 24.5 L24 41 L28 33 H31.5"/>'
         '<path d="M10 33 C7 26 8.5 16 17 12.5 C23.5 9.5 29.5 13 32 18.5 C34.5 13 40.5 9.5 47 12.5 '
         'C55.5 16 57 26 54 33"/>'
         '<path d="M11.5 36 L32 55 L52.5 36"/>'
         '<path d="M22.5 21 H40.5 L30 45.5"/>'
         '<path d="M36 33 H39.5 L42.5 27.5 L45.5 37.5 L48.5 33 H54"/>')


def logo_svg(variant: str = 'color') -> str:
    """โลโก้แนวนอน · variant: 'color' (พื้นสว่าง) หรือ 'white' (พื้นเข้ม)"""
    if variant == 'white':
        defs, stroke, word, sub = '', WHITE, WHITE, LILAC
    else:
        defs = ('<defs><linearGradient id="t7g" x1="8" y1="8" x2="76" y2="76" gradientUnits="userSpaceOnUse">'
                f'<stop offset="0" stop-color="{INDIGO}"/><stop offset="1" stop-color="{VIOLET}"/>'
                '</linearGradient></defs>')
        stroke, word, sub = 'url(#t7g)', DEEP, VIOLET
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 284 84" width="284" height="84" '
            'role="img" aria-label="Teleseven HEALTH"><title>Teleseven HEALTH</title>' + defs +
            f'<g fill="none" stroke="{stroke}" stroke-width="4.2" stroke-linecap="round" '
            f'stroke-linejoin="round">{_MARK}</g>'
            f'<text x="92" y="45" fill="{word}" font-family="{FONT}" font-size="34" font-weight="800" '
            'textLength="180" lengthAdjust="spacingAndGlyphs">Teleseven</text>'
            f'<text x="94" y="70" fill="{sub}" font-family="{FONT}" font-size="17" font-weight="800" '
            'letter-spacing="5" textLength="112" lengthAdjust="spacing">HEALTH</text></svg>')


def favicon_svg() -> str:
    """ไอคอนสี่เหลี่ยมสำหรับแท็บเบราว์เซอร์และไอคอนแอป"""
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">'
            '<defs><linearGradient id="t7bg" x1="0" y1="0" x2="64" y2="64" gradientUnits="userSpaceOnUse">'
            f'<stop offset="0" stop-color="{DEEP}"/><stop offset=".5" stop-color="{INDIGO}"/>'
            f'<stop offset="1" stop-color="{VIOLET}"/></linearGradient></defs>'
            '<rect width="64" height="64" rx="16" fill="url(#t7bg)"/>'
            f'<g fill="none" stroke="{WHITE}" stroke-width="3.4" stroke-linecap="round" '
            f'stroke-linejoin="round">{_ICON}</g></svg>')


LOGO_COLOR = logo_svg('color')
LOGO_WHITE = logo_svg('white')
FAVICON = favicon_svg()


def data_uri(svg: str) -> str:
    return 'data:image/svg+xml;base64,' + base64.b64encode(svg.encode('utf-8')).decode()


def img(svg: str, height: int = 44, center: bool = False) -> str:
    """แท็ก <img> สำหรับวางใน st.markdown(..., unsafe_allow_html=True)"""
    style = f'height:{int(height)}px;width:auto;display:block' + (';margin:0 auto' if center else '')
    return f'<img src="{data_uri(svg)}" alt="Teleseven HEALTH" style="{style}">'


if __name__ == '__main__':
    out = Path(__file__).resolve().parent / 'website' / 'static' / 'brand'
    out.mkdir(parents=True, exist_ok=True)
    files = {'teleseven-logo-light.svg': LOGO_COLOR, 'teleseven-logo-white.svg': LOGO_WHITE,
             'favicon.svg': FAVICON}
    for name, svg in files.items():
        (out / name).write_text(svg, encoding='utf-8')
        print('สร้างไฟล์', out / name)