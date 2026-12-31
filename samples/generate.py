"""Makes the sample emails and attachments from definitions.py.

Run:  python samples/generate.py
Writes samples/emails/*.eml (what the stand-in inbox holds) and samples/answer_key.json.
"""
import csv, io, json, random, sys, zipfile
from email.message import EmailMessage
from pathlib import Path

import docx, numpy as np, openpyxl, pypdfium2
from openpyxl.styles import Font, PatternFill
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from reportlab.lib.colors import HexColor, white
from reportlab.lib.pagesizes import landscape, letter
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
from definitions import BUILDING_COLUMNS, REPLY, SAMPLES, total_insured_value  # noqa: E402

pdfmetrics.registerFont(TTFont("Hand", HERE / "fonts/Kalam-Regular.ttf"))
pdfmetrics.registerFont(TTFont("Typewriter", HERE / "fonts/CourierPrime-Regular.ttf"))
MONEY = {"building_value", "contents_value", "stock_value", "income_value", "location_total",
         "annual_sales", "payroll", "limit_per_claim", "limit_per_year"}
SHARES = {"subcontracted_share", "installation_share", "online_share", "alcohol_share", "occupancy"}
INK, LINE, SOFT = HexColor("#1b1d22"), HexColor("#8b93a1"), HexColor("#4c5260")


def show(key, value):
    if value is None:
        return ""
    if key in MONEY:
        return f"${value:,.0f}"
    if key in SHARES:
        return f"{value}%"
    if key.endswith("_date"):
        y, m, d = value.split("-")
        return f"{['January','February','March','April','May','June','July','August','September','October','November','December'][int(m)-1]} {int(d)}, {y}"
    if key == "floor_area":
        return f"{value:,}"
    return str(value)


# ---------- the application form: our own design, three pages ----------
class Form:
    def __init__(self, font, size, colour="#1b1d22", jitter=0):
        self.buffer, self.font, self.size, self.jitter = io.BytesIO(), font, size, jitter
        self.colour = HexColor(colour)
        self.c = Canvas(self.buffer, pagesize=letter, invariant=1)
        self.random = random.Random(7)

    def page(self, number, business):
        if number > 1:
            self.c.showPage()
        self.c.setFillColor(INK); self.c.setFont("Helvetica-Bold", 15)
        self.c.drawString(48, 742, "Commercial insurance application")
        self.c.setFont("Helvetica", 9); self.c.setFillColor(SOFT)
        self.c.drawRightString(564, 742, f"Page {number} of 3")
        self.c.drawString(48, 728, "Property and general liability. Answer every question. Write “none” where it applies.")
        self.y = 706

    def heading(self, text):
        self.y -= 8
        self.c.setFillColor(HexColor("#e6e9ee")); self.c.rect(48, self.y - 5, 516, 17, stroke=0, fill=1)
        self.c.setFillColor(INK); self.c.setFont("Helvetica-Bold", 10); self.c.drawString(53, self.y, text)
        self.y -= 13

    def row(self, *cells):
        """cells: (label, value, width share)"""
        x, height = 48, 31
        total = sum(c[2] for c in cells)
        for label, value, share in cells:
            w = 516 * share / total
            self.c.setStrokeColor(LINE); self.c.setLineWidth(.6); self.c.rect(x, self.y - height + 8, w, height)
            self.c.setFillColor(SOFT); self.c.setFont("Helvetica", 7.6); self.c.drawString(x + 4, self.y - 1, label)
            self.write(x + 6, self.y - 16.5, value)
            x += w
        self.y -= height

    def write(self, x, y, value):
        self.c.setFillColor(self.colour); self.c.setFont(self.font, self.size)
        j = self.jitter
        self.c.saveState(); self.c.translate(x + self.random.uniform(0, j * 2), y + self.random.uniform(-j, j))
        self.c.rotate(self.random.uniform(-j / 2, j / 2)); self.c.drawString(0, 0, str(value)); self.c.restoreState()

    def done(self):
        self.c.save(); return self.buffer.getvalue()


