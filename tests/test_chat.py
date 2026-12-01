"""astro_chat: sessions, fact sheet, BM25 retrieval, LLM call and checks.

The engine runs in-process over ASGI, the LLM is an httpx MockTransport and the
books are small fixture files, so nothing here needs the network.
"""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from astro_chat import app as chat_app
from astro_chat import checks, facts, retrieval
from astro_engine import guard
from astro_engine.api import app as engine_app

BIRTH = {"date": "1990-01-15", "time": "04:30", "latitude": 28.61,
         "longitude": 77.21, "timezone": "Asia/Kolkata"}

BOOK = """CHAPTER 24 Effects of the Lords of Houses
Page 12
If the lord of the ascendant is in the ascendant itself, the native will be
healthy, valorous, intelligent and fickle minded, with two wives.
\f
Page 13
If the lord of the second is in the eighth, the native will have abundant
land and wealth but little marital happiness.
CHAPTER 27 Shadbala
Page 40
Uchcha bala is found by taking the distance of the planet from its point of
debilitation and dividing it by three.
"""
GARBAGE = "~~ |||| 1. ;; 2'3 ,, .. %% ## 77 88 99 // \\\\ -- __ ++ == ** " * 40


@pytest.fixture
def books(tmp_path):
    (tmp_path / "bphs_santhanam_v1.txt").write_text(BOOK, encoding="utf-8")
    (tmp_path / "vol1.txt").write_text(GARBAGE, encoding="utf-8")
    return tmp_path


class FakeLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    def __call__(self, request):
        self.requests.append(json.loads(request.content))
        status, body = self.replies.pop(0)
        return httpx.Response(status, json=body)


def completion(text, reasoning="thinking..."):
    return 200, {"choices": [{"message": {"role": "assistant", "content": text,
                                          "reasoning_content": reasoning}}]}


@pytest.fixture
def client_for(books, monkeypatch):
    monkeypatch.delenv("ASTRO_API_KEYS", raising=False)
    monkeypatch.setenv("CHAT_RETRY_BASE", "0")
    made = []

    def make(llm):
        app = chat_app.create_app(
            engine_transport=httpx.ASGITransport(app=engine_app),
            llm_transport=httpx.MockTransport(llm),
            books_dir=str(books),
        )
        c = TestClient(app)
        made.append(c)
        return c

    yield make
    monkeypatch.undo()  # restore env before re-reading it
    guard.configure()


def new_session(client):
    r = client.post("/v1/sessions", json={**BIRTH, "name": "Test"})
    assert r.status_code == 200, r.text
    return r.json()


# ---- retrieval -------------------------------------------------------------

def test_bm25_ranks_relevant_chunk_and_tags_it(books):
    index = retrieval.BookIndex.load(str(books))
    hits = index.search("lord of the second in the eighth wealth", k=2)
    assert hits
    top = hits[0]
    assert "eighth" in top.text
    assert top.book == "bphs_santhanam_v1"
    assert top.page == 13
    assert top.chapter == "24"


def test_garbage_chunks_are_dropped(books):
    index = retrieval.BookIndex.load(str(books))
    assert all(c.book != "vol1" for c in index.chunks)


def test_alpha_ratio():
    assert retrieval.alpha_ratio("abc def") > 0.8
    assert retrieval.alpha_ratio(GARBAGE) < 0.3


def test_missing_books_dir_gives_empty_index(tmp_path):
    index = retrieval.BookIndex.load(str(tmp_path / "nope"))
    assert index.search("anything") == []


# ---- fact sheet ------------------------------------------------------------

@pytest.fixture(scope="module")
def engine_data():
    c = TestClient(engine_app)
    return (c.post("/v1/chart", json={**BIRTH, "include_yogas": True}).json(),
            c.post("/v1/rules", json=BIRTH).json(),
            c.post("/v1/shadbala", json=BIRTH).json())


def test_fact_sheet_contents_and_size(engine_data):
    sheet = facts.fact_sheet(*engine_data)
    assert "Lagna: Vrischika" in sheet
    assert "Sun: Makara (Capricorn), house 3" in sheet
    assert "Uttara Ashadha pada 2" in sheet
    assert "House 1 (Vrischika): lord Mars" in sheet
    assert "mahadasha Mars" in sheet
    assert "bphs.house_lords.1_in_1" in sheet and "ch.26 v.1" in sheet
    assert "rupas" in sheet
    assert "Gajakesari" not in sheet  # absent yogas are left out
    assert 2000 < len(sheet) < 9000


def test_placements_map(engine_data):
    p = facts.placements(engine_data[0])
    assert p["Sun"] == {"sign": "Makara", "sign_en": "Capricorn", "house": 3}


# ---- consistency check -----------------------------------------------------

