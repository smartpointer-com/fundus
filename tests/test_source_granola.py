"""GranolaSource against an in-memory fake of the Granola public API (synthetic data only)."""

import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from fundus.chunk.dispatch import chunker_for
from fundus.core.pipeline import to_extraction
from fundus.extract.base import ExtractOptions
from fundus.index.mapping import to_index_document
from fundus.models import FileStat
from fundus.sources.granola import (
    GranolaAuthError,
    GranolaClient,
    GranolaSource,
    GranolaUnavailable,
    shift_headings,
    speaker_label,
)


def nid(i):
    return f"not_{i:014d}"


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def make_note(i, *, updated="2024-03-02T10:45:00.000Z", transcript=True, **overrides):
    """A full note as GET /v1/notes/{id}?include=transcript returns it. ``transcript``: True for
    a short default transcript, False for none, or a list of utterances."""
    note = {
        "id": nid(i),
        "object": "note",
        "title": f"Fixture meeting {i}",
        "owner": {"name": "Ada Example", "email": "ada@example.com"},
        "created_at": _iso(datetime(2024, 3, 1, 10, tzinfo=UTC) + timedelta(hours=i)),
        "updated_at": updated,
        "deleted_at": None,
        "web_url": f"https://notes.example.com/d/{i}",
        "calendar_event": {
            "event_title": f"Fixture meeting {i}",
            "invitees": [{"email": "grace@example.org"}],
            "organiser": "ada@example.com",
            "calendar_event_id": "evt-1",
            "scheduled_start_time": "2024-03-02T05:00:00-05:00",
            "scheduled_end_time": "2024-03-02T05:45:00-05:00",
        },
        "attendees": [
            {"name": "Ada Example", "email": "ada@example.com"},
            {"name": "Grace Sample", "email": "grace@example.org"},
        ],
        "attachments": [],
        "folder_membership": [],
        "space_membership": [],
        "summary_text": "Decisions: ship the beta.",
        "summary_markdown": "### Decisions\n\n- Ship the beta\n\n### Next steps\n\n- Write the docs",
        "private_notes_text": "",
        "private_notes_markdown": "",
        "transcript": [
            {
                "text": "Shall we start?",
                "start_time": "2024-03-02T10:00:05.000Z",
                "end_time": "2024-03-02T10:00:07.000Z",
                "speaker": {"source": "microphone", "attribution": "me"},
            },
            {
                "text": "Yes, the beta is ready.",
                "start_time": "2024-03-02T10:00:09.000Z",
                "end_time": "2024-03-02T10:00:12.000Z",
                "speaker": {"source": "speaker", "attribution": "them", "name": "Grace Sample"},
            },
            {
                "text": "Great.",
                "start_time": "2024-03-02T10:00:13.000Z",
                "end_time": "2024-03-02T10:00:14.000Z",
                "speaker": {"source": "speaker", "attribution": "them"},
            },
        ],
    }
    if isinstance(transcript, list):
        note["transcript"] = transcript
    elif not transcript:
        note["transcript"] = None
    note.update(overrides)
    return note


class FakeGranola:
    """The list / get / transcript endpoints, paginated like the real API."""

    def __init__(self, notes):
        self.notes = {n["id"]: n for n in notes}
        self.requests = []
        self.queued = {}  # path -> responses served before the normal handler
        self.too_large = set()  # note ids whose inline transcript answers 413

    def handler(self, request):
        self.requests.append(request)
        path, q = request.url.path, dict(request.url.params)
        if self.queued.get(path):
            return self.queued[path].pop(0)
        if path == "/v1/notes":
            return self._list(q)
        if m := re.fullmatch(r"/v1/notes/(not_\d{14})", path):
            return self._get(m.group(1), q)
        if m := re.fullmatch(r"/v1/notes/(not_\d{14})/transcript", path):
            return self._transcript(m.group(1), q)
        return httpx.Response(404, json={"code": "NOT_FOUND", "message": "no route"})

    def _page(self, items, q, key):
        start, size = int(q.get("cursor", 0)), int(q["page_size"])
        more = start + size < len(items)
        page = items[start : start + size]
        return httpx.Response(
            200, json={key: page, "hasMore": more, "cursor": str(start + size) if more else None}
        )

    def _list(self, q):
        notes = sorted(self.notes.values(), key=lambda n: n["created_at"], reverse=True)
        if "updated_after" in q:  # inclusive, like the real endpoint
            bound = datetime.fromisoformat(q["updated_after"])
            notes = [n for n in notes if datetime.fromisoformat(n["updated_at"]) >= bound]
        fields = ("id", "object", "title", "owner", "created_at", "updated_at", "deleted_at")
        return self._page([{k: n[k] for k in fields} for n in notes], q, "notes")

    def _get(self, note_id, q):
        if note_id not in self.notes:
            return httpx.Response(404, json={"code": "NOTE_NOT_FOUND", "message": "Not found"})
        if q.get("include") == "transcript" and note_id in self.too_large:
            return httpx.Response(413, json={"code": "TRANSCRIPT_TOO_LARGE", "message": "big"})
        body = dict(self.notes[note_id])
        if q.get("include") != "transcript":
            body["transcript"] = None
        return httpx.Response(200, json=body)

    def _transcript(self, note_id, q):
        return self._page(self.notes[note_id]["transcript"] or [], q, "transcript")

    def paths(self):
        return [r.url.path for r in self.requests]


