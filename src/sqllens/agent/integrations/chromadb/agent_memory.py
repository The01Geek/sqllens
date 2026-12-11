"""
Local vector database implementation of AgentMemory.

This implementation uses ChromaDB for local vector storage of tool usage patterns.
"""

import json
import hashlib
import logging
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence
import asyncio
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger(__name__)

try:
    import chromadb
    from chromadb.config import Settings
    from chromadb.utils import embedding_functions

    try:
        from chromadb.errors import NotFoundError
    except ImportError:
        # Fallback for older ChromaDB versions that don't have chromadb.errors
        class NotFoundError(Exception):
            """Fallback NotFoundError for older ChromaDB versions."""

            pass

    CHROMADB_AVAILABLE = True
except ImportError:
    CHROMADB_AVAILABLE = False

from sqllens.agent.capabilities.agent_memory import (
    AgentMemory,
    TextMemory,
    TextMemorySearchResult,
    ToolMemory,
    ToolMemorySearchResult,
)
from sqllens.agent.core.tool import ToolContext
from sqllens._memory_consistency import collection_state
from sqllens._memory_groups import and_filters, group_metadata, scope_filter


class ChromaAgentMemory(AgentMemory):
    """ChromaDB-based implementation of AgentMemory.

    This implementation uses ChromaDB's PersistentClient to store agent memories
    on disk, ensuring they persist across application restarts.

    Key Features:
    - Persistent storage: All memories are automatically saved to disk
    - Stored configuration: Existing collections are loaded without passing an
      embedding function
    - Flexible embedding: Supports custom embedding functions or uses ChromaDB's
      default embedding function

    Args:
        persist_directory: Directory where ChromaDB will store its data.
                          Defaults to "./chroma_memory". Use an absolute path
                          for production deployments to ensure consistent location
                          across restarts.
        collection_name: Name of the ChromaDB collection to use. Multiple agents
                        can share the same persist_directory with different
                        collection names.
        embedding_function: Optional custom embedding function. If not provided,
                           ChromaDB's DefaultEmbeddingFunction is used, which
                           downloads its model the first time the store embeds
                           text (see the Note below).
        track_usage: Whether retrieval updates stored hit counters and timestamps.
        group_scope: Returns the memory groups the current request may read;
                    searches then return only untagged records and records
                    sharing one of those groups. ``None`` (the default)
                    searches every record. Called on the caller's event loop,
                    before the search moves to the worker thread.

    Example:
        >>> from sqllens.agent.integrations.chromadb import ChromaAgentMemory
        >>> # Basic usage with defaults
        >>> memory = ChromaAgentMemory(
        ...     persist_directory="/app/data/chroma",
        ...     collection_name="my_agent_memory"
        ... )
        >>>
        >>> # With custom embedding function (e.g., for offline use)
        >>> from chromadb.utils import embedding_functions
        >>> ef = embedding_functions.SentenceTransformerEmbeddingFunction()
        >>> memory = ChromaAgentMemory(
        ...     persist_directory="/app/data/chroma",
        ...     embedding_function=ef
        ... )

    Note:
        The default embedding function downloads an ONNX model (~80MB) from
        chroma-onnx-models.s3.amazonaws.com into ~/.cache/chroma/onnx_models the
        first time the store embeds text, unless that directory already holds it.
        For air-gapped or offline environments, pre-download the model or provide
        a custom embedding function.

    Limitation:
        This class does not validate that an existing Chroma collection was created
        with the same embedding function as the one configured for the current
        ``ChromaAgentMemory`` instance. If you reuse a collection (same
        ``persist_directory`` and ``collection_name``) with a different embedding
        function than was originally used, queries may fail or produce incorrect
        similarity results. It is your responsibility to ensure that a given
        collection is always accessed with a consistent embedding function, or to
        implement your own validation around collection creation and reuse.
    """

    def __init__(
        self,
        persist_directory: str = "./chroma_memory",
        collection_name: str = "tool_memories",
        embedding_function=None,
        *,
        track_usage: bool = True,
        group_scope: Optional[Callable[[], Sequence[str]]] = None,
    ):
        if not CHROMADB_AVAILABLE:
            raise ImportError(
                "ChromaDB is required for ChromaAgentMemory. Install with: pip install chromadb"
            )

        self.persist_directory = persist_directory
        self.collection_name = collection_name
        self._write_state = None
        self._client = None
        self._open_error: BaseException | None = None
        self._collection = None
        self._executor = ThreadPoolExecutor(max_workers=2)
        self._embedding_function = embedding_function
        self._track_usage = track_usage
        self._group_scope = group_scope

    def _scope_filter(self) -> Optional[Dict[str, Any]]:
        # Must run before run_in_executor: the executor does not copy context
        # variables, so a scope read on the worker thread sees no request.
        if self._group_scope is None:
            return None
        return scope_filter(self._group_scope())

    @property
    def _collection_state(self):
        # Bind identity after Chroma has initialized the persistence directory.
        self._get_client()
        return self._write_state

    def _get_client(self):
        """Get or create ChromaDB client."""
        if self._client is None:
            try:
                client = chromadb.PersistentClient(
                    path=self.persist_directory,
                    settings=Settings(anonymized_telemetry=False, allow_reset=True),
                )
                self._write_state = collection_state(
                    self.persist_directory, self.collection_name
                )
            except Exception as exc:
                self._open_error = exc
                raise
            self._open_error = None
            self._client = client
        return self._client

    @property
    def open_error(self) -> BaseException | None:
        """The exception from the latest failed store open, or ``None``.

        Reads ``None`` whenever a client is open, so a failed open that finishes
        after a concurrent successful one (two executor threads) cannot leave it set.
        ``query_database`` turns a set value into its memory-unavailable error.
        """
        if self._client is not None:
            return None
        return self._open_error

    def _get_embedding_function(self):
        """Get or create the embedding function.

        If no embedding function was provided during initialization,
        uses ChromaDB's default embedding function.
        """
        if self._embedding_function is None:
            # Use ChromaDB's default embedding function
            # This avoids requiring sentence-transformers as a hard dependency
            self._embedding_function = embedding_functions.DefaultEmbeddingFunction()
        return self._embedding_function

    def _get_collection(self):
        """Get or create ChromaDB collection."""
        if self._collection is None:
            client = self._get_client()
            try:
                # Try to get existing collection first
                # For existing collections, ChromaDB uses the stored embedding function configuration
                self._collection = client.get_collection(name=self.collection_name)
            except NotFoundError:
                # Collection doesn't exist, create it with embedding function
                embedding_func = self._get_embedding_function()
                self._collection = client.create_collection(
                    name=self.collection_name,
                    embedding_function=embedding_func,
                    metadata={"description": "Tool usage memories for learning"},
                )
        return self._collection

    def _create_memory_id(self) -> str:
        """Create a unique ID for a memory."""
        import uuid

        return str(uuid.uuid4())

    async def save_tool_usage(
        self,
        question: str,
        tool_name: str,
        args: Dict[str, Any],
        context: ToolContext,
        success: bool = True,
        metadata: Optional[Dict[str, Any]] = None,
        *,
        groups: Optional[Sequence[str]] = None,
    ) -> None:
        """Save a tool usage pattern, tagged with ``groups`` when given."""

        def _save():
            collection = self._get_collection()

            memory_id = self._create_memory_id()
            timestamp = datetime.now().isoformat()

            # ChromaDB only accepts primitive types in metadata
            # Serialize complex objects to JSON strings
            memory_data = {
                "question": question,
                "tool_name": tool_name,
                "args_json": json.dumps(args),  # Serialize to JSON string
                "timestamp": timestamp,
                "success": success,
                "metadata_json": json.dumps(metadata or {}),  # Serialize metadata too
                **group_metadata(groups),
            }

            # Use question as document text for embedding
            with self._collection_state.writing():
                collection.upsert(
                    ids=[memory_id], documents=[question], metadatas=[memory_data]
                )

        await asyncio.get_event_loop().run_in_executor(self._executor, _save)

    async def search_similar_usage(
        self,
        question: str,
        context: ToolContext,
        *,
        limit: int = 10,
        similarity_threshold: float = 0.7,
        tool_name_filter: Optional[str] = None,
    ) -> List[ToolMemorySearchResult]:
        """Search for similar tool usage patterns."""
        group_filter = self._scope_filter()

        def _search():
            collection = self._get_collection()

            where_filter = and_filters(
                {"success": True},
                {"tool_name": tool_name_filter} if tool_name_filter else None,
                group_filter,
            )

            results = collection.query(
                query_texts=[question], n_results=limit, where=where_filter
            )

            search_results = []
            # Rows that cleared the threshold count as retrieved this turn; their
            # per-memory hit_count / last_hit_date are bumped below so admins can
            # tell high-value pairs from dead weight. Collected here, written in
            # one collection.update() after the loop.
            hit_ids: list[str] = []
            hit_metadatas: list[dict] = []
            now = datetime.now().isoformat()
            if results["ids"] and len(results["ids"][0]) > 0:
                for i, (id_, distance, metadata) in enumerate(
                    zip(
                        results["ids"][0],
                        results["distances"][0],
                        results["metadatas"][0],
                    )
                ):
                    # Convert squared L2 distance to similarity score.
                    # ChromaDB's default 'l2' metric returns squared L2: d = Σ(Ai-Bi)².
                    # For normalized embeddings: d = 2(1 - cos_sim), so cos_sim = 1 - d/2.
                    similarity_score = max(0, 1 - distance / 2)

                    if similarity_score >= similarity_threshold:
                        # Deserialize JSON fields
                        args = json.loads(metadata.get("args_json", "{}"))
                        metadata_dict = json.loads(metadata.get("metadata_json", "{}"))

                        # Use the ChromaDB document ID as the memory ID
                        memory = ToolMemory(
                            memory_id=id_,
                            question=metadata["question"],
                            tool_name=metadata["tool_name"],
                            args=args,
                            timestamp=metadata.get("timestamp"),
                            success=metadata.get("success", True),
                            metadata=metadata_dict,
                        )

                        search_results.append(
                            ToolMemorySearchResult(
                                memory=memory,
                                similarity_score=similarity_score,
                                rank=i + 1,
                            )
                        )

                        # Pass the full existing metadata (copied) with the two
                        # tracking keys overwritten, so the update is correct
                        # whether Chroma merges or replaces per-id metadata.
                        if self._track_usage:
                            bumped = dict(metadata)
                            bumped["hit_count"] = int(metadata.get("hit_count", 0)) + 1
                            bumped["last_hit_date"] = now
                            hit_ids.append(id_)
                            hit_metadatas.append(bumped)

            if hit_ids:
                # Best-effort telemetry: a failure to persist the bumped counts
                # must not fail the user's query (the matched memories were still
                # found and returned). Surface it server-side instead of silently
                # swallowing it.
                try:
                    with self._collection_state.writing():
                        collection.update(ids=hit_ids, metadatas=hit_metadatas)
                except Exception:
                    logger.warning(
                        "failed to update hit_count/last_hit_date for %d memory "
                        "row(s); retrieval succeeded but counts did not advance",
                        len(hit_ids),
                        exc_info=True,
                    )

            return search_results

        return await asyncio.get_event_loop().run_in_executor(self._executor, _search)

    async def open_store(self) -> None:
        """Open the client and collection, creating the collection when absent.

        Reads at most one record, ids only, so the cost does not grow with the
        store. Writes no record and never calls the embedding function, so it
        does not download the embedding model.
        """

        def _open():
            self._get_collection().get(limit=1, include=[])

        await asyncio.get_event_loop().run_in_executor(self._executor, _open)

    async def get_recent_memories(
        self, context: ToolContext, limit: int = 10
    ) -> List[ToolMemory]:
        """Get recently added memories. Returns most recent memories first."""

        def _get_recent():
            collection = self._get_collection()

            # Get all memories and sort by timestamp
            results = collection.get()

            if not results["metadatas"] or not results["ids"]:
                return []

            # Parse and sort by timestamp
            memories_with_time = []
            for i, (doc_id, metadata) in enumerate(
                zip(results["ids"], results["metadatas"])
            ):
                # Skip text memories - they have is_text_memory flag
                if metadata.get("is_text_memory"):
                    continue

                args = json.loads(metadata.get("args_json", "{}"))
                metadata_dict = json.loads(metadata.get("metadata_json", "{}"))

                # Use the ChromaDB document ID as the memory ID
                memory = ToolMemory(
                    memory_id=doc_id,
                    question=metadata["question"],
                    tool_name=metadata["tool_name"],
                    args=args,
                    timestamp=metadata.get("timestamp"),
                    success=metadata.get("success", True),
                    metadata=metadata_dict,
                )
                memories_with_time.append((memory, metadata.get("timestamp", "")))

            # Sort by timestamp descending (most recent first)
            memories_with_time.sort(key=lambda x: x[1], reverse=True)

            # Return only the memory objects, limited to the requested amount
            return [m[0] for m in memories_with_time[:limit]]

        return await asyncio.get_event_loop().run_in_executor(
            self._executor, _get_recent
        )

    async def delete_by_id(self, context: ToolContext, memory_id: str) -> bool:
        """Delete a memory by its ID. Returns True if deleted, False if not found."""

        def _delete():
            collection = self._get_collection()

            # Check if the ID exists
            try:
                results = collection.get(ids=[memory_id])
                if results["ids"] and len(results["ids"]) > 0:
                    with self._collection_state.writing():
                        collection.delete(ids=[memory_id])
                    return True
                return False
            except Exception:
                return False

        return await asyncio.get_event_loop().run_in_executor(self._executor, _delete)

    async def save_text_memory(
        self,
        content: str,
        context: ToolContext,
        *,
        groups: Optional[Sequence[str]] = None,
    ) -> TextMemory:
        """Save a text memory, tagged with ``groups`` when given."""

        def _save():
            collection = self._get_collection()

            memory_id = self._create_memory_id()
            timestamp = datetime.now().isoformat()

            memory_data = {
                "content": content,
                "timestamp": timestamp,
                "is_text_memory": True,
                **group_metadata(groups),
            }

            with self._collection_state.writing():
                collection.upsert(
                    ids=[memory_id], documents=[content], metadatas=[memory_data]
                )

            return TextMemory(memory_id=memory_id, content=content, timestamp=timestamp)

        return await asyncio.get_event_loop().run_in_executor(self._executor, _save)

    async def search_text_memories(
        self,
        query: str,
        context: ToolContext,
        *,
        limit: int = 10,
        similarity_threshold: float = 0.7,
    ) -> List[TextMemorySearchResult]:
        """Search for similar text memories."""
        group_filter = self._scope_filter()

        def _search():
            collection = self._get_collection()

            where_filter = and_filters({"is_text_memory": True}, group_filter)

            results = collection.query(
                query_texts=[query], n_results=limit, where=where_filter
            )

            search_results = []
            if results["ids"] and len(results["ids"][0]) > 0:
                for i, (id_, distance, metadata) in enumerate(
                    zip(
                        results["ids"][0],
                        results["distances"][0],
                        results["metadatas"][0],
                    )
                ):
                    # Squared L2 → cosine similarity (see search_similar_usage)
                    similarity_score = max(0, 1 - distance / 2)

                    if similarity_score >= similarity_threshold:
                        memory = TextMemory(
                            memory_id=id_,
                            content=metadata.get("content", ""),
                            timestamp=metadata.get("timestamp"),
                        )

                        search_results.append(
                            TextMemorySearchResult(
                                memory=memory,
                                similarity_score=similarity_score,
                                rank=i + 1,
                            )
                        )

            return search_results

        return await asyncio.get_event_loop().run_in_executor(self._executor, _search)

    async def get_recent_text_memories(
        self, context: ToolContext, limit: int = 10
    ) -> List[TextMemory]:
        """Get recently added text memories."""

        def _get_recent():
            collection = self._get_collection()

            results = collection.get(where={"is_text_memory": True})

            if not results["metadatas"] or not results["ids"]:
                return []

            memories_with_time = []
            for doc_id, metadata in zip(results["ids"], results["metadatas"]):
                memory = TextMemory(
                    memory_id=doc_id,
                    content=metadata.get("content", ""),
                    timestamp=metadata.get("timestamp"),
                )
                memories_with_time.append((memory, metadata.get("timestamp", "")))

            memories_with_time.sort(key=lambda x: x[1], reverse=True)

            return [m[0] for m in memories_with_time[:limit]]

        return await asyncio.get_event_loop().run_in_executor(
            self._executor, _get_recent
        )

    async def delete_text_memory(self, context: ToolContext, memory_id: str) -> bool:
        """Delete a text memory by its ID."""

        def _delete():
            collection = self._get_collection()

            try:
                results = collection.get(ids=[memory_id])
                if results["ids"] and len(results["ids"]) > 0:
                    with self._collection_state.writing():
                        collection.delete(ids=[memory_id])
                    return True
                return False
            except Exception:
                return False

        return await asyncio.get_event_loop().run_in_executor(self._executor, _delete)

    async def clear_memories(
        self,
        context: ToolContext,
        tool_name: Optional[str] = None,
        before_date: Optional[str] = None,
    ) -> int:
        """Clear stored memories."""

        def _clear():
            collection = self._get_collection()

            # Build where filter
            where_filter = {}
            if tool_name:
                where_filter["tool_name"] = tool_name

            # Get memories to delete
            results = collection.get(where=where_filter if where_filter else None)

            if not results["ids"]:
                return 0

            ids_to_delete = []
            for i, metadata in enumerate(results["metadatas"]):
                if before_date:
                    memory_date = metadata.get("timestamp", "")
                    if memory_date and memory_date < before_date:
                        ids_to_delete.append(results["ids"][i])
                else:
                    ids_to_delete.append(results["ids"][i])

            if ids_to_delete:
                with self._collection_state.writing():
                    collection.delete(ids=ids_to_delete)

            return len(ids_to_delete)

        return await asyncio.get_event_loop().run_in_executor(self._executor, _clear)
