"""
급여 발송 후 관리자(루이스)에게 시트 캡처 이미지를 텔레그램으로 발송.

사용법:
  python scripts/send_admin_summary.py employee              # 탭은 SHEET_TAB_NAME
  python scripts/send_admin_summary.py employee "11/23-12/06"
  python scripts/send_admin_summary.py supervisor "May"

동작:
  1. 해당 탭을 구글 시트 PDF 내보내기(실제 화면 서식 그대로)로 받아 PNG로 변환해 발송.
     범위는 A1부터 chat_id 직전 열까지 (chat_id 열은 제외).
  2. PDF 내보내기가 실패하면 예비로 직접 그린 요약 표를 발송.
  3. send_payroll.py가 남긴 payroll_result.txt가 있으면 성공/실패 인원수를 캡션에 포함.
  발송 대상: ADMIN_CHAT_ID (없으면 TEST_CHAT_ID)
"""
import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests
from PIL import Image, ImageChops, ImageDraw, ImageFont
from google.oauth2.service_account import Credentials
from google.auth.transport.requests import Request as GoogleAuthRequest

from src.config import (
    TELEGRAM_BOT_TOKEN,
    TEST_CHAT_ID,
    PROFILES,
    DATA_START_ROW,
    GOOGLE_CREDENTIALS_PATH,
)
from src.sheets import (
    get_worksheet,
    _parse_number,
    _get_cell,
    _find_col_by_headers,
    _detect_supervisor_columns,
    _col_letter,
)

FONT_DIR = "/usr/share/fonts/truetype/dejavu"
RESULT_FILE = "payroll_result.txt"


# ──────────────────────────────────────────────
# 방식 1: 구글 시트 PDF 내보내기 → PNG (실제 화면 캡처)
#   왼쪽 블록(No.~Unit) + 오른쪽 블록(Days of working~Allowance)을
#   각각 내보내 옆으로 이어붙여, 요약 캡처와 같은 모양을 만든다.
# ──────────────────────────────────────────────

def _ink_bbox(img):
    g = img.convert("L")
    diff = ImageChops.difference(g, Image.new("L", g.size, 255))
    return diff.getbbox()


def _export_range_png(spreadsheet_id, gid, range_a1, token):
    """지정 범위를 100% 배율 PDF로 내보내 PIL 이미지로 반환 (여백·행높이 동일 보장)."""
    import pypdfium2 as pdfium

    url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/export"
    params = {
        "format": "pdf",
        "gid": gid,
        "range": range_a1,
        "portrait": "true",
        "scale": "1",            # 100% — 두 블록의 행 높이가 같게 유지됨
        "size": "A4",
        "gridlines": "false",
        "sheetnames": "false",
        "printtitle": "false",
        "top_margin": "0.2",
        "bottom_margin": "0.2",
        "left_margin": "0.2",
        "right_margin": "0.2",
        "horizontal_alignment": "LEFT",
        "vertical_alignment": "TOP",
    }
    resp = requests.get(
        url, params=params,
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )
    resp.raise_for_status()

    pdf = pdfium.PdfDocument(resp.content)
    pages = [pdf[i].render(scale=4).to_pil() for i in range(len(pdf))]
    if len(pages) == 1:
        return pages[0]
    width = max(pg.width for pg in pages)
    height = sum(pg.height for pg in pages)
    img = Image.new("RGB", (width, height), "white")
    y = 0
    for pg in pages:
        img.paste(pg, (0, y))
        y += pg.height
    return img


def _find_period_row(all_values):
    """'Salary Period'가 적힌 행(1-based)을 찾는다. 못 찾으면 3."""
    for row_idx in range(min(8, len(all_values))):
        for col_idx in range(4):
            cell = _get_cell(all_values[row_idx], col_idx)
            if "salary period" in " ".join(str(cell).split()).lower():
                return row_idx + 1
    return 3