def _source(api, **kw):
    sleeps = []
    client = GranolaClient(
        "test-key",
        http=httpx.Client(transport=httpx.MockTransport(api.handler)),
        min_interval=0,
        sleep=sleeps.append,
    )
    src = GranolaSource("meetings", client=client, **kw)
    src.sleeps = sleeps
    return src


# --- changed(): the incremental pass ---------------------------------------------------------


def test_first_run_emits_note_and_transcript_items():
    api = FakeGranola([make_note(1)])
    items = list(_source(api).changed(None))
    note, transcript = items
    assert (note.native_id, note.item_kind) == (nid(1), "note")
    assert (transcript.native_id, transcript.item_kind) == (nid(1) + "#transcript", "transcript")
    assert (
        note.title == "Fixture meeting 1" and transcript.title == "Fixture meeting 1 (transcript)"
    )
    assert note.url == transcript.url == "https://notes.example.com/d/1"
    assert note.actors == ["Ada Example <ada@example.com>", "Grace Sample <grace@example.org>"]
    assert note.tags == ["granola"]
    assert note.ts == datetime(2024, 3, 2, 10, 0, tzinfo=UTC)  # the calendar start, not creation
    assert note.mtime == datetime(2024, 3, 2, 10, 45, tzinfo=UTC).timestamp()
    assert note.mime_type == "text/markdown"
    body = note.payload.text
    assert body.startswith("Meeting: 2024-03-02 05:00-05:45 UTC-05:00\n")
    assert "Attendees: Ada Example <ada@example.com>, Grace Sample <grace@example.org>" in body
    assert "# Decisions" in body and "### Decisions" not in body  # summary re-levelled to H1
    # one request per meeting: the transcript comes inline
    assert api.paths() == ["/v1/notes", f"/v1/notes/{nid(1)}"]
    assert api.requests[1].url.params["include"] == "transcript"
    assert api.requests[0].headers["authorization"] == "Bearer test-key"


def test_transcript_messages_carry_speaker_labels_and_start_times():
    (_note, transcript) = _source(FakeGranola([make_note(1)])).changed(None)
    msgs = transcript.extra["messages"]
    assert [m["sender"] for m in msgs] == ["Ada Example", "Grace Sample", "Them"]
    assert msgs[0]["id"] == msgs[0]["ts"] == "2024-03-02T10:00:05.000Z"


def test_private_notes_and_folders():
    note = make_note(
        1,
        private_notes_markdown="Item one\n\n## Open\n\n- item two",
        folder_membership=[{"id": "fol_1", "object": "folder", "name": "Folder A"}],
    )
    (item, _t) = _source(FakeGranola([note])).changed(None)
    assert item.payload.text.endswith("# My notes\n\nItem one\n\n## Open\n\n- item two")
    assert item.tags == ["granola", "Folder A"]


def test_incremental_uses_cursor_and_skips_the_boundary_note():
    old = make_note(1, updated="2024-03-02T10:45:00.000Z")
    new = make_note(2, updated="2024-03-03T09:00:00.000Z")
    api = FakeGranola([old, new])
    src = _source(api)
    items = list(src.changed("2024-03-02T10:45:00.000Z"))  # old is AT the cursor: indexed already
    assert {i.native_id for i in items} == {nid(2), nid(2) + "#transcript"}
    assert api.requests[0].url.params["updated_after"] == "2024-03-02T10:45:00.000Z"
    assert src.current_cursor() == "2024-03-03T09:00:00.000Z"


