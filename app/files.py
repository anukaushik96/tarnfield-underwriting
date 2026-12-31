"""Opens emails and checks attachments before any agent sees them.

Nothing inside a file is ever run: no macros, no formulas, no links.
"""
import email
import io
import re
import zipfile
from email import policy
from email.utils import parseaddr, parsedate_to_datetime

from . import config

LINK = re.compile(r"https?://[^\s<>\"')]+")


def open_email(raw):
    m = email.message_from_bytes(raw, policy=policy.default)
    name, address = parseaddr(str(m["From"] or ""))
    body = m.get_body(preferencelist=("plain", "html"))
    text = body.get_content() if body else ""
    if body and body.get_content_type() == "text/html":
        text = re.sub(r"<[^>]+>", " ", re.sub(r"(?i)<(br|/p|/div)[^>]*>", "\n", text))
    attachments = []
    for a in m.iter_attachments():
        data = a.get_content()
        if hasattr(data, "as_bytes"):
            data = data.as_bytes()
        attachments.append((a.get_filename() or "attachment", data.encode() if isinstance(data, str) else data))
    return dict(message_id=str(m["Message-ID"] or "").strip("<> ") or None, reply_to=str(m["In-Reply-To"] or "").strip("<> ") or None, name=name, address=address, subject=str(m["Subject"] or ""),
                date=parsedate_to_datetime(m["Date"]) if m["Date"] else None, body=text.strip(), attachments=attachments)


def links(text):
    return [u.rstrip(".,;") for u in LINK.findall(text)]


def check(name, data):
    """Returns (kind, reason). A reason means the file is set aside for a person. The real content decides, not the name."""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if len(data) > config.MAX_UNPACKED:
        return None, "The file is too large"
    if data[:5] == b"%PDF-":
        return ("pdf", "The PDF is locked with a password") if _locked_pdf(data) else ("pdf", None)
    if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image", None
    if data[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1"):
        return None, "iPhone HEIC photos can't be read yet. Ask for a JPG or PDF"
    if data[:4] == b"\xd0\xcf\x11\xe0":   # the older Office container, also used around encrypted new files
        if ext in ("xlsx", "docx", "xlsm", "docm"):
            return None, "The file is locked with a password"
        if ext == "xls":
            return ("excel", "The spreadsheet contains macros") if "_VBA_PROJECT".encode("utf-16-le") in data else ("excel", None)
        return None, "Older Word files (.doc) need converting by hand" if ext == "doc" else "Unrecognised file type"
    if data[:4] == b"PK\x03\x04":
        try:
            inside = zipfile.ZipFile(io.BytesIO(data)).namelist()
        except zipfile.BadZipFile:
            return None, "The file is damaged"
        kind = "excel" if "xl/workbook.xml" in inside else "word" if "word/document.xml" in inside else "zip"
        if any(n.lower().endswith("vbaproject.bin") for n in inside):
            return kind, "The file contains macros"
        return kind, None
    if ext == "csv":
        try:
            data.decode("utf-8-sig")
            return "csv", None
        except UnicodeDecodeError:
            return None, "The file isn't readable text"
    return None, "Unrecognised file type"


def _locked_pdf(data):
    import pypdfium2

    from .documents import PDF_LOCK
    try:
        with PDF_LOCK:
            pypdfium2.PdfDocument(data).close()
        return False
    except pypdfium2.PdfiumError:
        return True


def unpack(name, data):
    """Turns one attachment into rows ready to store. Zips are opened one level deep."""
    kind, reason = check(name, data)
    if kind != "zip" or reason:
        return [dict(name=name, kind=kind, set_aside=reason, data=data, inside=None)]
    refuse = lambda why: [dict(name=name, kind="zip", set_aside=why, data=data, inside=None)]  # noqa: E731
    z = zipfile.ZipFile(io.BytesIO(data))
    items = [i for i in z.infolist() if not i.is_dir() and not i.filename.startswith("__MACOSX")]
    if any(i.flag_bits & 1 for i in items):
        return refuse("The zip is locked with a password")
    if len(items) > config.MAX_ZIP_FILES or sum(i.file_size for i in items) > config.MAX_UNPACKED:
        return refuse("The zip holds too many files or is too large once unpacked")
    rows = []
    for i in items:
        content = z.read(i)
        short = i.filename.rsplit("/", 1)[-1]
        kind, reason = check(short, content)
        if kind == "zip":
            reason = "A zip inside a zip isn't opened"
        rows.append(dict(name=short, kind=kind, set_aside=reason, data=content, inside=name))
    return rows