def test_checks_flag_wrong_sign_and_house(engine_data):
    p = facts.placements(engine_data[0])
    reply = ("The Sun in Capricorn gives discipline. Mars is in Leo, and "
             "the Sun in the 5th house shows creativity. Mars in the 1st house.")
    found = checks.check_reply(reply, p)
    bad = [c for c in found if not c["ok"]]
    assert {(c["graha"], c["kind"]) for c in bad} == {("Mars", "sign"), ("Sun", "house")}
    assert any(c["ok"] and c["graha"] == "Sun" and c["kind"] == "sign" for c in found)


# ---- API -------------------------------------------------------------------

def test_session_lifecycle(client_for):
    c = client_for(FakeLLM([]))
    s = new_session(c)
    assert s["session_id"] and s["expires_at"]
    assert "Vrischika" in s["summary"]
    got = c.get(f"/v1/sessions/{s['session_id']}").json()
    assert got["name"] == "Test" and "Lagna" in got["facts"]
    assert c.delete(f"/v1/sessions/{s['session_id']}").status_code == 204
    assert c.get(f"/v1/sessions/{s['session_id']}").status_code == 404


def test_engine_error_passes_through(client_for):
    c = client_for(FakeLLM([]))
    r = c.post("/v1/sessions", json={**BIRTH, "date": "1990-13-45"})
    assert r.status_code == 422


