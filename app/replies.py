"""Is a broker's reply only a thank-you? Then the agents have nothing to read, and the file stays where it is.

Careful on purpose: the message must thank or acknowledge, and everything else in it must be a greeting, a signature or quoted text.
One other word, a number or a real attachment means it may hold an answer, so it is read like any other reply."""
import re

from . import phishing

_THANKS = r"(?:many |much )?(?:thanks|thank you|thankyou|thx)(?: so much| very much| a lot| again| all| both| kindly)*(?: in advance)?(?: for (?:the |your |this |that )*(?:quick |prompt |kind |swift )?(?:help|update|reply|response|message|email|note|confirmation|acknowledg(?:e)?ment|receipt))?|(?:much |greatly )?appreciated|(?:we |i )?(?:really )?appreciate (?:it|this|that|your help)"
_NOTED = r"got it|(?:well )?(?:noted|received)|great|perfect|wonderful|excellent|ok|okay|sounds good|will do"
_POLITE = r"(?:hi|hello|hey|dear)(?: (?:all|both|there|team|sir|madam|everyone|tarnfield|submissions team))*|good (?:morning|afternoon|evening)(?: (?:all|team|everyone))?|(?:with )?(?:(?:kind|best|warm|warmest|kindest) )?(?:regards|wishes)|best|cheers|sincerely|yours (?:sincerely|truly)|have a (?:good|great|nice|lovely) (?:day|evening|afternoon|weekend|week|one)|you too|sent from my \w+(?: \w+)?|get outlook for \w+"
_TITLES = {"account", "executive", "manager", "director", "president", "vice", "senior", "junior", "broker", "brokers", "brokerage", "producer", "agent", "agency", "associate", "assistant", "commercial", "lines", "insurance",
           "group", "services", "partners", "llc", "inc", "ltd", "co", "company", "and", "the", "of"}


def _split(body: str) -> tuple[str, str]:
    """-> what stands above the first quoted or forwarded message, and the rest."""
    text = re.sub(r"(?im)^[ \t]*on\b[^\n]{6,300}(?:\n[^\n]{0,200})?\bwrote:[ \t]*$", "\x01", body.replace("\r\n", "\n"))
    text = re.sub(r"(?im)^\s*-{2,}\s*(?:original|forwarded) message\s*-{2,}\s*$|^\s*begin forwarded message:\s*$|^\s*_{8,}\s*$|^\s*from:[^\n]*\n(?=\s*(?:sent|date|to|cc|subject):)", "\x01\n", text)
    before, _, after = text.partition("\x01")
    return before, after


def typed(m: dict) -> str:
    """Only what the sender certainly wrote now: nothing quoted or forwarded, and not our own receipt pasted without quote marks."""
    page = re.split(r"(?i)<blockquote\b|<div\b[^>]*\b(?:gmail_quote|divRplyFwdMsg|appendonsend)\b", m["html"] or "")[0]
    text = _split(m["body"] if (m["body"] or "").strip() else phishing.html_to_text(page))[0]
    text = re.split(r"(?i)we have received your submission\W+your reference is", text)[0]
    return "\n".join(x for x in text.splitlines() if not x.lstrip().startswith(">"))


def _own_words(body: str, earlier: str) -> str:
    """What the sender typed, without the message it answers. Text below the quote that we did not write is kept: some people answer there."""
    before, after = _split(body)
    def plain(x):
        return re.sub(r"[^a-z0-9]", "", x.lower())
    old, old_lines = plain(earlier), {plain(x) for x in earlier.splitlines()}
    below = [x for x in after.replace("\x01", "").splitlines() if not x.lstrip().startswith(">") and not re.match(r"\s*(from|sent|to|cc|date|subject|reply-to|importance):", x, re.I)
             and not (plain(x) in old_lines or len(plain(x)) >= 25 and plain(x) in old)]
    if (rest := plain("".join(below))) and rest in old:  # all of it is ours, only the line breaks moved
        below = []
    return "\n".join([x for x in before.splitlines() if not x.lstrip().startswith(">")] + below)


def only_thanks(m: dict, asked: bool, earlier: str = "", names: str = "") -> bool:
    """m: an email with its files. asked: we are waiting for an answer, so "ok" or "received" could be one.
    earlier: what was written before, to recognise quoted text. names: words that may stand in a signature."""
    if any(not _logo(f) for f in m["files"]) or not re.match(r"\s*(re|aw|sv)\s*:", m["subject"] or "", re.I):
        return False
    body = m["body"].strip() or phishing.html_to_text(m["html"] or "")
    if phishing.shared_files(m["body"], m["html"]):
        return False
    text = _own_words(body, earlier)
    found = re.compile(rf"\b(?:{_THANKS}{'' if asked else '|' + _NOTED})\b", re.I)
    if not found.search(text):
        return False
    known = {w for w in re.findall(r"[a-z]+", f"{m['from_name']} {names}".lower())} | _TITLES
    own = re.sub(r"[^a-z]", "", m["from_addr"].split("@")[-1].rsplit(".", 1)[0].lower())
    for line in text.splitlines():
        line = re.sub(r"\[?(?:cid:|image:)[^\]\s]*\]?|\S+@\S+\.\w+|(?:https?://|www\.)\S+", " ", line)
        if re.fullmatch(r"\W*(?:(?:tel|phone|mobile|cell|office|direct|fax|[tmpcof])\W{1,3})?\+?[\d\s().-]{7,20}(?:(?:x|ext)\.?\s?\d+)?\W*", line, re.I) and len(re.findall(r"\d", line)) >= 7:
            continue  # a phone number in a signature
        line = re.sub(rf"\b(?:{_POLITE})\b", " ", found.sub(" ", line), flags=re.I)
        if re.search(r"\d", line):
            return False
        words = re.findall(r"[^\W\d_]+", line.lower())
        if any(w not in known and not (len(w) >= 4 and w in own) for w in words):
            return False
    return True


def brings_files(m: dict) -> bool:
    """Is there anything to read: an attachment, or a link to shared files? Small pictures are the logos of a signature."""
    return any(not small_picture(f["mime"], f["content"]) for f in m["files"]) or bool(phishing.shared_files(m["body"], m["html"]))


def small_picture(mime: str, content: bytes) -> bool:
    return mime.startswith("image/") and len(content) <= 100_000


def _logo(f: dict) -> bool:
    """A small picture that the mail program put in the signature, by the name Outlook gives it."""
    return f["mime"].startswith("image/") and bool(re.fullmatch(r"image\d{3}\.(png|jpe?g|gif)", f["filename"], re.I)) and len(f["content"]) <= 20_000