def test_idle_run_costs_one_request_and_keeps_the_cursor():
    api = FakeGranola([make_note(1, updated="2024-03-02T10:45:00.000Z")])
    src = _source(api)
    assert list(src.changed("2024-03-02T10:45:00.000Z")) == []
    assert api.paths() == ["/v1/notes"]
    assert src.current_cursor() == "2024-03-02T10:45:00.000Z"


def test_list_pagination_repeats_the_filter_with_the_cursor():
    base = datetime(2024, 3, 2, tzinfo=UTC)
    notes = [make_note(i, updated=_iso(base + timedelta(hours=i))) for i in range(1, 36)]
    api = FakeGranola(notes)
    src = _source(api, transcripts=False)
    items = list(src.changed("2024-03-01T00:00:00.000Z"))
    assert len(items) == 35  # 30 + 5 over two list pages
    lists = [r for r in api.requests if r.url.path == "/v1/notes"]
    assert len(lists) == 2
    assert lists[1].url.params["cursor"] == "30"
    assert lists[1].url.params["updated_after"] == "2024-03-01T00:00:00.000Z"


def test_transcripts_off_emits_notes_only():
    api = FakeGranola([make_note(1)])
    items = list(_source(api, transcripts=False).changed(None))
    assert [i.item_kind for i in items] == ["note"]
    assert "include" not in api.requests[1].url.params


def test_note_without_transcript_emits_only_the_note():
    items = list(_source(FakeGranola([make_note(1, transcript=False)])).changed(None))
    assert [i.item_kind for i in items] == ["note"]


def test_trashed_notes_are_skipped():
    api = FakeGranola([make_note(1, deleted_at="2024-03-05T00:00:00.000Z"), make_note(2)])
    src = _source(api)
    assert {i.native_id for i in src.changed(None)} == {nid(2), nid(2) + "#transcript"}
    assert [nid_ for nid_, _ in src.fingerprints()] == [nid(2), nid(2) + "#transcript"]


def test_oversized_transcript_falls_back_to_the_transcript_endpoint():
    utterances = [
        {
            "text": f"line {k}",
            "start_time": f"2024-03-02T10:{k // 60:02d}:{k % 60:02d}.000Z",
            "end_time": f"2024-03-02T10:{k // 60:02d}:{k % 60:02d}.500Z",
            "speaker": {"source": "speaker", "attribution": "them"},
        }
        for k in range(150)
    ]
    api = FakeGranola([make_note(1, transcript=utterances)])
    api.too_large.add(nid(1))
    (_note, transcript) = _source(api).changed(None)
    assert len(transcript.extra["messages"]) == 150
    pages = [r for r in api.requests if r.url.path.endswith("/transcript")]
    assert len(pages) == 2 and pages[1].url.params["cursor"] == "100"


# --- failure rules ---------------------------------------------------------------------------


def test_rate_limit_is_retried_honouring_retry_after():
    api = FakeGranola([make_note(1)])
    api.queued["/v1/notes"] = [
        httpx.Response(429, headers={"Retry-After": "3"}, json={"code": "RATE_LIMITED"}),
        httpx.Response(503, json={"code": "INTERNAL_ERROR"}),
    ]
    src = _source(api)
    assert len(list(src.changed(None))) == 2
    assert src.sleeps == [3.0, 2.0]  # Retry-After, then exponential backoff


def test_api_down_fails_the_source():
    api = FakeGranola([make_note(1)])
    api.queued["/v1/notes"] = [httpx.Response(500, json={"code": "INTERNAL_ERROR"})] * 5
    with pytest.raises(GranolaUnavailable, match="500 INTERNAL_ERROR"):
        list(_source(api).changed(None))


def test_rejected_key_fails_the_source_without_leaking_it():
    api = FakeGranola([make_note(1)])
    api.queued["/v1/notes"] = [httpx.Response(401, json={"code": "INVALID_API_KEY"})]
    with pytest.raises(GranolaAuthError) as exc:
        list(_source(api).changed(None))
    assert "INVALID_API_KEY" in str(exc.value) and "test-key" not in str(exc.value)


def test_one_bad_note_is_skipped_and_the_rest_indexed():
    api = FakeGranola([make_note(1), make_note(2)])
    api.queued[f"/v1/notes/{nid(1)}"] = [httpx.Response(400, json={"code": "VALIDATION_ERROR"})]
    items = list(_source(api).changed(None))
    assert {i.native_id for i in items} == {nid(2), nid(2) + "#transcript"}


def test_note_vanished_between_list_and_get_is_skipped():
    api = FakeGranola([make_note(1)])
    api.queued[f"/v1/notes/{nid(1)}"] = [httpx.Response(404, json={"code": "NOTE_NOT_FOUND"})]
    assert list(_source(api).changed(None)) == []


