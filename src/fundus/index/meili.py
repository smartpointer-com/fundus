"""Meilisearch implementation of the Sink interface, plus hybrid search."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import suppress
from typing import Any

import meilisearch

from fundus.embed.client import EmbeddingClient
from fundus.embed.config import DEFAULT_EMBEDDER
from fundus.index.base import IndexSettings
from fundus.index.query import default_semantic_ratio, group_by_parent, hybrid_search_params
from fundus.index.settings import build_index_settings
from fundus.models import FileStat, IndexDocument, ManifestEntry


class MeiliSink:
    """Writes index documents to Meilisearch and runs hybrid queries.

    A ``client`` may be injected (for tests); otherwise one is built from ``url``.
    When a ``query_embedder`` is provided, queries are embedded by Fundus (so a
    model-specific instruct prefix can be applied) and passed to Meilisearch as the
    query vector, leaving the keyword query clean.
    """

    def __init__(
        self,
        url: str = "http://127.0.0.1:7700",
        index: str = "corpus",
        api_key: str | None = None,
        embedders: dict[str, Any] | None = None,
        embedder_name: str = DEFAULT_EMBEDDER,
        client: Any | None = None,
        batch_size: int = 1000,
        query_embedder: EmbeddingClient | None = None,
    ) -> None:
        self._client = client if client is not None else meilisearch.Client(url, api_key)
        self._uid = index
        self._embedders = embedders
        self._embedder_name = embedder_name
        self._batch_size = batch_size
        self._query_embedder = query_embedder
        self._fingerprint_page = 10_000  # manifest fetch page size

    @property
    def _index(self) -> Any:
        return self._client.index(self._uid)

    def ensure_schema(self, settings: IndexSettings) -> None:
        with suppress(Exception):  # index may already exist
            self._client.create_index(self._uid, {"primaryKey": "id"})
        self._index.update_settings(build_index_settings(settings, self._embedders))

    def upsert(self, docs: Sequence[IndexDocument]) -> None:
        batch: list[dict[str, Any]] = []
        for doc in docs:
            record = doc.model_dump()
            vector = record.pop("vector", None)
            if vector is not None:
                # Fan-out indexing: hand Meili the pre-computed vector via userProvided embedder.
                record["_vectors"] = {self._embedder_name: vector}
            batch.append(record)
            if len(batch) >= self._batch_size:
                self._index.add_documents(batch, primary_key="id")
                batch = []
        if batch:
            self._index.add_documents(batch, primary_key="id")

    def _indexed_parent_ids(self, source: str) -> set[str]:
        res = self._index.search(
            "", {"filter": f'source = "{source}"', "facets": ["parent_id"], "limit": 0}
        )
        dist = (res.get("facetDistribution") or {}).get("parent_id") or {}
        return set(dist.keys())

    def source_counts(self) -> dict[str, int]:
        """Indexed chunk count per source (facet distribution over ``source``)."""
        res = self._index.search("", {"facets": ["source"], "limit": 0})
        dist = (res.get("facetDistribution") or {}).get("source") or {}
        return {str(k): int(v) for k, v in dist.items()}

    def delete_parents(self, parent_ids: set[str]) -> int:
        """Delete every document under the given parent ids (filter-delete, batched).

        Batched because a `--full` run that re-indexes many files (e.g. one that reparses most of
        a large tree) would otherwise build one enormous `parent_id IN [...]` filter.
        """
        ids = sorted(parent_ids)
        for start in range(0, len(ids), 500):
            quoted = ", ".join(f'"{p}"' for p in ids[start : start + 500])
            self._index.delete_documents(filter=f"parent_id IN [{quoted}]")
        return len(ids)

    def delete_missing(self, source: str, live_parent_ids: set[str]) -> int:
        return self.delete_parents(self._indexed_parent_ids(source) - live_parent_ids)

    def delete_orphans(self, docs: Sequence[IndexDocument]) -> int:
        """Delete the chunks indexed under the parents of ``docs`` whose ids ``docs`` don't carry.

        A re-read artifact overwrites its chunks by id, but one that re-chunks into fewer pieces
        would otherwise leave its old high-seq chunks searchable. Only those surplus chunks are
        deleted: unchanged chunks stay put, so Meili never re-embeds them.
        """
        keep = {doc.id for doc in docs}
        parents = sorted({doc.parent_id for doc in docs})
        orphans: list[str] = []
        for start in range(0, len(parents), 500):
            quoted = ", ".join(f'"{p}"' for p in parents[start : start + 500])
            for rec in self._documents(f"parent_id IN [{quoted}]", ["id"]):
                doc_id = rec.get("id")
                if doc_id is not None and str(doc_id) not in keep:
                    orphans.append(str(doc_id))
        if orphans:
            self._index.delete_documents(ids=orphans)
        return len(orphans)

    def _documents(self, filter_expr: str, fields: list[str]) -> list[dict[str, Any]]:
        """Every document matching a filter (selected fields only), fetched page by page."""
        out: list[dict[str, Any]] = []
        offset, limit = 0, self._fingerprint_page
        while True:
            res = self._index.get_documents(
                {"filter": filter_expr, "fields": fields, "limit": limit, "offset": offset}
            )
            rows = list(res.results)
            out.extend(row if isinstance(row, dict) else dict(row) for row in rows)
            if len(rows) < limit:
                return out
            offset += limit

    def indexed_manifest(self, source: str) -> dict[str, ManifestEntry]:
        """The indexed manifest for a source: ``native_id -> (stat, extract_sig, ocr_used)``.

        One row per artifact is enough (all its chunks share the manifest fields), so we
        dedupe by ``native_id``. A row counts when it carries a fingerprint: a size (files) or,
        for remote stores that report no size, an update time in ``mtime``. Documents
        predating the fingerprint fields (both 0) are omitted, so they read as "not indexed"
        and get re-indexed once — self-healing. Documents predating extract_sig/ocr_used read
        back as ""/False (never sig-stale).
        """
        fields = ["native_id", "size", "mtime", "extract_sig", "ocr_used"]
        out: dict[str, ManifestEntry] = {}
        for rec in self._documents(f'source = "{source}"', fields):
            nid, size = rec.get("native_id"), rec.get("size")
            size = size if isinstance(size, int) else 0
            mtime = float(rec.get("mtime") or 0.0)
            if nid and (size > 0 or mtime > 0):
                out[str(nid)] = ManifestEntry(
                    FileStat(size, mtime),
                    str(rec.get("extract_sig") or ""),
                    bool(rec.get("ocr_used") or False),
                )
        return out

    def search(
        self,
        query: str,
        *,
        semantic_ratio: float | None = None,
        filters: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Hybrid search grouped by artifact. ``semantic_ratio`` None picks the blend from the
        query's length (see ``default_semantic_ratio``)."""
        if semantic_ratio is None:
            semantic_ratio = default_semantic_ratio(query)
        params = hybrid_search_params(
            semantic_ratio=semantic_ratio,
            filters=filters,
            limit=limit,
            embedder=self._embedder_name,
        )
        if semantic_ratio > 0 and self._query_embedder is not None:
            params["vector"] = self._query_embedder.embed_query(query)
        res = self._index.search(query, params)
        return group_by_parent(res.get("hits", []))
