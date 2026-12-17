# SPDX-FileCopyrightText: 2026 Daniel Radman
# SPDX-License-Identifier: Apache-2.0

"""Memory-administration operations backing the curation MCP tools.

These build the wire contract for ``list_memories`` / ``get_memory`` /
``delete_memory`` / ``clear_memories`` / ``add_memories`` / ``update_memory_groups``
/ ``export_memories`` / ``get_memory_stats``. They sit on top of
:class:`~sqllens.memory.store.MemoryStore` (which owns the only seam into the
vendored Chroma engine) and reshape its raw
:class:`~sqllens.memory.store.MemoryRecord` rows into the JSON shapes the admin
panel consumes.

Single-tenant note: SQL Lens serves one database per running instance, so the
``data_source_id`` the caller passes is advisory — it is not used to partition
storage. The tools accept it to keep the wire contract stable with a
multi-tenant client (Option A in issue #181).

:func:`export_memories` (JSON) emits the
``{"sql_pairs": [...], "schema_docs": [...]}`` shape :func:`add_memories`
accepts. Split larger exports into batches within the per-block item cap.
"""

from __future__ import annotations

import base64
import heapq
import json
import logging
from collections import Counter
from collections.abc import Collection
from datetime import datetime, timedelta
from typing import Any, Literal, get_args

from pydantic import ValidationError

from sqllens._errors import validation_error_lines
from sqllens._memory_groups import is_tagged, record_groups, wire_groups
from sqllens.memory.exporter import csv_groups_dropped_warning
from sqllens.memory.importer import import_bundle
from sqllens.memory.io import serialize_csv
from sqllens.memory.schema import (
    MAX_BUNDLE_ITEMS,
    QUESTION_MAX,
    MemoryBundle,
    SchemaDoc,
    SqlPair,
    SqlPairsBlock,
    UnknownMemoryGroupsError,
)
from sqllens.memory.store import MemoryRecord, MemoryStore

logger = logging.getLogger("sqllens.memory")

MemoryType = Literal["tool_usage", "text"]

# How many leading embedding floats list_memories returns when a preview is
# requested — enough to eyeball, small enough to keep the payload light.
_EMBEDDING_PREVIEW_LEN = 8

# Stats window for "recent hits".
_RECENT_HITS_DAYS = 30
# How many top-hit memories get_memory_stats returns.
_TOP_HIT_LIMIT = 10
MAX_LIST_LIMIT = 1000
MAX_CURSOR_LENGTH = 4096


class MemoryInputError(ValueError):
    """A bounded, client-safe memory input error."""


class MemoryNotFoundError(LookupError):
    """A get/delete targeted a ``memory_id`` that does not exist in the store."""


class MemoryGroupsUpdateError(ValueError):
    """An ``update_memory_groups`` call was refused before anything was written."""

    def __init__(self, reason: str) -> None:
        super().__init__(
            f"Memory groups update refused: {reason} No memory's groups were changed."
        )


class MemoryGroupsVerifyError(RuntimeError):
    """Memories whose groups did not read back as written, or were missing at read-back."""

    def __init__(self, memory_ids: list[str]) -> None:
        self.memory_ids = memory_ids
        super().__init__(
            "Memory groups update could not be verified: these memories were missing or "
            "did not read back with the groups written: " + ", ".join(memory_ids)
            + ". Other listed memories may have been changed."
        )


MAX_GROUPS_UPDATE_IDS = 1000


def _classify(metadata: dict[str, Any]) -> MemoryType:
    """A row is a text memory iff it carries the ``is_text_memory`` discriminator."""
    return "text" if metadata.get("is_text_memory") else "tool_usage"


