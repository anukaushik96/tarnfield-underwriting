"""The facts the reading agent looks for. One list drives the prompt, the checks and the screens."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    kind: str          # text, money, number, percent, date, yesno, year
    scope: str         # business or building
    hint: str = ""     # extra help for the reading agent
    group: str = ""


CONSTRUCTION = ["frame", "joisted masonry", "non-combustible", "masonry non-combustible", "modified fire resistive", "fire resistive"]

_B = [
    ("Business", [
        ("business_name", "Business name", "text", "Legal name exactly as written"),
        ("tax_id", "Federal tax ID", "text", "Also called EIN or FEIN"),
        ("business_address", "Mailing address", "text", ""),
        ("activity", "What it does", "text", "What the business does, in the document's words"),
        ("products", "Products or services", "text", ""),
        ("products_use", "What products are used for", "text", ""),
        ("year_started", "Year started", "year", "Year the business began"),
        ("owner_experience", "Managers' years in the trade", "number", ""),
    ]),
    ("Cover", [
        ("cover_wanted", "Cover wanted", "text", ""),
        ("start_date", "Policy start date", "date", "Also called effective date"),
        ("limit_per_claim", "Liability limit per claim", "money", "Also called occurrence limit"),
        ("limit_per_year", "Liability limit per year", "money", "Also called aggregate limit"),
        ("earthquake_requested", "Earthquake cover wanted", "yesno", ""),
        ("total_insured_value", "Total insured value", "money", "Only a stated total for all buildings together. Never add it up yourself"),
        ("building_count", "Number of buildings", "number", ""),
    ]),
    ("Operations", [
        ("annual_sales", "Yearly sales", "money", "Also called gross receipts"),
        ("payroll", "Yearly payroll", "money", ""),
        ("online_share", "Sales made online", "percent", ""),
        ("subcontracted_share", "Work done by subcontractors", "percent", ""),
        ("subcontractor_insurance", "Proof subcontractors are insured", "yesno", "Write 'Not applicable' if it says so"),
        ("installation_share", "Sales from installation or repair", "percent", ""),
        ("alcohol_share", "Sales from alcohol", "percent", ""),
        ("products_imported", "Imports products directly", "yesno", ""),
        ("recalled_products", "Recalled or discontinued products", "yesno", ""),
        ("cannabis", "Cannabis, hemp or CBD activity", "yesno", ""),
        ("open_past_midnight", "Open to the public past midnight", "yesno", ""),
        ("live_entertainment", "Dance floor or live entertainment", "yesno", ""),
        ("public_recreation", "Pools, playgrounds or courts for customers", "yesno", ""),
        ("takes_on_liability", "Contracts take on others' liability", "yesno", ""),
        ("work_above_three_stories", "Work above three stories", "yesno", ""),
        ("housing_over_eight", "Housing developments over eight homes", "yesno", ""),
        ("extinguishing_system", "Extinguishing system over cooking", "yesno", ""),
        ("cleaning_months", "Months between exhaust cleanings", "number", ""),
        ("wood_cooking", "Wood or charcoal cooking", "yesno", ""),
    ]),
    ("Claims and signature", [
        ("prior_cancelled", "Cancelled or declined in the last 3 years", "yesno", ""),
        ("cover_gap", "Gap in cover in the last 3 years", "yesno", ""),
        ("current_insurer", "Current insurer", "text", ""),
        ("claims_count", "Number of claims stated", "number", "Write 0 for none"),
        ("claims_report_date", "Claims report date", "date", "Only from an insurer's claims report"),
        ("claims_period_start", "Claims report covers from", "date", ""),
        ("claims_period_end", "Claims report covers to", "date", ""),
        ("signed_by", "Signed by", "text", "Only if there is a signature"),
        ("signed_date", "Date signed", "date", ""),
    ]),
    ("Other", [
        ("broker_note", "Broker's note", "text", "Anything else in the email or a covering note that could change the decision, such as a building added late. One fact per point"),
    ]),
]
_L = [
    ("address", "Address", "text", "Street address only, without city"),
    ("city", "City", "text", ""),
    ("state", "State", "text", "Two-letter code"),
    ("use", "Use", "text", ""),
    ("construction", "Construction", "text", "Write one of: " + ", ".join(CONSTRUCTION) + ". Keep the document's own words in the quote"),
    ("year_built", "Year built", "year", ""),
    ("stories", "Stories", "number", ""),
    ("floor_area", "Floor area", "number", "Square feet"),
    ("sprinklers", "Sprinklers", "yesno", ""),
    ("burglar_alarm", "Burglar alarm", "text", "Such as central station, local or none"),
    ("fire_alarm", "Fire alarm", "yesno", ""),
    ("occupancy", "Share in use", "percent", "How much of the building is occupied, such as % in use or Occupied"),
    ("roof_type", "Roof type", "text", ""),
    ("roof_year", "Roof year", "year", "Year the roof was put on or replaced"),
    ("protection_grade", "Fire protection grade", "number", "1 to 10, also called PPC"),
    ("wiring_year", "Wiring updated", "year", ""),
    ("plumbing_year", "Plumbing updated", "year", ""),
    ("heating_year", "Heating updated", "year", ""),
    ("flood_zone", "Flood zone", "text", "FEMA zone letter"),
    ("miles_to_coast", "Miles to coast", "number", ""),
    ("building_value", "Building value", "money", ""),
    ("contents_value", "Contents value", "money", "Also called BPP. Includes stock"),
    ("stock_value", "Stock value", "money", "The part of contents that is stock"),
    ("income_value", "Business income value", "money", ""),
    ("location_total", "Insured value", "money", "The stated total for one building"),
]
FIELDS = {k: Field(k, label, kind, "business", hint, group) for group, items in _B for k, label, kind, hint in items}
FIELDS |= {k: Field(k, label, kind, "building", hint, "Buildings") for k, label, kind, hint in _L}
GROUPS = [g for g, _ in _B]
LABELS = ["Broker email", "Application form", "Schedule of locations and values", "Claims history", "Supporting document", "Unclear"]

# When documents disagree on something other than the insured value, this is whose word is used.
HOME = {"building": ["Schedule of locations and values", "Application form"],
        "business": ["Application form", "Claims history", "Broker email", "Schedule of locations and values"]}