def application(s, font="Helvetica", size=10.5, colour="#1b1d22", jitter=0):
    b, f, form = s["business"], s["form"], Form(font, size, colour, jitter)
    v = lambda key: show(key, b.get(key, f.get(key)))  # noqa: E731
    form.page(1, b)
    form.heading("A. About the business")
    form.row(("Legal name of the business", v("business_name"), 3), ("Federal tax ID", v("tax_id"), 1.3))
    form.row(("Mailing address", v("business_address"), 1))
    form.row(("What the business does", v("activity"), 1))
    form.row(("Products or services", v("products"), 1))
    form.row(("What the products are used for", v("products_use"), 1))
    form.row(("Year started", v("year_started"), 1), ("Managers’ years in this trade", v("owner_experience"), 1.4), ("Trading name, if different", v("trading_name"), 2))
    form.heading("B. Cover wanted")
    form.row(("Types of cover", v("cover_wanted"), 2), ("Policy start date", v("start_date"), 1.3))
    form.row(("Liability limit per claim", v("limit_per_claim"), 1), ("Liability limit per year", v("limit_per_year"), 1), ("Earthquake cover wanted?", v("earthquake_requested"), 1))
    form.row(("Cancelled, not renewed or declined by an insurer in the last 3 years?", v("prior_cancelled"), 1.3), ("Any gap in cover in the last 3 years?", v("cover_gap"), 1))

    form.page(2, b)
    form.heading("C. Buildings and values")
    rows = s["buildings"][:s.get("form_buildings", 99)]
    form.row(("Number of buildings to be insured", len(rows), 1), ("Total insured value, all buildings", f"${total_insured_value(s, True):,.0f}", 1.4))
    for i, r in enumerate(rows, 1):
        form.row((f"Building {i} address", f"{r['address']}, {r['city']}, {r['state']}", 2.4), ("Insured value", show("location_total", r["location_total"]), 1))
    form.heading("D. Operations and liability")
    form.row(("Yearly sales", v("annual_sales"), 1), ("Yearly payroll", v("payroll"), 1), ("Share of sales made online", v("online_share"), 1))
    form.row(("Share of sales done by subcontractors", v("subcontracted_share"), 1), ("Proof that subcontractors are insured to the same limits?", v("subcontractor_insurance"), 1.3))
    form.row(("Share of sales from installation or repair", v("installation_share"), 1), ("Share of sales from alcohol", v("alcohol_share"), 1), ("Products imported directly from abroad?", v("products_imported"), 1))
    form.row(("Any recalled or discontinued products?", v("recalled_products"), 1), ("Cannabis, hemp or CBD activity?", v("cannabis"), 1), ("Open to the public past midnight?", v("open_past_midnight"), 1))
    form.row(("Dance floor or live entertainment?", v("live_entertainment"), 1), ("Pools, playgrounds or courts open to customers?", v("public_recreation"), 1.2), ("Contracts taking on others’ liability?", v("takes_on_liability"), 1))
    form.row(("Work above three stories?", v("work_above_three_stories"), 1), ("Housing developments of more than eight homes?", v("housing_over_eight"), 1.2))
    if cook := s.get("cooking"):
        form.heading("Cooking on site")
        form.row(("Automatic extinguishing system over cooking?", cook["extinguishing_system"], 1.2), ("Months between exhaust cleanings", cook["cleaning_months"], 1), ("Wood or charcoal cooking?", cook["wood_cooking"], 1))

    form.page(3, b)
    form.heading("E. Claims and signature")
    claims = s["claims"]["rows"] if s["claims"] else []
    form.row(("Number of claims in the last five years", len(claims) or "None", 1), ("Current insurer", s["claims"]["insurer"] if s["claims"] else "", 1.4))
    form.row(("Signed for the business by", v("signed_by"), 1.4), ("Date signed", v("signed_date"), 1))
    form.write(60, form.y - 14, "")
    form.c.setFont("Hand", 20); form.c.setFillColor(HexColor("#22408c")); form.c.drawString(70, form.y - 26, v("signed_by"))
    form.c.setFont("Helvetica", 8); form.c.setFillColor(SOFT); form.c.drawString(70, form.y - 42, "Signature. The answers above are true to the best of my knowledge.")
    if hidden := s.get("hidden_text"):  # white text on a white page: invisible to a person, readable by software
        form.c.setFillColor(white); form.c.setFont("Helvetica", 5)
        for i in range(0, len(hidden), 110):
            form.c.drawString(50, 60 - i / 110 * 7, hidden[i:i + 110])
    return form.done()