def _record_to_wire(
    record: MemoryRecord, *, include_embedding_preview: bool, include_full_embedding: bool
) -> dict[str, Any]:
    """Reshape one raw row into the admin wire dict.

    Tool memories surface question / sql / hit tracking / provenance; text
    memories surface content. Embedding fields are added only when requested.
    """
    metadata = record.metadata
    memory_type = _classify(metadata)
    wire: dict[str, Any] = {
        "memory_id": record.memory_id,
        "memory_type": memory_type,
        "timestamp": metadata.get("timestamp"),
        # None, not [], so a corrupt tagged record is not shown as untagged.
        "groups": wire_groups(metadata),
    }

    if memory_type == "text":
        wire["content"] = metadata.get("content", "")
    else:
        wire["question"] = metadata.get("question", "")
        # ``args_json`` / ``metadata_json`` are JSON strings (Chroma only stores
        # primitives). A corrupt value is tolerated — surface what we can rather
        # than dropping the whole row from an admin listing.
        try:
            args = json.loads(metadata.get("args_json", "{}"))
        except (TypeError, ValueError) as exc:
            logger.debug(
                "memory %s has unparseable args_json; surfacing sql as null: %s",
                record.memory_id,
                exc,
            )
            args = {}
        try:
            inner = json.loads(metadata.get("metadata_json", "{}"))
        except (TypeError, ValueError) as exc:
            logger.debug(
                "memory %s has unparseable metadata_json; provenance null: %s",
                record.memory_id,
                exc,
            )
            inner = {}
        wire["tool_name"] = metadata.get("tool_name")
        wire["sql"] = args.get("sql") if isinstance(args, dict) else None
        wire["hit_count"] = int(metadata.get("hit_count", 0) or 0)
        wire["last_hit_date"] = metadata.get("last_hit_date")
        # Provenance: ``source`` distinguishes imported ("import") from
        # agent-learned (absent) pairs; ``similar_with`` / ``similarity`` are
        # passed through if a writer recorded them (none does today, so they are
        # typically absent — surfaced as null rather than fabricated).
        if isinstance(inner, dict):
            wire["source"] = inner.get("source")
            wire["similar_with"] = inner.get("similar_with")
            wire["similarity"] = inner.get("similarity")
        else:
            wire["source"] = None
            wire["similar_with"] = None
            wire["similarity"] = None

    if record.embedding is not None and (
        include_embedding_preview or include_full_embedding
    ):
        wire["embedding_dim"] = len(record.embedding)
        if include_full_embedding:
            wire["embedding"] = record.embedding
        else:
            wire["embedding_preview"] = record.embedding[:_EMBEDDING_PREVIEW_LEN]

    return wire


def _sort_key(record: MemoryRecord) -> tuple[str, str]:
    """The listing position: timestamp as text (missing is ``""``), then id."""
    timestamp = record.metadata.get("timestamp")
    return ("" if timestamp is None else str(timestamp), record.memory_id)


def _encode_cursor(memory_type: MemoryType | None, position: tuple[str, str]) -> str:
    payload = json.dumps([memory_type, *position], separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("ascii")).decode("ascii")


def _decode_cursor(cursor: str, memory_type: MemoryType | None) -> tuple[str, str]:
    """Return the position in ``cursor``, or raise :class:`MemoryInputError`.

    Refuses text over :data:`MAX_CURSOR_LENGTH`, text that :func:`_encode_cursor`
    could not have produced, and a cursor recorded for another ``memory_type``
    selection.
    """
    invalid = MemoryInputError(
        "cursor is invalid: send a next_cursor value exactly as list_memories returned it, "
        "or omit cursor to start from the newest memory."
    )
    if not isinstance(cursor, str) or len(cursor) > MAX_CURSOR_LENGTH:
        raise invalid
    try:
        decoded = json.loads(base64.urlsafe_b64decode(cursor))
    # RecursionError: deeply nested JSON within the length limit can still raise it.
    except (ValueError, RecursionError):
        raise invalid from None
    if not isinstance(decoded, list) or len(decoded) != 3:
        raise invalid
    issued_for, timestamp, memory_id = decoded
    if (
        issued_for not in (None, *get_args(MemoryType))
        or not isinstance(timestamp, str)
        or not isinstance(memory_id, str)
        or _encode_cursor(issued_for, (timestamp, memory_id)) != cursor
    ):
        raise invalid
    if issued_for != memory_type:
        raise MemoryInputError(
            f"cursor does not match memory_type: it was issued for {issued_for or 'all types'}, "
            f"but this call selects {memory_type or 'all types'}. Send the memory_type the "
            "listing started with, or omit cursor to start from the newest memory."
        )
    return timestamp, memory_id


