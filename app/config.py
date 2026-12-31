"""Settings and the people who use the demo."""
import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://localhost:5433/tarnfield")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
# Tried in this order. The next one is used when Google says a model is busy.
GEMINI_MODELS = os.environ.get("GEMINI_MODELS", "gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-3.6-flash,gemini-3.8-flash").split(",")
DEMO_PASSWORD = os.environ.get("DEMO_PASSWORD", "")
SESSION_SECRET = os.environ.get("SESSION_SECRET", "")
CRON_SECRET = os.environ.get("CRON_SECRET", "")
ON_VERCEL = bool(os.environ.get("VERCEL"))

URGENT_DAYS = 14          # assumption S8: a start date this close is flagged
CLAIMS_REPORT_DAYS = 90   # Dana: claims reports must be issued within the last 90 days
CLAIMS_YEARS = 5          # Dana: five years of claims history
MAX_UPLOAD = 4_000_000    # Vercel refuses requests over 4.5 MB
MAX_UNPACKED = 30_000_000
MAX_ZIP_FILES = 30
MAX_PAGES = 40


@dataclass(frozen=True)
class Person:
    id: str
    name: str
    role: str
    level: int            # 0 = cannot decide, 1 = underwriter, 2 = senior, 3 = chief
    does: str


PEOPLE = {p.id: p for p in [
    Person("priya", "Priya Raman", "Underwriting assistant", 0, "Receives submissions, fixes gaps and approves messages to brokers"),
    Person("grace", "Grace Lind", "Underwriter", 1, "Decides up to $10M total insured value"),
    Person("owen", "Owen Tate", "Senior underwriter", 2, "Decides up to $50M, and exceptions under $10M"),
    Person("miriam", "Miriam Castellanos", "Chief Underwriting Officer", 3, "Decides above $50M, and any exception"),
    Person("daniel", "Daniel Frost", "Compliance lead", 0, "Reads every record. Cannot change anything"),
]}
LEVEL_NAMES = {1: "Underwriter", 2: "Senior underwriter", 3: "Chief Underwriting Officer"}
READ_ONLY = {"daniel"}