def test_a_malformed_note_is_skipped():
    api = FakeGranola([make_note(1), make_note(2)])
    # The listing is fine, but the detail lacks required fields.
    api.queued[f"/v1/notes/{nid(1)}"] = [httpx.Response(200, json={"id": nid(1)})]
    assert {i.native_id for i in _source(api).changed(None)} == {nid(2), nid(2) + "#transcript"}


def test_missing_key_is_reported_lazily(monkeypatch):
    monkeypatch.delenv("FUNDUS_GRANOLA_KEY", raising=False)
    src = GranolaSource("meetings")  # building the source needs no key
    with pytest.raises(RuntimeError, match="FUNDUS_GRANOLA_KEY"):
        list(src.changed(None))


def test_key_from_a_named_env_var(monkeypatch):
    monkeypatch.setenv("OTHER_GRANOLA_KEY", "k-from-env")
    src = GranolaSource("meetings", api_key_env="OTHER_GRANOLA_KEY")
    assert src._api()._headers["Authorization"] == "Bearer k-from-env"


# --- the --full reconcile: fingerprints + load ------------------------------------------------


def test_fingerprints_list_every_note_and_its_transcript():
    api = FakeGranola([make_note(1, updated="2024-03-02T10:45:00.000Z")])
    src = _source(api)
    stamp = datetime(2024, 3, 2, 10, 45, tzinfo=UTC).timestamp()
    assert list(src.fingerprints()) == [
        (nid(1), FileStat(0, stamp)),
        (nid(1) + "#transcript", FileStat(0, stamp)),
    ]
    assert src.current_cursor() == "2024-03-02T10:45:00.000Z"
    assert list(src.live_ids()) == [nid(1), nid(1) + "#transcript"]


def test_load_fetches_a_meeting_once_for_both_artifacts():
    api = FakeGranola([make_note(1)])
    src = _source(api)
    note, transcript = src.load(nid(1)), src.load(nid(1) + "#transcript")
    assert note.item_kind == "note" and transcript.item_kind == "transcript"
    assert api.paths() == [f"/v1/notes/{nid(1)}"]


def test_load_of_a_vanished_or_bogus_note_is_none():
    api = FakeGranola([])
    src = _source(api)
    assert src.load(nid(9)) is None
    assert src.load("../../etc/passwd") is None  # never interpolated into a request path
    assert api.paths() == [f"/v1/notes/{nid(9)}"]


# --- rendering helpers ------------------------------------------------------------------------


def test_shift_headings_relevels_and_ignores_fenced_code():
    md = "### A\n\ntext\n\n#### B\n\n```\n# not a heading\n```"
    assert shift_headings(md, top=1) == "# A\n\ntext\n\n## B\n\n```\n# not a heading\n```"
    assert shift_headings("no headings", top=1) == "no headings"


def test_speaker_label_precedence():
    assert speaker_label({"name": "Grace", "attribution": "them"}, "Ada") == "Grace"
    assert speaker_label({"attribution": "me"}, "Ada") == "Ada"
    assert speaker_label({"diarization_label": "Speaker B"}, "Ada") == "Speaker B"
    assert speaker_label({"attribution": "them"}, "Ada") == "Them"
    assert speaker_label({"source": "microphone"}, "Ada") == "Speaker"


# --- end to end through extraction, chunking, mapping ----------------------------------------


def test_items_chunk_and_map_into_index_documents():
    note, transcript = _source(FakeGranola([make_note(1)])).changed(None)
    extraction = to_extraction(note, None, None, ExtractOptions())
    assert any(b.type == "heading" and b.text == "Decisions" for b in extraction.blocks)
    note_docs = [to_index_document(note, c) for c in chunker_for(note).chunk(extraction, note)]
    assert note_docs[0].url == "https://notes.example.com/d/1"
    assert note_docs[0].mtime == note.mtime and note_docs[0].size == 0

    t_extraction = to_extraction(transcript, None, None, ExtractOptions())
    chunks = chunker_for(transcript).chunk(t_extraction, transcript)
    docs = [to_index_document(transcript, c) for c in chunks]
    assert docs[0].body.startswith("Ada Example: Shall we start?\nGrace Sample: Yes")
    assert docs[0].actors == note.actors  # the attendees, not the speaker labels
    assert docs[0].msg_ids[0] == "2024-03-02T10:00:05.000Z"
    assert docs[0].item_kind == "transcript"
