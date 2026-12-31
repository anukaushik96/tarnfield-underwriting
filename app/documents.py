"""Turns each file into pages that an agent can read and a person can be shown.

A page is one of three forms:
  image  a PDF page or photo, with its text layer if it has one
  table  a spreadsheet sheet, where every cell keeps its address, such as G4
  text   an email or Word file, where every line or paragraph is numbered
"""
import csv
import io
import re
import threading
from datetime import date, datetime

import pypdfium2
from PIL import Image, ImageOps

from . import config

Image.MAX_IMAGE_PIXELS = 60_000_000
LONG_EDGE = 2000
PDF_LOCK = threading.RLock()     # the PDF library can only do one thing at a time


def make_pages(kind, data):
    return {"pdf": _pdf, "image": _photo, "excel": _excel, "csv": _csv, "word": _word}[kind](data)[:config.MAX_PAGES]


def email_page(body):
    lines = [t.strip() for t in body.splitlines() if t.strip()]
    return dict(number=1, title="Email", form="text", content={"blocks": [{"ref": f"line {i}", "text": t} for i, t in enumerate(lines, 1)]})


def _jpeg(img):
    img = img.convert("RGB")
    img.thumbnail((LONG_EDGE, LONG_EDGE), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=82)
    return dict(image=buf.getvalue(), width=img.width, height=img.height)


def _pdf(data):
    with PDF_LOCK:
        pages, doc = [], pypdfium2.PdfDocument(data)
        for i in range(min(len(doc), config.MAX_PAGES)):
            p = doc[i]
            text = p.get_textpage().get_text_bounded().strip()
            pages.append(dict(number=i + 1, title=f"Page {i + 1}", form="image", content={"text": text},
                              **_jpeg(p.render(scale=LONG_EDGE / max(p.get_size())).to_pil())))
        return pages


def _photo(data):
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
    return [dict(number=1, title="Photo", form="image", content={"text": ""}, **_jpeg(img))]


def _cell_text(value, number_format=""):
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, (int, float)) and "%" in number_format:
        return f"{value * 100:g}%"
    if isinstance(value, float) and value == int(value):
        value = int(value)
    if isinstance(value, int) and not isinstance(value, bool) and "#,##0" in number_format:
        return f"{value:,}"
    return str(value)


def column(n):
    name = ""
    while n:
        n, r = divmod(n - 1, 26)
        name = chr(65 + r) + name
    return name


def _table(number, title, rows):
    out = [[{"ref": f"{column(c)}{r}", "text": t} for c, t in enumerate(row, 1)] for r, row in enumerate(rows, 1)]
    return dict(number=number, title=title, form="table", content={"rows": out})


def _excel(data):
    if data[:2] == b"PK":
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=False)   # saved values only, formulas are never worked out
        return [_table(i, ws.title, [[_cell_text(c.value, c.number_format) for c in row] for row in ws.iter_rows(max_row=400, max_col=60)])
                for i, ws in enumerate(wb.worksheets, 1)]
    import xlrd
    wb = xlrd.open_workbook(file_contents=data)
    return [_table(i, ws.name, [[_cell_text(v) for v in ws.row_values(r)[:60]] for r in range(min(ws.nrows, 400))]) for i, ws in enumerate(wb.sheets(), 1)]


def _csv(data):
    return [_table(1, "CSV", [row[:60] for row in csv.reader(io.StringIO(data.decode("utf-8-sig")))][:400])]


def _word(data):
    import docx
    blocks, paragraphs, tables = [], 0, 0
    for item in docx.Document(io.BytesIO(data)).iter_inner_content():
        if hasattr(item, "rows"):
            tables += 1
            for r, row in enumerate(item.rows, 1):
                blocks += [{"ref": f"table {tables}, row {r}, column {c}", "text": cell.text} for c, cell in enumerate(row.cells, 1)]
        elif item.text.strip():
            paragraphs += 1
            blocks.append({"ref": f"paragraph {paragraphs}", "text": item.text})
    return [dict(number=1, title="Document", form="text", content={"blocks": blocks})]


