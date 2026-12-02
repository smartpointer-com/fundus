"""Hybrid search parameters and grouping search hits back to their parents."""

from __future__ import annotations

from typing import Any

from fundus.embed.config import DEFAULT_EMBEDDER

# What a search result needs from a stored document. The rest — change fingerprints,
# extraction provenance, languages — is index bookkeeping, and every byte of a result
# lands in a consumer's context window.
RESULT_FIELDS = [
    "id",
    "parent_id",
    "source",
    "item_kind",
    "native_id",
    "title",
    "body",
    "ts",
    "actors",
    "tags",
    "path",
    "url",
    "mime",
    "msg_ids",
]


# The keyword/semantic blend when the caller doesn't choose one. Hybrid ranking compares a
# keyword score with a vector-similarity score; for a one- or two-word query (a name, a
# term) an exact match's keyword score is modest while loosely related text scores well on
# meaning, so at an even blend the document that actually contains the word can drop out
# of the first page. Short queries therefore lean toward keywords; longer, descriptive ones
# keep the even blend, where meaning carries the recall.
DEFAULT_SEMANTIC_RATIO = 0.5
SHORT_QUERY_SEMANTIC_RATIO = 0.3
SHORT_QUERY_MAX_WORDS = 2


def default_semantic_ratio(query: str) -> float:
    """The blend for ``query`` when none is given: keyword-leaning for a short query."""
    short = len(query.split()) <= SHORT_QUERY_MAX_WORDS
    return SHORT_QUERY_SEMANTIC_RATIO if short else DEFAULT_SEMANTIC_RATIO


def hybrid_search_params(
    *,
    semantic_ratio: float = DEFAULT_SEMANTIC_RATIO,
    filters: str | None = None,
    limit: int = 20,
    embedder: str = DEFAULT_EMBEDDER,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "limit": limit,
        "hybrid": {"semanticRatio": semantic_ratio, "embedder": embedder},
        "attributesToRetrieve": RESULT_FIELDS,
        "showRankingScore": True,  # surface a 0..1 relevance score per hit
        "attributesToCrop": ["body"],  # a snippet around the match instead of the whole chunk
        "cropLength": 40,
        "cropMarker": "…",
    }
    if filters:
        params["filter"] = filters
    return params


def _chunk(hit: dict[str, Any]) -> dict[str, Any]:
    """The part of a hit that differs between chunks of one artifact: its text, its time,
    and the messages it spans. Everything else is the same for every chunk and lives on
    the group, once."""
    chunk: dict[str, Any] = {"body": hit.get("body") or ""}
    if hit.get("ts") is not None:
        chunk["ts"] = hit["ts"]
    if hit.get("msg_ids"):
        chunk["msg_ids"] = hit["msg_ids"]
    return chunk


def group_by_parent(hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse ranked chunk hits to parent artifacts, preserving rank order.

    Each group carries the fields needed to act on a result: a ``ref`` follow-up handle
    (native id / path), timestamp, source/kind, score, and a matched-text ``snippet``; its
    ``chunks`` carry the full matched text. Empty fields are left out.
    """
    grouped: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for hit in hits:
        pid = hit.get("parent_id") or hit.get("id", "")
        if pid not in grouped:
            grouped[pid] = {
                "parent_id": pid,
                "source": hit.get("source"),
                "item_kind": hit.get("item_kind"),
                "title": hit.get("title"),
                "ref": hit.get("native_id") or hit.get("path"),
                "path": hit.get("path"),
                "url": hit.get("url"),
                "ts": hit.get("ts"),
                "actors": hit.get("actors"),
                "tags": hit.get("tags"),
                "mime": hit.get("mime"),
                "score": hit.get("_rankingScore"),
                "snippet": (hit.get("_formatted") or {}).get("body")
                or (hit.get("body") or "")[:240],
                "chunks": [],
            }
            order.append(pid)
        group = grouped[pid]
        group["chunks"].append(_chunk(hit))
        score = hit.get("_rankingScore")
        if score is not None and (group["score"] is None or score > group["score"]):
            group["score"] = score
    return [{k: v for k, v in grouped[p].items() if v not in (None, [])} for p in order]
