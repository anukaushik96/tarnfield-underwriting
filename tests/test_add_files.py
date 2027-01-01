"""After "Add files" the page shows at once what came of it."""
import html

import pytest
from test_app import load, signed_in, sub
from test_lost_and_mixed import ANOTHER_BUSINESS, LOSS_RUNS

from app import pipeline
from app.db import must, q

KEY = "02-missing-loss-runs"


@pytest.fixture
def maya(world):
    load(KEY)
    return signed_in("Maya")


def add(c, ref, files=(), note=""):
    assert c.post(f"/s/{ref}/files", data={"note": note}, files=[("files", f) for f in files], headers={"referer": f"http://testserver/s/{ref}"}).headers["location"] == f"/s/{ref}"
    return html.unescape(c.get(f"/s/{ref}").text)


@pytest.mark.parametrize("files,note", [([LOSS_RUNS], ""), ([], "The roof was replaced in 2019.")])
def test_the_page_shows_the_agents_reading_straight_away(maya, files, note):
    ref = sub(KEY)["ref"]
    text = add(maya, ref, files, note)
    assert "Added. The agents are reading" in text and "data-live" in text and "Agents reading" in text and "round 2" in text
    assert 'id="do-files"' not in text and (not files or "loss_runs.pdf" in text)
    assert "moved on" in add(maya, ref, [LOSS_RUNS])  # the same files cannot go in twice
    assert must("select count(*) n from emails where subject like %s", [f"[{ref}]%"])["n"] == 1


def test_a_check_that_does_not_finish_shows_on_the_page(maya, monkeypatch):
    ref, real = sub(KEY)["ref"], pipeline.docs.parse
    monkeypatch.setattr(pipeline.docs, "parse", lambda *a: 1 / 0)
    text = add(maya, ref, [LOSS_RUNS])
    assert "Saved. It is checked first" in text and "still being checked" in text and "data-live" in text
    monkeypatch.setattr(pipeline.docs, "parse", real)
    pipeline.tick()
    text = maya.get(f"/s/{ref}").text
    assert "still being checked" not in text and "Agents reading" in text


def test_a_form_for_another_business_is_not_called_added(maya):
    ref = sub(KEY)["ref"]
    text = add(maya, ref, [ANOTHER_BUSINESS])
    new = must("select ref from submissions order by id desc")["ref"]
    assert new != ref and f"Not added to {ref}." in text and f"its own submission, {new}." in text and "round 2" not in text and "data-live" not in text
    q("update emails set verdict='clear'")
    text = add(maya, ref, [ANOTHER_BUSINESS])
    assert f"already here as {new}" in text and "/held/" in text and must("select count(*) n from submissions")["n"] == 2


def test_an_empty_file_is_held(maya):
    ref = sub(KEY)["ref"]
    text = add(maya, ref, [("empty.pdf", b"")])
    e = must("select id, verdict from emails order by id desc")
    assert e["verdict"] == "held" and f"Not added to {ref} yet" in text and f"/held/{e['id']}" in text and "data-live" not in text