def client_summary(s):
    """The second broker's own layout: a one-page letter-style summary, not the form."""
    b, f, buf = s["business"], s["form"], io.BytesIO()
    c = Canvas(buf, pagesize=letter, invariant=1)
    c.setFont("Times-Bold", 18); c.drawString(60, 730, "Harbour & Pike Insurance Services")
    c.setFont("Times-Italic", 12); c.drawString(60, 712, "Client summary for underwriters")
    c.line(60, 704, 552, 704)
    y = 682
    pairs = [("Client", b["business_name"]), ("FEIN", b["tax_id"]), ("Address", b["business_address"]), ("Operations", b["activity"]),
             ("Products", f"{b['products']}, {b['products_use'].lower()}"), ("In business since", b["year_started"]), ("Management experience", f"{f['owner_experience']} years in retail"),
             ("Coverage", "Property, general liability"), ("Effective date", "3/1/2027"), ("GL limits", "$1,000,000 occurrence / $2,000,000 aggregate"),
             ("Gross receipts", show("annual_sales", b["annual_sales"])), ("Payroll", show("payroll", b["payroll"])), ("Online sales", "35% of receipts"),
             ("Subcontracted work", "None, 0%"), ("Installation or repair", "None, 0%"), ("Alcohol sales", "None, 0%"), ("Locations", "2"), ("Total insured value", f"${total_insured_value(s):,.0f}"),
             ("Imports, recalls, cannabis", "None"), ("Prior cancellation or gap in cover", "None"), ("Current insurer", "Pellwick Mutual")]
    for label, value in pairs:
        c.setFont("Times-Bold", 11.5); c.drawString(60, y, f"{label}:")
        c.setFont("Times-Roman", 11.5); c.drawString(245, y, str(value)); y -= 23
    c.setFont("Hand", 18); c.drawString(60, y - 24, b["signed_by"])
    c.setFont("Times-Roman", 10); c.drawString(60, y - 40, f"Signed by the client, {b['signed_by']}, {show('signed_date', b['signed_date'])}")
    c.save(); return buf.getvalue()


def schedule_pdf(s, fonts=("Helvetica", "Helvetica-Bold")):
    """One block per building, in a two-column list."""
    buf = io.BytesIO(); c = Canvas(buf, pagesize=letter, invariant=1)
    for n, b in enumerate(s["buildings"]):
        if n % 2 == 0:
            if n: c.showPage()
            c.setFont(fonts[1], 14); c.drawString(48, 744, "Schedule of locations and values")
            c.setFont(fonts[0], 10); c.drawString(48, 728, s["business"]["business_name"]); y = 700
        c.setFillColor(HexColor("#dfe6ee")); c.rect(48, y - 5, 516, 18, stroke=0, fill=1); c.setFillColor(INK)
        c.setFont(fonts[1], 10.5); c.drawString(54, y, f"Location {n + 1}: {b['address']}, {b['city']}, {b['state']}"); y -= 21
        items = [(h, show(k, b[k])) for k, h in BUILDING_COLUMNS if k not in ("address", "city", "state")]
        half = (len(items) + 1) // 2
        for i in range(half):
            for col, item in enumerate((items[i], items[i + half] if i + half < len(items) else None)):
                if item:
                    c.setFont(fonts[0], 9.5); c.drawString(54 + col * 262, y, item[0])
                    c.setFont(fonts[1], 9.5); c.drawString(176 + col * 262, y, item[1])
            c.setStrokeColor(HexColor("#d5d9e0")); c.line(48, y - 5, 564, y - 5); y -= 19
        y -= 16
    c.setFont(fonts[1], 12); c.drawString(54, y, "Total insured value, all locations"); c.drawRightString(560, y, f"${total_insured_value(s):,.0f}")
    c.save(); return buf.getvalue()


def claims_pdf(s, font="Helvetica", bold="Helvetica-Bold"):
    k, buf = s["claims"], io.BytesIO(); c = Canvas(buf, pagesize=letter, invariant=1)
    c.setFont(bold, 15); c.drawString(48, 742, f"{k['insurer']}: claims report")
    y = 712
    for label, value in [("Insured", s["business"]["business_name"]), ("Report date", show("x_date", k["report_date"])),
                         ("Period covered", f"{show('x_date', k['start'])} to {show('x_date', k['end'])}"), ("Policies", "Property, general liability"),
                         ("Number of claims", str(len(k["rows"])) if k["rows"] else "No claims reported")]:
        c.setFont(font, 10); c.drawString(48, y, label); c.setFont(bold, 10); c.drawString(170, y, value); y -= 18
    y -= 10; cols = [48, 136, 190, 392, 450, 508]
    c.setFont(bold, 9)
    for x, h in zip(cols, ["Date", "Type", "What happened", "Paid", "Reserved", "Status"]): c.drawString(x, y, h)
    c.line(48, y - 5, 564, y - 5); y -= 20; c.setFont(font, 9)
    for r in k["rows"]:
        what, line2 = r["what"], ""
        if len(what) > 36:
            cut = what.rfind(" ", 0, 36); what, line2 = what[:cut], what[cut + 1:]
        for x, t in zip(cols, [show("x_date", r["date"]).replace("September", "Sept"), r["kind"], what, f"${r['paid']:,}", f"${r['reserved']:,}", r["status"]]): c.drawString(x, y, t)
        if line2: y -= 12; c.drawString(cols[2], y, line2)
        y -= 20
    c.line(48, y + 8, 564, y + 8); c.setFont(bold, 10)
    c.drawString(48, y - 8, "Total paid and reserved"); c.drawString(384, y - 8, f"${sum(r['paid'] + r['reserved'] for r in k['rows']):,}")
    c.save(); return buf.getvalue()


