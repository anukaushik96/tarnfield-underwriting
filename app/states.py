"""Which US state a piece of text means, however it is written. Every state check goes through here."""
import re

_NAMES = """AL Alabama, Ala | AK Alaska, Alas | AZ Arizona, Ariz | AR Arkansas, Ark | CA California, Calif, Cal, Cali | CO Colorado, Colo | CT Connecticut, Conn | DE Delaware, Del
DC District of Columbia, Washington DC, Washington District of Columbia | FL Florida, Fla, Flor | GA Georgia | HI Hawaii, Hawai'i, Haw | ID Idaho, Ida | IL Illinois, Ill, Ills | IN Indiana, Ind | IA Iowa
KS Kansas, Kans, Kan | KY Kentucky, Ken, Kent | LA Louisiana, Lou | ME Maine | MD Maryland | MA Massachusetts, Mass | MI Michigan, Mich | MN Minnesota, Minn | MS Mississippi, Miss | MO Missouri
MT Montana, Mont | NE Nebraska, Nebr, Neb | NV Nevada, Nev | NH New Hampshire, N Hampshire | NJ New Jersey, N Jersey | NM New Mexico, N Mexico, N Mex, New Mex | NY New York, N York
NC North Carolina, N Carolina, No Carolina, N Car | ND North Dakota, N Dakota, No Dakota, N Dak | OH Ohio | OK Oklahoma, Okla | OR Oregon, Oreg, Ore | PA Pennsylvania, Penn, Penna | RI Rhode Island, R Island
SC South Carolina, S Carolina, So Carolina, S Car | SD South Dakota, S Dakota, So Dakota, S Dak | TN Tennessee, Tenn | TX Texas, Tex | UT Utah | VT Vermont | VA Virginia, Virg | WA Washington, Wash, Washington State
WV West Virginia, W Virginia, W Va, West Va, W Virg | WI Wisconsin, Wis, Wisc | WY Wyoming, Wyo | PR Puerto Rico | GU Guam | VI US Virgin Islands, Virgin Islands, USVI | AS American Samoa | MP Northern Mariana Islands"""


def _key(text: str) -> str:
    return re.sub(r"[\W_\u02bb\u02bc]", "", text).lower()  # "N. Carolina", "n carolina" and "N.CAROLINA" are one


_CODE: dict[str, str] = {}
for _row in re.split(r"[|\n]", _NAMES):
    _code, _rest = _row.strip().split(" ", 1)
    _CODE |= {_key(x): _code for x in (_code, *_rest.split(","))}

_COUNTRY = re.compile(r"[\s,(]*\b(?:U\.?\s?S\.?(?:\s?A\.?)?|United States(?: of America)?)\)?[\s.,]*$", re.I)
_ZIP = re.compile(r"[\s,]*(?<!\d)\d{5}(?:\s?-\s?\d{4})?[\s.,]*$")
_BLANK = {"", "na", "none", "unknown", "notstated", "notgiven", "notprovided", "notfound", "tbd", "null"}

_WORDS = sorted((x.strip() for row in re.split(r"[|\n]", _NAMES) for x in row.strip().split(" ", 1)[1].split(",")), key=len, reverse=True)
_FULL = re.compile(rf"(?<!\d )\b({'|'.join(x for x in _WORDS if len(x) > 5 or x in ('Ohio', 'Iowa', 'Utah', 'Maine', 'Idaho', 'Texas'))})\b(?! (?:City|County)\b)", re.I)

_ANY = re.compile(rf"\b(?:(?i:{'|'.join(_WORDS)})|{'|'.join(sorted(set(_CODE.values())))})\b")


def _mentioned(text: str) -> set[str]:
    """Every state a sentence names, apart from streets ("1200 Louisiana") and towns ("Kansas City")."""
    codes = {x for x in re.findall(r"\b[A-Z]{2}\b", text) if x in _CODE.values()}
    if not re.search("[a-z]", text):
        codes -= {"LA", "DE", "CO", "CT", "IN", "OR", "ME", "AS"}  # all in capitals, these are also words: "LA CROSSE, WI"
    return {_CODE[_key(x)] for x in _FULL.findall(text)} | codes


def _tidy(text) -> str:
    text = str(text or "").strip()
    if len(text) > 300:  # no state or address is this long, and the patterns below slow down on long runs of spaces
        return text
    return _COUNTRY.sub("", text) or text


def is_blank(text) -> bool:
    return _key(str(text or "")) in _BLANK


def in_address(text) -> str | None:
    """The state an address ends with: "12 Bay St, Tampa, FL 33602". A street such as "1200 Louisiana" is not a state."""
    text = _tidy(str(text or "").strip()[-300:])  # the state is at the end
    bare = _ZIP.sub("", text).strip(" ,;.\n")
    parts = re.split(r"[,;\n]", bare)
    words = parts[-1].split()
    for n in (4, 3, 2, 1):  # the longest first, so that West Virginia is not Virginia
        code = _CODE.get(_key("".join(words[-n:])))
        if not code:
            continue
        if _ZIP.search(text) or len(parts) > 1 and len(words) <= n:  # a ZIP code follows, or it stands alone after a comma
            return code
        if len(_key(words[-1])) == 2:  # "Tampa FL", but not "Calle La", and "12 Larch CT" may be a court
            return code if words[-1].strip(".").isupper() and code != "CT" else None
        return None if words[0][0].isdigit() else code
    return None


def state_of(text) -> str | None:
    """Two letters for "FL", "Fla.", "Florida", "State of Florida", "Florida (FL)" or "Tampa, FL 33602". None if it names no state, or more than one."""
    text = _tidy(text)
    if len(text) > 300:
        return None
    if code := _CODE.get(_key(_ZIP.sub("", text))):
        return code
    parts = [_CODE.get(_key(p)) for p in re.split(r"[/,;&()|\n\u2010-\u2015-]|\b(?:and|or)\b(?=\s+\w)", re.sub(r"^\s*US\s*-", "", text, flags=re.I)) if _key(p)]
    if parts and all(parts):
        return parts[0] if len(set(parts)) == 1 else None
    if not re.search(r"\w", _ANY.sub("", text)):  # nothing but states: "FL OH"
        named = {_CODE[_key(x)] for x in _ANY.findall(text)}
        return named.pop() if len(named) == 1 else None
    code = in_address(text)
    return code if code and _mentioned(text) <= {code} else None  # "Florida, with a store in Ohio" is for a person


def place_of(location: dict) -> str | None:
    """The state of an insured location. Some schedules have no state column, only an address."""
    return state_of(location.get("state")) or in_address(location.get("address"))
