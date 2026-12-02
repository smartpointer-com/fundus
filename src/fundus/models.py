"""Core domain models shared across the Fundus pipeline.

These are the data contracts that flow between the building blocks: a source
emits ``SourceItem``s; an extractor turns document bytes into an
``ExtractionResult`` (ordered ``Block``s plus a Markdown serialization); a
chunker turns that into ``Chunk``s; and the sink stores ``IndexDocument``s.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, Field

# An opaque, per-source incremental position (e.g. a notmuch lastmod, a max
# rowid, or an ISO timestamp). Only the owning source interprets it.
Cursor = str


class FileStat(NamedTuple):
    """A file's change fingerprint for ``--full`` reconciliation (rsync-style quick-check).

    Size plus mtime is enough to detect an edit without hashing contents; a changed
    file almost always changes its size, and any in-place edit moves its mtime.
    """

    size: int
    mtime: float


class ManifestEntry(NamedTuple):
    """One indexed file's manifest row, read back from the index for ``--full`` reconciliation.

    ``extract_sig`` records which engine (and which output-affecting settings) produced the
    indexed text, so a deliberate extraction-config change marks the document stale without
    any change to the file itself. Empty for documents indexed before the field existed.
    """

    stat: FileStat
    extract_sig: str = ""
    ocr_used: bool = False


class TextPayload(BaseModel):
    """Already-textual content (e.g. an email body or a chat window).

    Bypasses the extraction engines entirely.
    """

    kind: Literal["text"] = "text"
    text: str


class BlobPayload(BaseModel):
    """Binary document content that must pass through an extraction engine."""

    kind: Literal["blob"] = "blob"
    path: str | None = None  # local path, if available
    data: bytes | None = None  # or inline bytes


Payload = TextPayload | BlobPayload


def payload_bytes(payload: object) -> bytes:
    """Raw bytes for a payload: inline ``data`` if present, else read its ``path`` (else empty)."""
    data = getattr(payload, "data", None)
    if isinstance(data, bytes):
        return data
    path = getattr(payload, "path", None)
    if isinstance(path, str):
        return Path(path).read_bytes()
    return b""


class SourceItem(BaseModel):
    """One logical artifact emitted by a source (an email, chat window, file, or meeting note
    or transcript)."""

    source: str  # configured source instance name
    type: str  # connector type ("notmuch", "wacli", "files", "granola", ...)
    native_id: str  # stable id within the source
    item_kind: Literal["email", "chat_window", "file", "note", "transcript"]
    title: str | None = None
    path: str | None = None
    # A web link to the original, for remote sources whose artifacts have no local path
    # (e.g. a Granola note). Stored with each chunk so a search hit carries it.
    url: str | None = None
    mime_type: str | None = None
    # --full fingerprint for mutable sources (TreeSource). Files: byte size + epoch mtime. Remote
    # stores without a size (Granola) leave size unset and put the last-update time in mtime.
    size: int | None = None
    mtime: float | None = None
    ts: datetime
    actors: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    payload: Payload
    extra: dict[str, Any] = Field(default_factory=dict)


class Block(BaseModel):
    """One structural element, in reading order.

    The type vocabulary is the full engine contract; adapters currently emit a
    subset (heading/paragraph/list/table/code), and chunkers branch only on
    heading/table — the rest flows through as text.
    """

    type: Literal[
        "heading",
        "paragraph",
        "list",
        "list_item",
        "table",
        "caption",
        "figure",
        "code",
        "page_break",
        "header",
        "footer",
    ]
    text: str = ""
    level: int | None = None  # heading level
    page: int | None = None


class EngineRef(BaseModel):
    name: str
    version: str


class DocMeta(BaseModel):
    """Engine-reported document metadata (part of the cached extraction contract).

    ``languages`` feeds the index's ``lang`` field; ``ocr_used`` marks documents for
    the reparse selector. ``title`` is the engine-normalized document title (e.g.
    tika's dc:title), kept with the cached extraction for downstream consumers.
    """

    title: str | None = None
    languages: list[str] = Field(default_factory=list)
    ocr_used: bool = False


class ExtractionResult(BaseModel):
    """Normalized, engine-agnostic extraction output.

    Rich engines populate ``blocks`` (and tables) faithfully; flat engines
    degrade to a simple paragraph/page stream. Downstream chunking consumes this
    structure, never the engine's native output.
    """

    engine: EngineRef
    # The producing engine's output-affecting settings (its ``fingerprint``) at extraction
    # time. Persisted with cached results so a cache hit still reports what actually
    # produced it; None on results cached before the field existed.
    engine_fingerprint: str | None = None
    blocks: list[Block] = Field(default_factory=list)
    markdown: str = ""
    metadata: DocMeta = Field(default_factory=DocMeta)

    @classmethod
    def from_text(cls, text: str, *, engine: EngineRef | None = None) -> ExtractionResult:
        """Wrap already-textual content as a single-stream result."""
        eng = engine or EngineRef(name="passthrough", version="1")
        return cls(engine=eng, blocks=[Block(type="paragraph", text=text)], markdown=text)


class Chunk(BaseModel):
    parent_id: str  # the artifact this chunk belongs to
    seq: int
    text: str
    heading_path: list[str] = Field(default_factory=list)  # carried structural context
    meta: dict[str, Any] = Field(default_factory=dict)  # chunk-type extras (msg_ids, sheet, ts)


class IndexDocument(BaseModel):
    """The record actually stored in the search index."""

    id: str  # deterministic: hash(source, native_id, seq)
    source: str
    item_kind: str
    parent_id: str
    # Raw source handle for follow-up: email Message-ID, file path, chat JID, or "<msgid>#<part>"
    # for an attachment. Lets a search result be acted on (open the file, fetch the mail/message).
    native_id: str = ""
    title: str | None = None
    body: str = ""  # searchable + auto-embedded
    ts: int = 0  # epoch seconds, sortable
    actors: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    path: str | None = None
    url: str | None = None  # web link to the original (remote sources); stored, not filterable
    mime: str | None = None
    lang: list[str] = Field(default_factory=list)
    msg_ids: list[str] | None = None  # e.g. expand a chat window back to messages
    # Change fingerprint of a mutable source's artifact (0 for append-only sources). Stored, not
    # filterable; `--full` reads it back as the indexed manifest and diffs it against the live
    # source to find edited/new/removed artifacts. Remote stores leave size 0 and use mtime alone.
    size: int = 0
    mtime: float = 0.0
    # Extraction provenance: "<engine>:<engine fingerprint>" of the engine that produced the text,
    # plus whether OCR ran. Stored, not filterable; `--full` compares extract_sig against the
    # current configuration to re-parse documents whose extraction settings changed, and
    # `fundus reparse --ocr-only` selects on ocr_used.
    extract_sig: str = ""
    ocr_used: bool = False
    # Fan-out only: a vector Fundus computed for this doc. Not a stored field — the sink lifts it
    # into Meili's `_vectors` on upsert and drops it from the document body.
    vector: list[float] | None = None