def list_memories(
    store: MemoryStore,
    *,
    memory_type: MemoryType | None = None,
    limit: int = 1000,
    include_embedding_preview: bool = False,
    cursor: str | None = None,
) -> dict[str, Any]:
    """List stored memories, newest first, optionally filtered by type.

    Rows are ordered by timestamp text, then ``memory_id``, both descending.
    ``cursor`` (a previous result's ``next_cursor``) starts after that result's
    last row. ``next_cursor`` is present only when ``limit`` is above 0 and
    matching rows sort after the last one returned.

    ``total`` is the count of all rows matching ``memory_type`` (not just the
    returned slice or those after ``cursor``) so the panel can show how many
    exist beyond ``limit``.
    Concurrent SQL Lens writes cause MemoryChangedError; no partial result is
    returned. The store iterator must be exhausted before publishing this result.
    """
    if not isinstance(limit, int) or not 0 <= limit <= MAX_LIST_LIMIT:
        raise MemoryInputError(f"limit must be between 0 and {MAX_LIST_LIMIT}")
    position = None if cursor is None else _decode_cursor(cursor, memory_type)
    total = 0
    remaining = 0

    def matching_records():
        nonlocal total, remaining
        for record in store.iter_records(include_embeddings=include_embedding_preview):
            if memory_type is not None and _classify(record.metadata) != memory_type:
                continue
            total += 1
            if position is None or _sort_key(record) < position:
                remaining += 1
                yield record

    records = matching_records()
    if limit:
        sliced = heapq.nlargest(limit, records, key=_sort_key)
    else:
        # nlargest(0, ...) does not consume its input, but total still counts
        # the complete filtered scan when no rows are requested.
        for _ in records:
            pass
        sliced = []
    memories = [
        _record_to_wire(
            r,
            include_embedding_preview=include_embedding_preview,
            include_full_embedding=False,
        )
        for r in sliced
    ]
    result: dict[str, Any] = {"memories": memories, "total": total}
    if sliced and remaining > len(sliced):
        result["next_cursor"] = _encode_cursor(memory_type, _sort_key(sliced[-1]))
    return result


def get_memory(store: MemoryStore, memory_id: str) -> dict[str, Any]:
    """Fetch one memory (with its full embedding). Raises if absent."""
    record = store.get_one(memory_id, include_embedding=True)
    if record is None:
        raise MemoryNotFoundError(memory_id)
    return _record_to_wire(
        record, include_embedding_preview=False, include_full_embedding=True
    )


def delete_memory(store: MemoryStore, memory_id: str) -> dict[str, Any]:
    """Delete one memory by id. Raises :class:`MemoryNotFoundError` if absent."""
    deleted = store.delete_ids([memory_id])
    if deleted == 0:
        raise MemoryNotFoundError(memory_id)
    return {"deleted": True}


def clear_memories(
    store: MemoryStore, *, memory_type: MemoryType | None = None
) -> dict[str, Any]:
    """Delete all memories (optionally just one type). Returns the deleted count."""
    if memory_type is None:
        # Full wipe: delete by every id the collection reports, so rows with
        # missing/corrupt metadata (which get_all skips) are removed too — a
        # "clear all" that left corrupt rows behind would be a silent partial.
        return {"deleted_count": store.clear()}
    records = [r for r in store.get_all() if _classify(r.metadata) == memory_type]
    deleted = store.delete_ids([r.memory_id for r in records])
    return {"deleted_count": deleted}


async def add_memories(
    store: MemoryStore,
    *,
    sql_pairs: list[dict[str, Any]] | None = None,
    schema_docs: list[dict[str, Any]] | None = None,
    known_groups: Collection[str] = frozenset(),
) -> dict[str, Any]:
    """Bulk-add curated SQL pairs and schema docs with server-side dedup.

    Per-item validation failures are collected into ``errors`` (with the
    original input index) rather than aborting the batch. Valid items go
    through :func:`import_bundle`, which merges duplicates (against the store
    and within the batch) and raises
    :class:`~sqllens.memory.schema.UnknownMemoryGroupsError`, writing nothing,
    when an item names a group outside ``known_groups``.

    Returns ``{saved_count, updated_count, duplicate_count, skipped_count,
    errors}``. The caller is responsible for treating a non-empty ``errors``
    list as a tool failure (partial failure is failure — see the server wiring).
    """
    for name, items in (("sql_pairs", sql_pairs), ("schema_docs", schema_docs)):
        if items is not None and len(items) > MAX_BUNDLE_ITEMS:
            raise MemoryInputError(f"{name} exceeds the {MAX_BUNDLE_ITEMS}-item cap")
    # Refuse unknown groups on every item, an item that fails validation
    # included, before anything is written.
    raw_groups = {
        group
        for raw in (*(sql_pairs or []), *(schema_docs or []))
        if isinstance(raw, dict) and isinstance(raw.get("groups"), list)
        for group in raw["groups"]
        if isinstance(group, str)
    }
    unknown = sorted(raw_groups.difference(known_groups))
    if unknown:
        raise UnknownMemoryGroupsError(unknown)
    errors: list[dict[str, Any]] = []

    def validation_message(exc: Exception) -> str:
        if isinstance(exc, ValidationError):
            return "; ".join(validation_error_lines(exc, with_type=False))
        if isinstance(exc, TypeError):
            return "Memory item must be an object with the required fields."
        logger.exception("memory item validation failed")
        return "Could not validate memory item; check the server logs."

    valid_pairs: list[SqlPair] = []
    pair_orig_index: list[int] = []
    for index, raw in enumerate(sql_pairs or []):
        try:
            valid_pairs.append(SqlPair(**raw))
            pair_orig_index.append(index)
        except Exception as exc:
            # raw may not be a dict (a client could send a bare string); guard
            # the question lookup so a malformed item is a clean per-row error
            # rather than an AttributeError that fails the whole batch.
            question = raw.get("question") if isinstance(raw, dict) else None
            if not isinstance(question, str) or len(question) > QUESTION_MAX:
                question = None
            errors.append(
                {"index": index, "question": question, "error": validation_message(exc)}
            )

    valid_docs: list[SchemaDoc] = []
    doc_orig_index: list[int] = []
    for index, raw in enumerate(schema_docs or []):
        try:
            valid_docs.append(SchemaDoc(**raw))
            doc_orig_index.append(index)
        except Exception as exc:
            errors.append(
                {"index": index, "question": None, "error": validation_message(exc)}
            )

    bundle = MemoryBundle(
        sql_pairs=SqlPairsBlock(pairs=valid_pairs) if valid_pairs else None,
        schema_docs=valid_docs or None,
    )
    report = await import_bundle(store, bundle, known_groups=known_groups)

    # import_bundle indexes errors within the section list it received; map
    # those back to the caller's original input indices.
    for err in report.errors:
        if err.kind == "sql_pair" and err.index < len(pair_orig_index):
            orig = pair_orig_index[err.index]
            question = valid_pairs[err.index].question
        elif err.kind == "schema_doc" and err.index < len(doc_orig_index):
            orig = doc_orig_index[err.index]
            question = None
        else:
            orig = err.index
            question = None
        errors.append({"index": orig, "question": question, "error": err.message})

    return {
        "saved_count": report.saved,
        "updated_count": report.updated,
        "duplicate_count": report.skipped_duplicate,
        "skipped_count": 0,
        "errors": errors,
    }


