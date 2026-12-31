"""The appetite guide, loaded once. The text of every rule lives in data/appetite_guide.json."""
import json
from pathlib import Path

RULES = {r["id"]: r for r in json.loads((Path(__file__).parent / "data/appetite_guide.json").read_text())}
STRICTNESS = {"Accept": 0, "Refer": 1, "Decline": 2}
# Rules that name an exception which is softer than their headline rating.
EXCEPTIONS = {"I15": {"property": "Refer"}, "I63": {"property": "Refer", "liability": "Refer"}}
# Judgment rules: the advising agent decides whether these apply. Code checks every other rule.
BY_AGENT = ["B5", "B12", "B21", "B22", "L3", "L7", "G11", "G18", "C8", "C10"]


def strictest(results):
    return max(results, key=STRICTNESS.get, default="Accept")


def industries_text():
    return "\n".join(f"{r['id']}: {r['what']}. Property {r['property']}, liability {r['liability']}." + (f" {r['conditions']}." if r["conditions"] else "")
                     for r in RULES.values() if r["id"][0] == "I")


def judgment_text():
    return "\n".join(f"{i}: {RULES[i]['what']}. {RULES[i]['result']}." for i in BY_AGENT)