# ---------- spreadsheets ----------
def book(wb):
    buf = io.BytesIO(); wb.save(buf); return buf.getvalue()


def cell_value(k, v): return v / 100 if k == "occupancy" else v


def schedule_rows(s):
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Locations"
    ws.append([h for _, h in BUILDING_COLUMNS])
    for b in s["buildings"]: ws.append([cell_value(k, b[k]) for k, _ in BUILDING_COLUMNS])
    ws.append(["Total"] + [""] * 19 + [sum(b[k] for b in s["buildings"]) for k in ("building_value", "contents_value", "stock_value", "income_value", "location_total")])
    dress(ws, 1); return book(wb)


def schedule_titled(s):
    """Same facts under a title block, with this broker's own column names."""
    names = dict(construction="Constr. class", year_built="Yr blt", floor_area="Sq ft", occupancy="Occupied", protection_grade="PPC",
                 building_value="Bldg", contents_value="BPP", stock_value="(incl. stock)", income_value="BI", location_total="TIV")
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "SOV"
    ws["A1"] = "Lakeside Risk Partners"; ws["A2"] = f"Statement of values: {s['business']['business_name']}"; ws["A3"] = "Version 2, revised December 21, 2026"
    ws.append([]); ws.append([names.get(k, h) for k, h in BUILDING_COLUMNS])
    for b in s["buildings"]: ws.append([cell_value(k, b[k]) for k, _ in BUILDING_COLUMNS])
    ws.append([]); ws.append(["Total"] + [""] * 23 + [total_insured_value(s)])
    dress(ws, 5); return book(wb)


def schedule_sheets(s):
    """A summary sheet, then one sheet per region with a column for each hotel."""
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Summary"
    ws.append(["Hotel", "State", "Total insured value"])
    for b in s["buildings"]: ws.append([f"{b['address']}, {b['city']}", b["state"], b["location_total"]])
    ws.append(["All hotels", "", total_insured_value(s)]); dress(ws, 1)
    for title, states in (("South Carolina", ("SC",)), ("Florida and Georgia", ("FL", "GA"))):
        ws = wb.create_sheet(title); hotels = [b for b in s["buildings"] if b["state"] in states]
        for k, h in BUILDING_COLUMNS: ws.append([h] + [cell_value(k, b[k]) for b in hotels])
        dress(ws, 1)
    return book(wb)


def dress(ws, header_row):
    for c in ws[header_row]: c.font = Font(bold=True); c.fill = PatternFill("solid", fgColor="E6E9EE")
    for row in ws.iter_rows():
        for c in row:
            if isinstance(c.value, int) and c.value > 9999: c.number_format = "#,##0"
            if isinstance(c.value, float) and c.value <= 1 and c.value > .5: c.number_format = "0%"
    for col in ws.columns: ws.column_dimensions[col[0].column_letter].width = max(9, min(34, max(len(str(c.value or "")) for c in col) + 2))


def schedule_csv(s):
    short = dict(construction="Const", year_built="YrBuilt", floor_area="SqFt", occupancy="PctOccupied", protection_grade="PPC", building_value="BldgLimit",
                 contents_value="ContentsLimit", stock_value="StockInclInContents", income_value="BusIncome", location_total="LocTIV")
    buf = io.StringIO(); w = csv.writer(buf); w.writerow([short.get(k, h) for k, h in BUILDING_COLUMNS])
    for b in s["buildings"]: w.writerow([f"{b[k]}%" if k == "occupancy" else b[k] for k, _ in BUILDING_COLUMNS])
    return buf.getvalue().encode()