def export_sheet_capture(profile, tab_name=None):
    """요약 캡처(좌측 인적사항 + Days/Allowance)를 PNG 바이트로 반환. 실패 시 예외."""
    p = PROFILES[profile]
    ws = get_worksheet(p["spreadsheet_id"], tab_name)
    all_values = ws.get_all_values()
    period = ws.title

    if profile == "supervisor":
        p = _detect_supervisor_columns(all_values, p)

    days_col = _find_col_by_headers(
        all_values, ["Days of working", "Working days", "Days"],
        header_rows=(0, 1, 2, 3, 4, 5),
    )
    allowance_col = p.get("allowance_col")
    if allowance_col is None:
        allowance_col = _find_col_by_headers(all_values, ["Allowance"],
                                             header_rows=(0, 1, 2, 3, 4, 5))

    start_row = _find_period_row(all_values)          # Salary Period 바
    last_name_row = DATA_START_ROW
    for row_idx in range(DATA_START_ROW - 1, len(all_values)):
        if _get_cell(all_values[row_idx], p["name_col"]).strip():
            last_name_row = row_idx + 1
    end_row = last_name_row + 1                        # 합계 행 포함

    no_col = max(p["name_col"] - 1, 0)                 # 'No.' 열
    left_range = f"{_col_letter(no_col)}{start_row}:{_col_letter(p['unit_col'])}{end_row}"

    right_cols = [c for c in (days_col, allowance_col) if c is not None]
    if not right_cols:
        right_cols = [p["usdt_col"]]
    right_range = (f"{_col_letter(min(right_cols))}{start_row}:"
                   f"{_col_letter(max(right_cols))}{end_row}")

    creds = Credentials.from_service_account_file(
        str(GOOGLE_CREDENTIALS_PATH),
        scopes=["https://www.googleapis.com/auth/drive.readonly"],
    )
    creds.refresh(GoogleAuthRequest())

    img_l = _export_range_png(p["spreadsheet_id"], ws.id, left_range, creds.token)
    img_r = _export_range_png(p["spreadsheet_id"], ws.id, right_range, creds.token)

    bb_l = _ink_bbox(img_l)
    bb_r = _ink_bbox(img_r)
    if not bb_l or not bb_r:
        raise RuntimeError("내보낸 PDF에서 내용을 찾지 못함")

    # 두 블록은 같은 행 범위·여백이라 세로 좌표계가 동일 → 공통 세로 구간으로 자르면 줄이 맞음
    top = min(bb_l[1], bb_r[1])
    bottom = max(bb_l[3], bb_r[3])
    part_l = img_l.crop((bb_l[0], top, bb_l[2], bottom))
    part_r = img_r.crop((bb_r[0], top, bb_r[2], bottom))

    gap, pad = 14, 20
    canvas = Image.new(
        "RGB",
        (part_l.width + gap + part_r.width + pad * 2, part_l.height + pad * 2),
        "white",
    )
    canvas.paste(part_l, (pad, pad))
    canvas.paste(part_r, (pad + part_l.width + gap, pad))

    if canvas.width + canvas.height > 9500:
        ratio = 9500 / (canvas.width + canvas.height)
        canvas = canvas.resize((int(canvas.width * ratio), int(canvas.height * ratio)))

    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    buf.seek(0)
    return period, buf


# ──────────────────────────────────────────────
# 방식 2 (예비): 직접 그린 요약 표
# ──────────────────────────────────────────────

def _font(size, bold=False):
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    try:
        return ImageFont.truetype(os.path.join(FONT_DIR, name), size)
    except OSError:
        return ImageFont.load_default()


def collect_summary(profile, tab_name=None):
    p = PROFILES[profile]
    ws = get_worksheet(p["spreadsheet_id"], tab_name)
    all_values = ws.get_all_values()
    period = ws.title

    if profile == "supervisor":
        p = _detect_supervisor_columns(all_values, p)

    days_col = _find_col_by_headers(
        all_values, ["Days of working", "Working days", "Days"],
        header_rows=(0, 1, 2, 3, 4, 5),
    )
    allowance_col = p.get("allowance_col")
    if allowance_col is None:
        allowance_col = _find_col_by_headers(all_values, ["Allowance"],
                                             header_rows=(0, 1, 2, 3, 4, 5))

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

    pad_x = 14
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

    draw.rectangle([0, 0, width, title_h], fill="black")
    draw.text((pad_x, (title_h - 22) // 2),
              f"Salary Period : {period}", font=f_title, fill="white")

    pink = (248, 222, 230)
    grey = (240, 240, 240)

    y = title_h
    x = 0
    for c, h in enumerate(headers):
        fill = pink if h in ("Allowance", "Days") else grey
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


# ──────────────────────────────────────────────
# 발송
# ──────────────────────────────────────────────

def send_photo(chat_id, photo_buf, caption):
    resp = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto",
        data={"chat_id": chat_id, "caption": caption},
        files={"photo": ("summary.png", photo_buf, "image/png")},
        timeout=60,
    )
    resp.raise_for_status()
    result = resp.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API error: {result}")
    return result


def send_document(chat_id, doc_buf, caption):
    resp = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendDocument",
        data={"chat_id": chat_id, "caption": caption},
        files={"document": ("summary.png", doc_buf, "image/png")},
        timeout=60,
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

    caption_suffix = ""
    if os.path.exists(RESULT_FILE):
        try:
            with open(RESULT_FILE) as f:
                success, failed, skipped = f.read().strip().split(",")
            caption_suffix = f"\n발송: 성공 {success}명 / 실패 {failed}명 / chat_id 없음 {skipped}명"
        except (OSError, ValueError):
            pass

    # 1차: 실제 시트 캡처 (PDF 내보내기)
    try:
        period, img = export_sheet_capture(profile, tab_name)
        caption = f"[급여 발송 요약] {period} ({profile})" + caption_suffix
        try:
            send_photo(admin_chat_id, img, caption)
        except Exception:
            img.seek(0)
            send_document(admin_chat_id, img, caption)
        print(f"시트 캡처 발송 완료 → {admin_chat_id} ({period})")
        return
    except Exception as err:
        print(f"시트 캡처 실패, 예비 요약 표로 대체: {err}")

    # 2차(예비): 직접 그린 요약 표
    period, rows, total_allowance, total_usdt = collect_summary(profile, tab_name)
    if not rows:
        print("요약할 데이터가 없습니다.")
        return
    caption = f"[급여 발송 요약] {period} ({profile})" + caption_suffix
    send_photo(admin_chat_id, render_image(period, rows, total_allowance, total_usdt), caption)
    print(f"예비 요약 발송 완료 → {admin_chat_id} ({len(rows)}명, 합계 ${total_usdt:,.2f})")


if __name__ == "__main__":
    main()