# ---------- giving pages to an agent ----------
def for_agent(page, picture=True):
    """The page as the agent receives it. Text from the file is fenced off and named as data."""
    head = f"[page {page['id']}] {page['file_name']}, {page['title']}" + (f" (labelled: {page['label']})" if page.get("label") else "")
    parts = []
    if page["form"] == "table":
        body = "\n".join(" | ".join(f"{c['ref']}: {c['text']}" for c in row if c["text"]) for row in page["content"]["rows"])
    elif page["form"] == "text":
        body = "\n".join(f"{b['ref']}: {b['text']}" for b in page["content"]["blocks"])
    else:
        body = page["content"].get("text", "")
    parts.append({"text": f"{head}\n<file_content>\n{body or '(no readable text, use the picture)'}\n</file_content>"})
    if page["form"] == "image" and picture:
        parts.append({"image": bytes(page["image"])})
    return parts


# ---------- finding a quote again, so a click can highlight it ----------
def locate(page, place, quote, box, pdf=None):
    """Checks that a quote really is where the agent says. Returns (place, box, matched)."""
    if page["form"] == "image":
        if page["content"].get("text"):
            found = _find_in_pdf(pdf, page["number"], quote, box) if pdf else None
            return page["title"], found or box, "text" if found else "missing"
        return page["title"], box, "image"
    items = page["content"].get("blocks") or [c for row in page["content"]["rows"] for c in row]
    want = _squash(quote)
    claimed = re.sub(r"^.*!", "", str(place or "")).strip().lower()
    for words in filter(None, (want, want[:30] if len(want) > 30 else "")):      # a long quote may run over several lines, so its beginning will do
        for item in sorted(items, key=lambda i: i["ref"].lower() != claimed):   # the claimed place first
            if words in _squash(item["text"]):
                return item["ref"], None, "text"
    return place, None, "missing"


def _squash(text):
    return re.sub(r"[\s$,]+", "", str(text).replace("’", "'").replace("“", '"').replace("”", '"')).lower()


def _find_in_pdf(pdf, number, quote, hint):
    """The box around a quote in the PDF's own text. If it appears twice, the one nearest the agent's box wins."""
    want = _squash(quote)
    if not want:
        return None
    p = pdf[number - 1]
    text, (width, height) = p.get_textpage(), p.get_size()
    chars, spots = [], []
    for i in range(text.count_chars()):
        ch = _squash(text.get_text_range(i, 1))
        if ch:
            chars.append(ch[0]); spots.append(i)
    joined, at, best = "".join(chars), -1, None
    while (at := joined.find(want, at + 1)) >= 0:
        boxes = [text.get_charbox(i) for i in spots[at:at + len(want)]]
        left, bottom, right, top = (f(b[k] for b in boxes) for k, f in enumerate((min, min, max, max)))
        found = [round((height - top) / height * 1000), round(left / width * 1000), round((height - bottom) / height * 1000), round(right / width * 1000)]
        distance = sum(abs(a - b) for a, b in zip(found, hint)) if hint else 0
        if best is None or distance < best[0]:
            best = (distance, found)
    return best and best[1]


def crop(image, box):
    """A close-up of part of a page, for a second look."""
    img = Image.open(io.BytesIO(image))
    top, left, bottom, right = [max(0, min(1000, int(v))) / 1000 for v in box]
    left, right, top, bottom = left - .04, right + .04, top - .02, bottom + .02
    area = (max(0, left) * img.width, max(0, top) * img.height, min(1, right) * img.width, min(1, bottom) * img.height)
    if area[2] - area[0] < 8 or area[3] - area[1] < 8:
        return image
    part = img.crop(tuple(int(a) for a in area))
    scale = min(4, 1600 / max(part.size))
    buf = io.BytesIO()
    part.resize((int(part.width * scale), int(part.height * scale)), Image.LANCZOS).convert("RGB").save(buf, "JPEG", quality=88)
    return buf.getvalue()
