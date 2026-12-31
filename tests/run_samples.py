"""Runs sample emails through the real agents and prints what happened. Uses the Gemini key, so it isn't part of the tests.

    python tests/run_samples.py 1 2 3       runs the samples whose names start with 1, 2 and 3
"""
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import accuracy, db, pipeline  # noqa: E402

db.set_up()
for start in sys.argv[1:] or "12345678":
    path = next(p for p in sorted((ROOT / "samples/emails").glob(f"{start}-*.eml"), key=lambda p: p.stem) if "reply" not in p.stem)
    sid, began = pipeline.receive(path.read_bytes()), time.time()
    with db.connect() as c:
        c.execute("UPDATE submission SET status = 'working', error = NULL, lease = NULL WHERE id = %s AND status = 'failed'", [sid])
    s = pipeline.run_next(sid)
    while s["status"] == "working" and not s["busy"]:
        s = pipeline.run_next(sid)
    with db.connect() as c:
        row = db.one(c, "SELECT * FROM submission WHERE id = %s", sid)
        print(f"\n===== {path.stem}: {row['status']} {row['stop'] or ''} {row['error'] or ''} ({time.time() - began:.0f} s)")
        for e in db.many(c, "SELECT * FROM event WHERE submission_id = %s ORDER BY id", sid):
            print(f"  {e['who']:6} {e['actor']}: {e['did'][:260]} {e['data'].get('model', '')} {e['data'].get('seconds', '')} {e['data'].get('tokens_in', '')}/{e['data'].get('tokens_out', '')}")
        for f in db.many(c, "SELECT * FROM finding WHERE submission_id = %s ORDER BY id", sid):
            print(f"  [{f['kind']}{' STOP' if f['blocks'] else ''}] {f['title']}. {f['detail'][:300]} >> {f['explanation'] or ''}")
        for a in db.many(c, "SELECT * FROM advice WHERE submission_id = %s ORDER BY id DESC LIMIT 1", sid):
            print("  ADVICE", a["outcome"], a["level"], a["headline"], *[f"\n    - {r['text']} {r['rules']}" for r in a["reasons"]], *[f"\n    ? {d}" for d in a["doubts"]])
        row = next(r for r in accuracy.measure(c)["rows"] if r["sample"]["id"] == path.stem)
        if row["checks"]:
            print(f"  ACCURACY {row['right']} of {len(row['checks'])}; {row['result']}")
            for x in row["wrong"]:
                print(f"    wrong: {x['what']}: expected {x['expected']}, read {x['got']}")
