"""Granola meeting-notes connector, reading Granola's public REST API.

Each meeting becomes up to two artifacts:

- the **note** (``item_kind="note"``, native id ``not_…``): a short header (when, who), the AI
  summary, and the owner's own notes — Markdown, so the chunker cuts on its headings;
- its **transcript** (``item_kind="transcript"``, native id ``not_…#transcript``): the
  utterances as speaker-labelled messages, windowed like a chat.

Notes change after the meeting (summaries get regenerated, notes edited), so this is a mutable
source — the ``TreeSource`` protocol, with Granola's ``updated_at`` standing in for a file mtime:

- **incremental** (``changed``): list the notes updated at/after the cursor (the newest
  ``updated_at`` seen so far), skip those already indexed at that instant, fetch the rest;
- **reconcile** (``fingerprints`` + ``load``, used by ``--full``): list every note so the
  pipeline can diff ``updated_at`` against the indexed manifest — catching anything the cursor
  missed and pruning notes deleted in Granola.

Failure rules: a rejected key (401/403) or an API that stays unreachable through the retries
fails the source, leaving its cursor and its indexed documents untouched. A single note that
can't be fetched or parsed is logged and skipped; the nightly reconcile picks it up. The API
lists a note only once its AI summary exists, so a meeting appears after Granola has processed it.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog

from fundus import __version__
from fundus.models import Cursor, FileStat, SourceItem, TextPayload

log = structlog.get_logger("fundus.sources.granola")

API_URL = "https://public-api.granola.ai/v1"
KEY_ENV = "FUNDUS_GRANOLA_KEY"
TRANSCRIPT_SUFFIX = "#transcript"

_LIST_PAGE = 30  # the list endpoint's maximum page size
_TRANSCRIPT_PAGE = 100  # the transcript endpoint's maximum page size
_NOTE_ID = re.compile(r"^not_[A-Za-z0-9]{14}$", re.IGNORECASE)
_HEADING = re.compile(r"^(#{1,6})(?=\s|$)")
_FENCE = ("```", "~~~")


class GranolaError(RuntimeError):
    """A definitive error response from the Granola API (HTTP status + Granola's error code)."""

    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(f"Granola API {status} {code}" + (f": {message}" if message else ""))
        self.status = status
        self.code = code


class GranolaAuthError(GranolaError):
    """401/403: the key is missing, revoked, or not allowed — fails the whole source."""


class GranolaUnavailable(RuntimeError):
    """The API kept failing (rate limit, server error, network) through every retry."""


def _error(resp: httpx.Response) -> tuple[str, str]:
    try:
        body = resp.json()
    except ValueError:
        return "HTTP_ERROR", ""
    if not isinstance(body, dict):
        return "HTTP_ERROR", ""
    return str(body.get("code") or "HTTP_ERROR"), str(body.get("message") or "")


def _retry_after(resp: httpx.Response) -> float | None:
    try:
        return min(60.0, max(0.0, float(resp.headers.get("Retry-After", ""))))
    except ValueError:
        return None


class GranolaClient:
    """A small, polite client for the read endpoints fundus needs.

    Requests are spaced at least ``min_interval`` apart (the documented sustained limit is
    5 requests/s) and a 429, a 5xx, or a dropped connection is retried with exponential
    backoff, honouring ``Retry-After`` when sent. The key only ever travels in the
    Authorization header; it is never part of an error message.
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = API_URL,
        http: httpx.Client | None = None,
        timeout: float = 60.0,
        min_interval: float = 0.25,
        max_attempts: int = 5,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "User-Agent": f"fundus/{__version__}",
        }
        self._http = http or httpx.Client(timeout=timeout)
        self._min_interval = min_interval
        self._max_attempts = max(1, max_attempts)
        self._sleep = sleep
        self._clock = clock
        self._last: float | None = None

    def _throttle(self) -> None:
        if self._last is not None:
            wait = self._last + self._min_interval - self._clock()
            if wait > 0:
                self._sleep(wait)
        self._last = self._clock()

    def get(self, path: str, params: dict[str, str | int] | None = None) -> dict[str, Any]:
        """GET one endpoint; return its JSON object, retrying transient failures."""
        failure = ""
        delay = 0.0
        for attempt in range(1, self._max_attempts + 1):
            if delay:
                self._sleep(delay)
            self._throttle()
            backoff = min(30.0, 2.0 ** (attempt - 1))  # 1, 2, 4, 8 s before attempts 2..5
            try:
                resp = self._http.get(self._base + path, params=params, headers=self._headers)
            except httpx.TransportError as exc:
                failure, delay = f"{type(exc).__name__}: {exc}", backoff
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                code, _message = _error(resp)
                failure, delay = f"{resp.status_code} {code}", _retry_after(resp) or backoff
                continue
            if resp.status_code >= 400:
                code, message = _error(resp)
                cls = GranolaAuthError if resp.status_code in {401, 403} else GranolaError
                raise cls(resp.status_code, code, message)
            body = resp.json()
            if not isinstance(body, dict):
                raise GranolaError(resp.status_code, "BAD_RESPONSE", "expected a JSON object")
            return body
        raise GranolaUnavailable(
            f"Granola API {path} failed {self._max_attempts} times; last: {failure}"
        )

    def _pages(self, path: str, key: str, params: dict[str, str | int]) -> Iterator[Any]:
        """Follow ``hasMore``/``cursor`` pagination, yielding the items under ``key``."""
        seen: set[str] = set()
        while True:
            body = self.get(path, params)
            yield from body.get(key) or []
            cursor = body.get("cursor")
            if not body.get("hasMore") or not cursor:
                return
            if cursor in seen:  # a server bug must not become an endless loop
                raise GranolaError(200, "CURSOR_LOOP", f"{path} returned a repeated cursor")
            seen.add(cursor)
            # Repeat the filters with the cursor: the list endpoint silently drops a filter
            # (updated_after) that isn't re-sent alongside it.
            params = {**params, "cursor": cursor}

    def list_notes(self, updated_after: str | None = None) -> list[dict[str, Any]]:
        """Every note the key can see (newest first by creation), optionally only those updated
        at/after ``updated_after`` (inclusive)."""
        params: dict[str, str | int] = {"page_size": _LIST_PAGE}
        if updated_after:
            params["updated_after"] = updated_after
        return list(self._pages("/notes", "notes", params))

    def get_note(self, note_id: str, *, transcript: bool) -> dict[str, Any]:
        """One note, with its transcript inline when asked. A transcript too large to inline
        (413) is fetched from the paginated transcript endpoint instead."""
        try:
            return self.get(f"/notes/{note_id}", {"include": "transcript"} if transcript else None)
        except GranolaError as exc:
            if not (transcript and exc.status == 413):
                raise
        note = self.get(f"/notes/{note_id}")
        note["transcript"] = self.transcript(note_id)
        return note

    def transcript(self, note_id: str) -> list[dict[str, Any]]:
        params: dict[str, str | int] = {"page_size": _TRANSCRIPT_PAGE}
        try:
            return list(self._pages(f"/notes/{note_id}/transcript", "transcript", params))
        except GranolaAuthError as exc:
            if exc.status == 403:  # an admin turned off API transcript access
                return []
            raise


# --- Rendering a note ------------------------------------------------------------------------


def parse_ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _zone(dt: datetime) -> str:
    if not dt.utcoffset():
        return "UTC"
    z = dt.strftime("%z")
    return f"UTC{z[:3]}:{z[3:]}"


def _when(start: datetime, end: datetime | None) -> str:
    """'2024-03-02 09:00-09:45 UTC-05:00', in the calendar event's own time zone."""
    out = start.strftime("%Y-%m-%d %H:%M")
    if end is not None and end.date() == start.date() and end.utcoffset() == start.utcoffset():
        out += end.strftime("-%H:%M")
    elif end is not None:
        out += end.strftime(" - %Y-%m-%d %H:%M")
    return f"{out} {_zone(start)}"


def _person(user: dict[str, Any]) -> str:
    name, email = user.get("name"), user.get("email")
    if name and email:
        return f"{name} <{email}>"
    return str(name or email or "")


def _dedupe(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(v for v in values if v))


def shift_headings(md: str, top: int) -> str:
    """Re-level Markdown headings so the shallowest becomes level ``top`` (fenced code is left
    alone). A summary's headings may start at any level; re-levelling them keeps the heading
    paths the chunker carries free of empty levels."""
    lines = md.splitlines()
    headings: list[tuple[int, int]] = []
    fenced = False
    for i, line in enumerate(lines):
        if line.lstrip().startswith(_FENCE):
            fenced = not fenced
        elif not fenced and (m := _HEADING.match(line)):
            headings.append((i, len(m.group(1))))
    if not headings:
        return md
    delta = top - min(level for _, level in headings)
    for i, level in headings:
        lines[i] = "#" * min(6, max(1, level + delta)) + lines[i][level:]
    return "\n".join(lines)


def meeting_start(note: dict[str, Any]) -> datetime:
    start = (note.get("calendar_event") or {}).get("scheduled_start_time")
    return parse_ts(start or note["created_at"])


def note_title(note: dict[str, Any]) -> str:
    event = note.get("calendar_event") or {}
    return str(note.get("title") or event.get("event_title") or "Untitled meeting")


def note_actors(note: dict[str, Any]) -> list[str]:
    """The attendees as "Name <email>" (the owner when the note lists none)."""
    people = note.get("attendees") or [note.get("owner") or {}]
    return _dedupe(_person(p) for p in people)


def note_markdown(note: dict[str, Any]) -> str:
    """The note as one Markdown document: a header (when, calendar event, organiser,
    attendees), the AI summary, then the owner's own notes under "My notes"."""
    event = note.get("calendar_event") or {}
    start = meeting_start(note)
    end_raw = event.get("scheduled_end_time") if event.get("scheduled_start_time") else None
    header = [f"Meeting: {_when(start, parse_ts(end_raw) if end_raw else None)}"]
    if event.get("event_title") and event["event_title"] != note.get("title"):
        header.append(f"Calendar event: {event['event_title']}")
    if event.get("organiser"):
        header.append(f"Organiser: {event['organiser']}")
    attendees = note_actors(note) if note.get("attendees") else []
    if attendees:
        header.append("Attendees: " + ", ".join(attendees))
    parts = ["\n".join(header)]
    summary = note.get("summary_markdown") or note.get("summary_text") or ""
    if summary.strip():
        parts.append(shift_headings(summary.strip(), top=1))
    private = note.get("private_notes_markdown") or note.get("private_notes_text") or ""
    if private.strip():
        parts.append("# My notes\n\n" + shift_headings(private.strip(), top=2))
    return "\n\n".join(parts)


def speaker_label(speaker: dict[str, Any], owner: str) -> str:
    """Who said it: an identified name, else the owner for their own microphone, else the
    anonymous diarization label (phone recordings), else "Them"."""
    if speaker.get("name"):
        return str(speaker["name"])
    attribution = speaker.get("attribution")
    if attribution == "me":
        return owner
    if speaker.get("diarization_label"):
        return str(speaker["diarization_label"])
    return "Them" if attribution == "them" else "Speaker"


def transcript_messages(note: dict[str, Any]) -> list[dict[str, str]]:
    """Utterances as chat messages. A message id is the utterance's start time — the API's
    ``from_time`` for fetching that slice of the transcript again."""
    owner = str((note.get("owner") or {}).get("name") or "Me")
    messages: list[dict[str, str]] = []
    for utterance in note.get("transcript") or []:
        text = str(utterance.get("text") or "").strip()
        start = utterance.get("start_time")
        if not text or not start:
            continue
        sender = speaker_label(utterance.get("speaker") or {}, owner)
        messages.append({"id": str(start), "ts": str(start), "sender": sender, "text": text})
    return messages


# --- The source ------------------------------------------------------------------------------


class GranolaSource:
    type = "granola"
    # `fundus reparse` re-extracts bytes past the extraction cache; Granola content arrives as
    # text, so there is nothing to re-extract (a forced re-fetch is `index --only X --force`).
    reparsable = False

    def __init__(
        self,
        name: str,
        *,
        api_key: str | None = None,
        api_key_env: str = KEY_ENV,
        transcripts: bool = True,
        tags: Sequence[str] = ("granola",),
        client: GranolaClient | None = None,
    ) -> None:
        self.name = name
        self._api_key = api_key
        self._api_key_env = api_key_env
        self._transcripts = transcripts
        self._tags = list(tags)
        self._client = client
        self._next_cursor: Cursor = ""
        # Sibling items of the note fetched last by `load` (its transcript, or its note), so
        # loading both artifacts of one meeting costs one API call.
        self._loaded: dict[str, SourceItem] = {}

    def _api(self) -> GranolaClient:
        # Resolved on first use, not at construction: building the source (as `fundus sources`,
        # `serve` and `reparse` do) must not require the key.
        if self._client is None:
            key = self._api_key or os.environ.get(self._api_key_env)
            if not key:
                raise RuntimeError(
                    f"granola source {self.name!r}: no API key — set {self._api_key_env} "
                    "(e.g. in the env_file) or api_key in the source config"
                )
            self._client = GranolaClient(key)
        return self._client

    def _list(self, updated_after: str | None) -> list[dict[str, Any]]:
        """Listed notes, minus trashed ones (only workspace-wide keys get to see those), and the
        cursor advanced to the newest ``updated_at`` seen."""
        listed = self._api().list_notes(updated_after)
        newest = updated_after or ""
        for summary in listed:
            if not newest or parse_ts(summary["updated_at"]) > parse_ts(newest):
                newest = str(summary["updated_at"])
        self._next_cursor = newest
        return [n for n in listed if not n.get("deleted_at")]

    def _fetch(self, note_id: str) -> dict[str, Any] | None:
        """One note (with its transcript when enabled); None if it can't be fetched. A key or
        availability failure propagates and fails the source instead."""
        if not _NOTE_ID.match(note_id):
            log.warning("not a Granola note id; skipped", source=self.name, note_id=note_id)
            return None
        try:
            return self._api().get_note(note_id, transcript=self._transcripts)
        except (GranolaAuthError, GranolaUnavailable):
            raise
        except GranolaError as exc:
            if exc.status == 404:  # deleted (or unshared) between listing and fetching
                log.info("note gone before fetch", source=self.name, note_id=note_id)
            else:
                log.warning("note fetch failed", source=self.name, note_id=note_id, error=str(exc))
            return None
        except ValueError as exc:  # an unparseable response body
            log.warning("note fetch failed", source=self.name, note_id=note_id, error=str(exc))
            return None

    def _items(self, note: dict[str, Any]) -> list[SourceItem]:
        try:
            return self._build_items(note)
        except (KeyError, TypeError, ValueError) as exc:  # a malformed note must not sink the run
            log.warning("note skipped", source=self.name, note_id=note.get("id"), error=str(exc))
            return []

    def _build_items(self, note: dict[str, Any]) -> list[SourceItem]:
        note_id = str(note["id"])
        title = note_title(note)
        updated = parse_ts(note["updated_at"]).timestamp()
        start = meeting_start(note)
        actors = note_actors(note)
        folders = (f.get("name") for f in note.get("folder_membership") or [])
        tags = _dedupe([*self._tags, *(str(f) for f in folders if f)])
        url = note.get("web_url") or None
        items = [
            SourceItem(
                source=self.name,
                type=self.type,
                native_id=note_id,
                item_kind="note",
                title=title,
                url=url,
                mime_type="text/markdown",
                mtime=updated,
                ts=start,
                actors=actors,
                tags=tags,
                payload=TextPayload(text=note_markdown(note)),
            )
        ]
        messages = transcript_messages(note) if self._transcripts else []
        if messages:
            items.append(
                SourceItem(
                    source=self.name,
                    type=self.type,
                    native_id=note_id + TRANSCRIPT_SUFFIX,
                    item_kind="transcript",
                    title=f"{title} (transcript)",
                    url=url,
                    mtime=updated,
                    ts=start,
                    actors=actors,
                    tags=tags,
                    payload=TextPayload(text=""),
                    extra={"messages": messages},
                )
            )
        return items

    # --- Source protocol ---

    def changed(self, cursor: Cursor | None) -> Iterator[SourceItem]:
        listed = self._list(cursor or None)
        since = parse_ts(cursor) if cursor else None
        for summary in listed:
            # updated_after is inclusive: a note updated exactly at the cursor was indexed last run.
            if since is not None and parse_ts(summary["updated_at"]) <= since:
                continue
            note = self._fetch(str(summary["id"]))
            if note is not None:
                yield from self._items(note)

    def live_ids(self) -> Iterator[str]:
        for native_id, _stat in self.fingerprints():
            yield native_id

    def current_cursor(self) -> Cursor:
        return self._next_cursor

    # --- TreeSource protocol (rsync-style --full reconcile) ---

    def fingerprints(self) -> Iterator[tuple[str, FileStat]]:
        """Every live artifact with its fingerprint: no size, the note's ``updated_at`` as mtime.

        The listing doesn't say whether a note has a transcript, so one is assumed; a note
        without one loads as None and is simply re-checked (one request) on each reconcile.
        """
        for summary in self._list(None):
            stat = FileStat(0, parse_ts(summary["updated_at"]).timestamp())
            yield str(summary["id"]), stat
            if self._transcripts:
                yield str(summary["id"]) + TRANSCRIPT_SUFFIX, stat

    def load(self, native_id: str) -> SourceItem | None:
        if native_id in self._loaded:
            return self._loaded.pop(native_id)
        note = self._fetch(native_id.split("#", 1)[0])
        items = {item.native_id: item for item in self._items(note)} if note else {}
        item = items.pop(native_id, None)
        self._loaded = items  # replace: only the most recent note's sibling is worth keeping
        return item