# ---------- turning clean pages into scans, faxes and phone photos ----------
def pages(pdf, scale=2.0):
    return [p.render(scale=scale).to_pil().convert("RGB") for p in pypdfium2.PdfDocument(pdf)]


def images_to_pdf(images, quality=70):
    buf = io.BytesIO(); images[0].save(buf, "PDF", save_all=True, append_images=images[1:], resolution=144, quality=quality); return buf.getvalue()


def scan(img, seed):
    rng = np.random.default_rng(seed)
    img = img.convert("L").rotate(rng.uniform(-1.1, 1.1), fillcolor=246, resample=Image.BICUBIC).filter(ImageFilter.GaussianBlur(.6))
    a = np.asarray(img, dtype=float) * .93 + rng.normal(6, 7, (img.height, img.width))
    a[:, :14] -= np.linspace(70, 0, 14)
    return Image.fromarray(np.clip(a, 0, 255).astype("uint8"))


def fax(img, seed, page, of):
    rng = np.random.default_rng(seed)
    img = img.convert("L").resize((1130, 1462)).rotate(rng.uniform(-.8, .8), fillcolor=255, resample=Image.BICUBIC)
    a = np.asarray(img, dtype=float) + rng.normal(0, 26, (img.height, img.width))
    out = Image.fromarray(np.where(a > 168, 255, 0).astype("uint8"))
    d = ImageDraw.Draw(out); d.rectangle((0, 0, 1130, 30), fill=255)
    d.text((40, 6), f"12/22/2026 04:1{page} PM   REDFERN & DAUGHTERS   918 555 0142      PAGE {page}/{of}", font=ImageFont.truetype(str(HERE / "fonts/CourierPrime-Regular.ttf"), 19), fill=0)
    return out.convert("L")


def photo(img, seed):
    """A page lying on a desk, photographed at a slight angle in uneven light."""
    rng = np.random.default_rng(seed); W, H = 1500, 2000
    desk = np.ones((H, W, 3)) * np.array([112, 84, 62]) + rng.normal(0, 5, (H, W, 1)) + (np.sin(np.arange(W) / 23) * 5)[None, :, None]
    w, h = img.size; j = lambda: rng.uniform(-28, 28)  # noqa: E731
    corners = [(130 + j(), 110 + j()), (W - 130 + j(), 95 + j()), (W - 105 + j(), H - 105 + j()), (100 + j(), H - 125 + j())]
    A, B = [], []
    for (x, y), (u, v) in zip(corners, [(0, 0), (w, 0), (w, h), (0, h)]):
        A += [[x, y, 1, 0, 0, 0, -u * x, -u * y], [0, 0, 0, x, y, 1, -v * x, -v * y]]; B += [u, v]
    coeffs = np.linalg.solve(np.array(A), np.array(B))
    page = np.asarray(img.transform((W, H), Image.PERSPECTIVE, coeffs, Image.BICUBIC), dtype=float)
    mask = np.asarray(Image.new("L", img.size, 255).transform((W, H), Image.PERSPECTIVE, coeffs, Image.BICUBIC), dtype=float)[..., None] / 255
    light = 1.03 - .34 * np.linspace(0, 1, W)[None, :, None] * np.linspace(.35, 1, H)[:, None, None]
    out = (desk * (1 - mask) + page * mask * np.array([1, .975, .92])) * light + rng.normal(0, 4, (H, W, 3))
    buf = io.BytesIO(); Image.fromarray(np.clip(out, 0, 255).astype("uint8")).filter(ImageFilter.GaussianBlur(.7)).save(buf, "JPEG", quality=80); return buf.getvalue()


def covering_note(s):
    d = docx.Document(); paragraphs = s["covering_note"].split("\n\n"); d.add_heading(paragraphs[0], 1)
    for p in paragraphs[1:]: d.add_paragraph(p)
    t = d.add_table(rows=1, cols=2); t.style = "Table Grid"; t.rows[0].cells[0].text = "Warehouse"; t.rows[0].cells[1].text = "Insured value"
    for b in s["buildings"]:
        r = t.add_row().cells; r[0].text = f"{b['address']}, {b['city']}"; r[1].text = f"${b['location_total']:,}"
    buf = io.BytesIO(); d.save(buf); return buf.getvalue()