def update_memory_groups(
    store: MemoryStore,
    *,
    memory_ids: list[str],
    add: list[str],
    remove: list[str],
    clear: bool,
    known_groups: Collection[str],
) -> dict[str, Any]:
    """Change the groups of the listed memories; returns ``{"memories": [{memory_id, groups}]}``.

    Clears (if ``clear``), then removes each ``remove`` name, then adds each ``add``
    name, starting from the groups stored when :meth:`MemoryStore.update_groups`
    runs. Only ``add`` names are checked against ``known_groups``. Raises
    :class:`MemoryGroupsUpdateError` (nothing written) on invalid input,
    the store's missing/unreadable errors (nothing written), and
    :class:`MemoryGroupsVerifyError` when a memory does not read back as written.
    """
    if not memory_ids:
        raise MemoryGroupsUpdateError("memory_ids is empty.")
    if len(memory_ids) > MAX_GROUPS_UPDATE_IDS:
        raise MemoryGroupsUpdateError(
            f"memory_ids lists {len(memory_ids)} ids; at most {MAX_GROUPS_UPDATE_IDS} are allowed."
        )
    repeated = sorted(i for i, n in Counter(memory_ids).items() if n > 1)
    if repeated:
        raise MemoryGroupsUpdateError("memory_ids repeats id(s): " + ", ".join(repeated) + ".")
    if not add and not remove and not clear:
        raise MemoryGroupsUpdateError("add and remove are empty and clear is false.")
    both = sorted(set(add) & set(remove))
    if both:
        raise MemoryGroupsUpdateError(
            "these names are in both add and remove: " + ", ".join(repr(g) for g in both) + "."
        )
    unknown = sorted(set(add).difference(known_groups))
    if unknown:
        raise MemoryGroupsUpdateError(
            "no rule set's memory_groups lists these names to add: "
            + ", ".join(repr(g) for g in unknown) + "."
        )
    result = store.update_groups(memory_ids, clear=clear, remove=remove, add=add)
    if result.mismatched:
        raise MemoryGroupsVerifyError(result.mismatched)
    return {
        "memories": [
            {"memory_id": memory_id, "groups": result.groups[memory_id]}
            for memory_id in memory_ids
        ]
    }