def test_message_builds_prompt_and_returns_checked_reply(client_for):
    llm = FakeLLM([completion("Mars is in Leo [facts]."),
                   completion("Second answer.")])
    c = client_for(llm)
    sid = new_session(c)["session_id"]
    r = c.post(f"/v1/sessions/{sid}/messages",
               json={"message": "What does the lord of the ascendant in the ascendant give?"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reply"] == "Mars is in Leo [facts]."
    assert "reasoning" not in body and "reasoning_content" not in json.dumps(body)
    assert body["sources"] and all(len(s["snippet"]) <= 300 for s in body["sources"])
    assert any(not ch["ok"] and ch["graha"] == "Mars" for ch in body["checks"])

    req = llm.requests[0]
    assert req["thinking_mode"] is True and req["search_enabled"] is False
    system = req["messages"][0]
    assert system["role"] == "system"
    assert "Lagna: Vrischika" in system["content"] and "ascendant" in system["content"]
    assert req["messages"][-1] == {"role": "user", "content":
                                   "What does the lord of the ascendant in the ascendant give?"}

    c.post(f"/v1/sessions/{sid}/messages", json={"message": "And then?"})
    roles = [m["role"] for m in llm.requests[1]["messages"]]
    assert roles == ["system", "user", "assistant", "user"]


def test_env_flags(client_for, monkeypatch):
    monkeypatch.setenv("CHAT_THINKING", "false")
    monkeypatch.setenv("CHAT_SEARCH", "true")
    llm = FakeLLM([completion("ok")])
    c = client_for(llm)
    sid = new_session(c)["session_id"]
    c.post(f"/v1/sessions/{sid}/messages", json={"message": "hi"})
    assert llm.requests[0]["thinking_mode"] is False
    assert llm.requests[0]["search_enabled"] is True


def test_retries_429_and_5xx(client_for):
    llm = FakeLLM([(429, {"error": "slow"}), (502, {"error": "bad"}), completion("done")])
    c = client_for(llm)
    sid = new_session(c)["session_id"]
    r = c.post(f"/v1/sessions/{sid}/messages", json={"message": "hi"})
    assert r.status_code == 200 and r.json()["reply"] == "done"
    assert len(llm.requests) == 3


def test_gives_up_after_retries(client_for):
    llm = FakeLLM([(429, {})] * 4)
    c = client_for(llm)
    sid = new_session(c)["session_id"]
    r = c.post(f"/v1/sessions/{sid}/messages", json={"message": "hi"})
    assert r.status_code == 502
    # A failed turn is not recorded in history.
    assert c.get(f"/v1/sessions/{sid}").json()["history"] == []


def test_unknown_session_404(client_for):
    c = client_for(FakeLLM([]))
    assert c.post("/v1/sessions/nope/messages", json={"message": "x"}).status_code == 404


def test_session_expires(client_for, monkeypatch):
    c = client_for(FakeLLM([]))
    sid = new_session(c)["session_id"]
    store = c.app.state.sessions
    store.sessions[sid].expires -= 10_000
    assert c.get(f"/v1/sessions/{sid}").status_code == 404


def test_health_and_guard(client_for, monkeypatch):
    c = client_for(FakeLLM([]))
    h = c.get("/health").json()
    assert h["status"] == "ok" and h["book_chunks"] >= 2
    monkeypatch.setenv("ASTRO_API_KEYS", "k1")
    guard.configure()
    assert c.post("/v1/sessions", json=BIRTH).status_code == 401
    assert c.get("/health").status_code == 200


# ---- precomputed charts, heartbeat, sweep ----------------------------------

def test_parse_placements_from_fact_sheet(engine_data):
    sheet = facts.fact_sheet(*engine_data)
    assert facts.parse_placements(sheet) == facts.placements(engine_data[0])


def test_facts_endpoint_returns_sheet_and_raw_outputs(client_for):
    c = client_for(FakeLLM([]))
    r = c.post("/v1/facts", json=BIRTH)
    assert r.status_code == 200, r.text
    body = r.json()
    assert "Lagna: Vrischika" in body["facts"]
    assert body["chart"]["lagna"]["sign"] == "Vrischika"
    assert "rules" in body["rules"] and "planets" in body["shadbala"]
    assert body["summary"]


def failing_engine(request):
    raise AssertionError("engine must not be called")


@pytest.fixture
def offline_client(books, monkeypatch):
    monkeypatch.delenv("ASTRO_API_KEYS", raising=False)
    app = chat_app.create_app(engine_transport=httpx.MockTransport(failing_engine),
                              llm_transport=httpx.MockTransport(FakeLLM([completion("Mars is in Leo.")])),
                              books_dir=str(books))
    yield TestClient(app)
    monkeypatch.undo()
    guard.configure()


def test_session_from_precomputed_fact_sheet(offline_client, engine_data):
    sheet = facts.fact_sheet(*engine_data)
    r = offline_client.post("/v1/sessions", json={"chart_id": "c-42", "facts": sheet})
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["chart_id"] == "c-42" and "Vrischika" in s["summary"]
    m = offline_client.post(f"/v1/sessions/{s['session_id']}/messages", json={"message": "Mars?"})
    assert m.status_code == 200 and m.json()["chart_id"] == "c-42"
    assert any(not ch["ok"] and ch["graha"] == "Mars" for ch in m.json()["checks"])
    assert offline_client.get(f"/v1/sessions/{s['session_id']}").json()["chart_id"] == "c-42"


def test_session_from_raw_engine_outputs(offline_client, engine_data):
    chart, rules, shad = engine_data
    r = offline_client.post("/v1/sessions", json={"chart_id": "c-7", "chart": chart,
                                                  "rules": rules, "shadbala": shad})
    assert r.status_code == 200, r.text
    got = offline_client.get(f"/v1/sessions/{r.json()['session_id']}").json()
    assert got["facts"] == facts.fact_sheet(chart, rules, shad)


def test_session_request_needs_some_input(offline_client):
    assert offline_client.post("/v1/sessions", json={"chart_id": "x"}).status_code == 422


def test_heartbeat_slides_ttl(client_for):
    c = client_for(FakeLLM([]))
    sid = new_session(c)["session_id"]
    store = c.app.state.sessions
    store.sessions[sid].expires -= 600
    before = store.sessions[sid].expires
    r = c.post(f"/v1/sessions/{sid}/heartbeat")
    assert r.status_code == 200 and r.json()["expires_at"]
    assert store.sessions[sid].expires > before
    assert c.post("/v1/sessions/nope/heartbeat").status_code == 404


def test_sweep_purges_expired():
    store = chat_app.InMemorySessionStore(ttl_seconds=60)
    live = store.add(chart_id=None, name=None, facts="f", summary="s", placements={})
    dead = store.add(chart_id=None, name=None, facts="f", summary="s", placements={})
    store.sessions[dead.id].expires = 0
    assert store.sweep() == 1
    assert dead.id not in store.sessions and live.id in store.sessions


# ---- retrieval quality -----------------------------------------------------

# Shaped like the Santhanam OCR: glued words, Devanagari read as Latin junk,
# and a curse chapter that repeats the query's words between garble.
VERSE_BOOK = """CHAPTER 24 Effects of Bhava Lords
Page 180
     qfli qrqi iilGt: tRt qnRfHF.til: I
     qqfri:t aqftrdtrr$r qRErqfitta:ll t tll
6. If theascendantlord is in the 6th and relatedto a malefic, the native
will be bereft of physical happiness and will be troubled by enemies.
Notes: The ascendantlord going to the 6th housewill make the native
suffer from diseases if there is no benefic aspect.
7. If the ascendant lord is in the 7th, the native will have a wife who
does not live long and he will wander about.
CHAPTER 82 Curses of Previous Birth
Page 790
lord lord ascendant qqfF lQq: 6th lord {tfi{a'l gqattlit:llqll ascendant
tqt qf{ dfeqa:I Itlt ga ftual i< lord 6th sixth rnrnfqq: gqqii lord
ascendant gt{i ilii cnil: g?ilFl ua{il: l' Serql6oEt[: r6ITIt targr: q('FIIiFEllllll
"""


@pytest.fixture
def verse_index(tmp_path):
    (tmp_path / "bphs_santhanam_v1.txt").write_text(VERSE_BOOK, encoding="utf-8")
    return retrieval.BookIndex.load(str(tmp_path))


def test_garbled_tokens_detected():
    assert retrieval.looks_like_word("ascendant")
    assert retrieval.looks_like_word("6th")
    for junk in ("qfli", "iilGt", "qnRfHF.til", "gqattlit:llqll", "r6ITIt", "{tfi{a'l"):
        assert not retrieval.looks_like_word(junk), junk


def test_noisy_chunk_does_not_outrank_verse(verse_index):
    hits = verse_index.search("What does my lagna lord in the sixth house mean?", k=3)
    assert hits and hits[0].chapter == "24"
    assert "6th" in hits[0].text
    assert all(h.chapter != "82" for h in hits)


def test_glued_words_are_split(verse_index):
    assert "ascendant" in retrieval.tokens("theascendantlord", verse_index.vocab)
    assert "lord" in retrieval.tokens("theascendantlord", verse_index.vocab)


def test_garble_lines_stripped_from_snippets(verse_index):
    hit = verse_index.search("ascendant lord 6th", k=1)[0]
    assert "qqfri" not in hit.text and "tRt" not in hit.text


def test_query_terms_are_normalised():
    assert retrieval.tokens("Lagna lord in sixth") == retrieval.tokens("ascendant lord in 6th")


def test_query_expansion_from_chart(engine_data):
    ctx = facts.query_context(facts.fact_sheet(*engine_data))
    assert ctx["house_lords"][1] == "Mars"
    assert ctx["placements"]["Mars"]["house"] == 1
    assert ctx["dasha"][0] == "Mars"
    q = retrieval.expand_query("How is my lagna lord placed?", ctx)
    assert "ascendant lord in 1st house" in q
    q = retrieval.expand_query("What about the 2nd lord?", ctx)
    assert "2nd lord in 8th house" in q  # Jupiter, lord of 2, sits in 8
    q = retrieval.expand_query("Tell me about Saturn", ctx)
    assert "saturn in 2nd house" in q.lower() and "dhanu" in q.lower()
    q = retrieval.expand_query("What does my current dasha bring?", ctx)
    assert "mars" in q.lower() and "sun" in q.lower()
    assert retrieval.expand_query("hello", ctx).startswith("hello")


# ---- richer fact sheet -----------------------------------------------------

def test_fact_sheet_aspects(engine_data):
    sheet = facts.fact_sheet(*engine_data)
    assert "Mars (house 1) aspects houses 4, 7, 8; grahas Jupiter" in sheet


def test_fact_sheet_conjunctions(engine_data):
    sheet = facts.fact_sheet(*engine_data)
    assert "Mercury + Saturn in Dhanu (house 2)" in sheet


def test_fact_sheet_natural_nature(engine_data):
    chart = engine_data[0]
    sheet = facts.fact_sheet(*engine_data)
    line = next(l for l in sheet.splitlines() if l.startswith("Natural malefics:"))
    for name, g in chart["grahas"].items():
        if g["bphs_nature"] == "malefic":
            assert name in line
    assert "Moon (" in sheet  # Moon's nature carries its paksha reason


def test_functional_nature_scorpio_lagna():
    lords = {1: "Mars", 2: "Jupiter", 3: "Saturn", 4: "Saturn", 5: "Jupiter",
             6: "Mars", 7: "Venus", 8: "Mercury", 9: "Moon", 10: "Sun",
             11: "Mercury", 12: "Venus"}
    fn = facts.functional_nature(lords)
    assert fn["Mars"] == "benefic" and fn["Jupiter"] == "benefic" and fn["Moon"] == "benefic"
    assert fn["Saturn"] == "malefic" and fn["Mercury"] == "malefic"
    assert fn["Sun"] == "neutral" and fn["Venus"] == "neutral"


def test_functional_nature_yogakaraka():
    # Taurus lagna: Saturn owns 9 and 10.
    lords = {1: "Venus", 2: "Mercury", 3: "Moon", 4: "Sun", 5: "Mercury", 6: "Venus",
             7: "Mars", 8: "Jupiter", 9: "Saturn", 10: "Saturn", 11: "Jupiter", 12: "Mars"}
    assert facts.functional_nature(lords)["Saturn"] == "yogakaraka"
    assert facts.functional_nature(lords)["Jupiter"] == "malefic"


def test_fact_sheet_still_compact(engine_data):
    assert len(facts.fact_sheet(*engine_data)) < 9000


def test_query_naming_a_house_is_not_overridden(engine_data):
    ctx = facts.query_context(facts.fact_sheet(*engine_data))
    q = retrieval.expand_query("What if the lagna lord is in the 6th?", ctx)
    assert "1st house" not in q
