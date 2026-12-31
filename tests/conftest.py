import os
import sys
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "postgresql://postgres@localhost:5433/tarnfield_test")
os.environ.setdefault("DEMO_PASSWORD", "test-password")
os.environ.setdefault("SESSION_SECRET", "test-secret")
if "test" not in os.environ["DATABASE_URL"]:
    raise SystemExit("The tests empty the database they use, so its address must contain the word 'test'.")
sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

import pytest  # noqa: E402
import stand_in_agents  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def app(monkeypatch):
    """The real app on an empty database, with stand-ins for the four agents."""
    from app import db, main
    with db.connect() as c:
        c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    stand_in_agents.install(monkeypatch.setattr)
    with TestClient(main.app) as client:
        client.post("/sign-in", data=dict(person="priya", password="test-password"))
        yield Demo(client)


class Demo:
    def __init__(self, client):
        self.http = client

    def be(self, person):
        self.http.post("/sign-in", data=dict(person=person))

    def receive(self, sample):
        r = self.http.post("/inbox/sample", data=dict(id=sample), follow_redirects=False)
        return r.headers["location"].split("/")[-1]

    def run(self, sid):
        for _ in range(8):
            s = self.http.post(f"/submissions/{sid}/run").json()
            if s["status"] != "working":
                return s
        raise AssertionError("still working after eight steps")

    def do(self, sid, path, /, **data):
        r = self.http.post(f"/submissions/{sid}/{path}", data=data)
        assert r.status_code == 200, r.text
        return r.text

    def record(self, sid):
        return self.http.get(f"/submissions/{sid}/record.json").json()
