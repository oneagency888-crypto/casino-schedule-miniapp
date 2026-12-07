"""
급여 발송 후 관리자(루이스)에게 요약 이미지를 텔레그램으로 발송.

사용법:
  python scripts/send_admin_summary.py employee              # 탭은 SHEET_TAB_NAME
  python scripts/send_admin_summary.py employee "11/23-12/06"
  python scripts/send_admin_summary.py supervisor "May"

- 요약 내용: No / Name / Nick Name / Unit / Days of working / Allowance / USDT + 합계
- 발송 대상: ADMIN_CHAT_ID (없으면 TEST_CHAT_ID)
- send_payroll.py가 남긴 payroll_result.txt가 있으면 성공/실패 인원수를 캡션에 포함
"""
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests
from PIL import Image, ImageDraw, ImageFont

from src.config import TELEGRAM_BOT_TOKEN, TEST_CHAT_ID, PROFILES
from src.sheets import (
    get_worksheet,
    _parse_number,
    _get_cell,
    _find_col_by_headers,
    _detect_supervisor_columns,
)
from src.config import DATA_START_ROW

FONT_DIR = "/usr/share/fonts/truetype/dejavu"
RESULT_FILE = "payroll_result.txt"


def _font(size, bold=False):
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    path = os.path.join(FONT_DIR, name)
    try:
        return ImageFont.truetype(path, size)
    except OSError:
        return ImageFont.load_default()


def collect_summary(profile, tab_name=None):
    p = PROFILES[profile]
    ws = get_worksheet(p["spreadsheet_id"], tab_name)
    all_values = ws.get_all_values()
    period = ws.title

    if profile == "supervisor":
        p = _detect_supervisor_columns(all_values, p)

    days_col = _find_col_by_headers(all_values, ["Days of working", "Working days", "Days"])
    allowance_col = p.get("allowance_col")
    if allowance_col is None:
        allowance_col = _find_col_by_headers(all_values, ["Allowance"])

    rows = []
    total_allowance = 0.0
    total_usdt = 0.0

    for row_idx in range(DATA_START_ROW - 1, len(all_values)):
        row = all_values[row_idx]
        name = _get_cell(row, p["name_col"]).strip()
        if not name:
            continue
        usdt = _parse_number(_get_cell(row, p["usdt_col"]))
        if usdt == 0.0:
            continue

        if days_col is not None:
            days = _get_cell(row, days_col).strip()
        else:
            # 시트에 Days 컬럼이 없으면 근무시간이 0보다 큰 날 수로 계산
            days = str(sum(
                1 for c in range(p["hours_start"], p["hours_end"] + 1)
                if _parse_number(_get_cell(row, c)) > 0
            ))

        allowance = 0.0
        if allowance_col is not None:
            allowance = _parse_number(_get_cell(row, allowance_col))

        rows.append({
            "name": name,
            "nick": _get_cell(row, p["nick_name_col"]).strip(),
            "unit": _get_cell(row, p["unit_col"]).strip(),
            "days": days,
            "allowance": allowance,
            "usdt": usdt,
        })
        total_allowance += allowance
        total_usdt += usdt

    return period, rows, total_allowance, total_usdt


def render_image(period, rows, total_allowance, total_usdt):
    headers = ["No.", "Name", "Nick Name", "Unit", "Days", "Allowance", "USDT"]
    table = []
    for i, r in enumerate(rows, 1):
        table.append([
            str(i), r["name"], r["nick"], r["unit"], r["days"],
            f"P{r['allowance']:,.0f}" if r["allowance"] else "-",
            f"${r['usdt']:,.2f}",
        ])
    table.append(["", "", "", "", "TOTAL", f"P{total_allowance:,.0f}", f"${total_usdt:,.2f}"])

    f_title = _font(22, bold=True)
    f_head = _font(18, bold=True)
    f_cell = _font(18)

    pad_x, pad_y = 14, 10
    tmp = Image.new("RGB", (10, 10))
    d = ImageDraw.Draw(tmp)

    def w(text, font):
        return d.textbbox((0, 0), text, font=font)[2]

    col_w = []
    for c in range(len(headers)):
        widest = w(headers[c], f_head)
        for row in table:
            widest = max(widest, w(row[c], f_cell))
        col_w.append(widest + pad_x * 2)

    row_h = 40
    title_h = 56
    width = sum(col_w) + 2
    height = title_h + row_h * (len(table) + 1) + 2

    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)

    # 제목 바 (검정)
    draw.rectangle([0, 0, width, title_h], fill="black")
    draw.text((pad_x, (title_h - 22) // 2),
              f"Salary Period : {period}", font=f_title, fill="white")

    pink = (248, 222, 230)
    grey = (240, 240, 240)

    y = title_h
    # 헤더 행
    x = 0
    for c, h in enumerate(headers):
        fill = pink if headers[c] in ("Allowance", "Days") else grey
        draw.rectangle([x, y, x + col_w[c], y + row_h], fill=fill, outline="black")
        draw.text((x + pad_x, y + (row_h - 18) // 2), h, font=f_head, fill="black")
        x += col_w[c]
    y += row_h

    for r_idx, row in enumerate(table):
        is_total = r_idx == len(table) - 1
        x = 0
        for c, cell in enumerate(row):
            fill = "white"
            if headers[c] in ("Allowance", "Days") and not is_total:
                fill = pink
            if is_total:
                fill = grey
            draw.rectangle([x, y, x + col_w[c], y + row_h], fill=fill, outline="black")
            font = f_head if is_total else f_cell
            draw.text((x + pad_x, y + (row_h - 18) // 2), cell, font=font, fill="black")
            x += col_w[c]
        y += row_h

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


def send_photo(chat_id, photo_buf, caption):
    resp = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto",
        data={"chat_id": chat_id, "caption": caption},
        files={"photo": ("summary.png", photo_buf, "image/png")},
        timeout=30,
    )
    resp.raise_for_status()
    result = resp.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API error: {result}")
    return result


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    profile = args[0] if len(args) >= 1 else "employee"
    tab_name = args[1] if len(args) >= 2 else None

    admin_chat_id = os.environ.get("ADMIN_CHAT_ID", "") or TEST_CHAT_ID
    if not admin_chat_id:
        print("ADMIN_CHAT_ID / TEST_CHAT_ID가 없어 요약을 발송하지 않습니다.")
        return

    period, rows, total_allowance, total_usdt = collect_summary(profile, tab_name)
    if not rows:
        print("요약할 데이터가 없습니다.")
        return

    caption = f"[급여 발송 요약] {period} ({profile})"
    if os.path.exists(RESULT_FILE):
        try:
            with open(RESULT_FILE) as f:
                success, failed, skipped = f.read().strip().split(",")
            caption += f"\n발송: 성공 {success}명 / 실패 {failed}명 / chat_id 없음 {skipped}명"
        except (OSError, ValueError):
            pass

    img = render_image(period, rows, total_allowance, total_usdt)
    send_photo(admin_chat_id, img, caption)
    print(f"관리자 요약 발송 완료 → {admin_chat_id} ({len(rows)}명, 합계 ${total_usdt:,.2f})")


if __name__ == "__main__":
    main()