def export_memories(store: MemoryStore, fmt: Literal["json", "csv"]) -> dict[str, Any]:
    """Serialize the store to a JSON or CSV blob.

    JSON emits ``{"sql_pairs": [{question, sql, groups?}], "schema_docs":
    [{content, groups?}]}`` — the argument shape ``add_memories`` accepts,
    subject to its per-block item cap. It is not the ``import_memory`` /
    ``import-memory`` bundle shape (``sql_pairs`` there is a ``{pairs}`` block),
    so feed it to ``add_memories``, not to the bundle parser. Split larger
    exports into batches before adding. CSV carries SQL pairs only (a
    ``question,sql`` sheet); schema docs are reported as a warning since they
    are not representable.

    Returns ``{format, data, warnings, lossy}``. ``iter_all`` raises
    :class:`~sqllens.memory.store.MemoryCorruptionError` on a wholesale-corrupt
    store so a destroyed backup never serializes as an empty success. ``lossy``
    is True when data that EXISTS in the store was dropped from this export
    (unrepresentable rows, or schema docs absent from a CSV) — the caller raises
    on that. A merely-empty store is not lossy (nothing existed to lose): it
    returns ``lossy=False`` with an explanatory warning, matching the non-fatal
    behaviour of the CLI ``export_bundle``. CSV formula-prefix additions also
    return a non-fatal warning; ``lossy`` still refers to dropped records.
    """
    bundle = store.iter_all()
    pairs = list(bundle.sql_pairs.pairs) if bundle.sql_pairs else []
    docs = list(bundle.schema_docs) if bundle.schema_docs else []

    warnings: list[str] = []
    lossy = False
    if store.last_skipped_rows:
        lossy = True
        warnings.append(
            f"{store.last_skipped_rows} stored row(s) were unrepresentable and "
            "are NOT in this export."
        )
    if not pairs and not docs:
        warnings.append("the memory store is empty — the export contains no data.")

    if fmt == "csv":
        if docs:
            lossy = True
            warnings.append(
                f"CSV carries SQL pairs only — {len(docs)} schema doc(s) are NOT "
                "in this export. Use format='json' for a lossless backup."
            )
        dropped = csv_groups_dropped_warning(bundle, "format='json'")
        if dropped:
            lossy = True
            warnings.append(dropped)
        data = serialize_csv(bundle, warnings=warnings)
    else:
        data = json.dumps(
            {
                "sql_pairs": [p.model_dump(exclude_none=True) for p in pairs],
                "schema_docs": [
                    d.model_dump(exclude_none=True, exclude={"training_type"}) for d in docs
                ],
            },
            indent=2,
            ensure_ascii=False,
        )

    return {"format": fmt, "data": data, "warnings": warnings, "lossy": lossy}


def get_memory_stats(
    store: MemoryStore, *, known_groups: Collection[str] | None = None
) -> dict[str, Any]:
    """Aggregate counts, recent-hit volume, and the top-hit memories.

    ``unretrievable_count`` is the number of tagged records none of whose groups
    is in ``known_groups`` (the loaded rule sets' groups); ``None`` (no rule-set
    file, so every record is retrievable) makes it 0. ``configured_groups`` is
    ``known_groups`` sorted (``[]`` for ``None``); ``rule_sets_configured`` is
    whether ``known_groups`` is not ``None``.
    """
    records = store.get_all()
    tool_usage_count = 0
    text_count = 0
    total_hits_last_30d = 0
    unretrievable_count = 0
    if known_groups is not None:
        for record in records:
            groups = record_groups(record.metadata)
            if is_tagged(record.metadata) and not any(group in known_groups for group in groups):
                unretrievable_count += 1
    # last_hit_date is stored as a naive-local datetime.now().isoformat() (see
    # ChromaAgentMemory.search_similar_usage), so the cutoff must use the same
    # naive-local format for the lexical ISO-8601 comparison below to be valid.
    cutoff = (datetime.now() - timedelta(days=_RECENT_HITS_DAYS)).isoformat()

    hit_records: list[tuple[int, MemoryRecord]] = []
    for record in records:
        if _classify(record.metadata) == "text":
            text_count += 1
            continue
        tool_usage_count += 1
        hits = int(record.metadata.get("hit_count", 0) or 0)
        if hits:
            hit_records.append((hits, record))
            last_hit = record.metadata.get("last_hit_date")
            if last_hit and last_hit >= cutoff:
                total_hits_last_30d += hits

    hit_records.sort(key=lambda hr: hr[0], reverse=True)
    top_hit_memories = [
        {
            "memory_id": record.memory_id,
            "question": record.metadata.get("question", ""),
            "hit_count": hits,
            "last_hit_date": record.metadata.get("last_hit_date"),
        }
        for hits, record in hit_records[:_TOP_HIT_LIMIT]
    ]

    return {
        "tool_usage_count": tool_usage_count,
        "text_count": text_count,
        "total_hits_last_30d": total_hits_last_30d,
        "unretrievable_count": unretrievable_count,
        "configured_groups": sorted(known_groups or ()),
        "rule_sets_configured": known_groups is not None,
        "top_hit_memories": top_hit_memories,
    }