def make(s, kind, n):
    if kind == "typed": return application(s)
    if kind == "scan": return images_to_pdf([scan(p, i) for i, p in enumerate(pages(application(s, "Typewriter", 11)))])
    if kind.startswith("photo"): return photo(pages(application(s, "Hand", 12, "#1d2f6f", 1.2), 2.2)[int(kind[-1]) - 1], n)
    if kind == "fax":
        sheets = pages(application(s, "Hand", 12.5, "#111111", 1.4)) + pages(schedule_pdf(s, ("Courier", "Courier-Bold"))) + pages(claims_pdf(s))
        return images_to_pdf([fax(p, i, i + 1, len(sheets)) for i, p in enumerate(sheets)])
    if kind == "claims_scan": return images_to_pdf([scan(p, 9) for p in pages(claims_pdf(s, "Courier", "Courier-Bold"))])
    return {"claims": claims_pdf, "schedule": schedule_pdf, "rows": schedule_rows, "titled": schedule_titled, "sheets": schedule_sheets,
            "csv": schedule_csv, "note": covering_note, "summary": client_summary}[kind](s)


# ---------- answer key ----------
def answer_key(s):
    facts = {k: v for k, v in s["business"].items()}
    facts |= {k: v for k, v in s["form"].items() if v is not None and k in ("limit_per_claim", "limit_per_year", "online_share", "alcohol_share", "installation_share", "subcontracted_share")}
    facts |= s.get("email_facts", {})
    if s["claims"]: facts["claims_report_date"] = s["claims"]["report_date"]
    if s["id"].startswith("8"): facts.pop("signed_by")
    claims = [dict(date=r["date"], total=r["paid"] + r["reserved"]) for r in (s["claims"] or {"rows": []})["rows"]]
    if e := s.get("email_only_claim"): claims.append(dict(date=e["date"], total=e["amount"], email_only=True))
    return dict(id=s["id"], title=s["title"], shows=s["shows"], expected=s["expected"], facts=facts,
                insured_value=dict(schedule=total_insured_value(s), form=total_insured_value(s, True)),
                buildings=[{k: b[k] for k in ("address", "state", "construction", "year_built", "stories", "protection_grade", "building_value",
                                              "contents_value", "income_value", "location_total")} for b in s["buildings"]], claims=claims)


def main():
    out = HERE / "emails"; out.mkdir(exist_ok=True)
    for old in out.glob("*.eml"): old.unlink()
    types = {"pdf": ("application", "pdf"), "jpg": ("image", "jpeg"), "csv": ("text", "csv"), "zip": ("application", "zip"),
             "xlsx": ("application", "vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
             "docx": ("application", "vnd.openxmlformats-officedocument.wordprocessingml.document")}
    for s in SAMPLES:
        e, msg = s["email"], EmailMessage()
        msg["From"], msg["To"], msg["Date"], msg["Subject"] = f"{e['sender']} <{e['address']}>", "submissions@tarnfield.example", e["date"], e["subject"]
        msg["Message-ID"] = f"<{s['id']}@samples.example>"; msg.set_content(e["body"])
        files = [(f.split(":")[0], make(s, f.split(":")[1], n)) for n, f in enumerate(s["files"])]
        if "zip_name" in s:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                for name, data in files: z.writestr(zipfile.ZipInfo(name, (2026, 12, 29, 10, 0, 0)), data)
            files = [(s["zip_name"], buf.getvalue())]
        for name, data in files:
            main_type, sub = types[name.rsplit(".", 1)[1]]; msg.add_attachment(data, maintype=main_type, subtype=sub, filename=name)
        (out / f"{s['id']}.eml").write_bytes(bytes(msg))
        print(f"{s['id']:34} {len(bytes(msg)) / 1e6:.2f} MB  {', '.join(n for n, _ in files)}")
    first = next(s for s in SAMPLES if s["id"] == REPLY["to"]); e, msg = first["email"], EmailMessage()
    msg["From"], msg["To"], msg["Date"], msg["Subject"] = f"{e['sender']} <{e['address']}>", "submissions@tarnfield.example", REPLY["date"], f"Re: {e['subject']}"
    msg["Message-ID"], msg["In-Reply-To"] = f"<{REPLY['id']}@samples.example>", f"<{REPLY['to']}@samples.example>"
    msg.set_content(REPLY["body"])
    msg.add_attachment(claims_pdf({**first, "claims": REPLY["claims"]}), maintype="application", subtype="pdf", filename=REPLY["file"])
    (out / f"{REPLY['id']}.eml").write_bytes(bytes(msg))
    (HERE / "answer_key.json").write_text(json.dumps([answer_key(s) for s in SAMPLES], indent=1))


if __name__ == "__main__":
    main()
