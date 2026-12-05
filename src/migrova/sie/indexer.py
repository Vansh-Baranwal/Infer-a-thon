"""
AST-aware codebase indexer.

Chunks a 50,000+ LOC Python/SQL repository into semantically meaningful pieces,
computes SIE dense + sparse embeddings, and stores them in a Qdrant collection
(or in-memory FAISS if Qdrant is unavailable).
"""

from __future__ import annotations

import ast
import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from ..config import get_settings
from .client import SIEClient


@dataclass
class CodeChunk:
    """A single indexable code fragment."""
    chunk_id: str
    file_path: str
    chunk_type: str          # "class", "function", "migration", "raw_sql", "module"
    content: str
    start_line: int
    end_line: int
    table_names: list[str] = field(default_factory=list)
    column_names: list[str] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.content.encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# SQL table/column name extractor (regex-based, fast)
# ---------------------------------------------------------------------------

_TABLE_RE = re.compile(
    r"""(?:FROM|JOIN|INTO|UPDATE|TABLE|CREATE\s+TABLE|ALTER\s+TABLE|REFERENCES)\s+["']?(\w+)["']?""",
    re.IGNORECASE,
)
_COLUMN_PATTERN = re.compile(
    r"""(?:SELECT|WHERE|SET|ON)\s+([\w\s,."'`]+)""",
    re.IGNORECASE,
)
_DJANGO_MODEL_RE = re.compile(r"class\s+(\w+)\s*\(.*Model.*\):", re.MULTILINE)
_DJANGO_TABLE_RE = re.compile(r"""db_table\s*=\s*["'](\w+)["']""")


def extract_table_names(text: str) -> list[str]:
    """Extract referenced table names from SQL or ORM code."""
    tables = set(_TABLE_RE.findall(text))
    # Django Meta db_table
    tables.update(_DJANGO_TABLE_RE.findall(text))
    # Clean up: remove Python keywords accidentally matched
    keywords = {"FROM", "JOIN", "WHERE", "AND", "OR", "NOT", "NULL", "TRUE", "FALSE"}
    return [t.lower() for t in tables if t.upper() not in keywords and len(t) > 1]


# ---------------------------------------------------------------------------
# AST-aware Python chunker
# ---------------------------------------------------------------------------

class PythonChunker:
    """Extract meaningful chunks from Python files using the AST."""

    MAX_CHUNK_TOKENS = 500   # Rough character limit per chunk

    def chunk_file(self, file_path: Path, source: str) -> list[CodeChunk]:
        """Parse a Python file and return class/function-level chunks."""
        chunks: list[CodeChunk] = []
        try:
            tree = ast.parse(source, filename=str(file_path))
        except SyntaxError:
            # Fall back to whole-file chunking
            return self._chunk_by_lines(file_path, source)

        rel_path = str(file_path)
        lines = source.splitlines()

        for node in ast.walk(tree):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                start = node.lineno - 1
                end = getattr(node, "end_lineno", start + 50)
                snippet = "\n".join(lines[start:end])
                # Skip tiny nodes (< 3 lines)
                if end - start < 3:
                    continue
                # Split large nodes into sub-chunks
                for sub_chunk in self._split_if_large(snippet, start, end, lines):
                    chunk_id = f"{rel_path}:{sub_chunk['start']}:{sub_chunk['end']}"
                    chunk_type = (
                        "class" if isinstance(node, ast.ClassDef) else "function"
                    )
                    chunks.append(CodeChunk(
                        chunk_id=hashlib.md5(chunk_id.encode()).hexdigest(),
                        file_path=rel_path,
                        chunk_type=chunk_type,
                        content=sub_chunk["text"],
                        start_line=sub_chunk["start"],
                        end_line=sub_chunk["end"],
                        table_names=extract_table_names(sub_chunk["text"]),
                        metadata={"node_name": node.name},
                    ))

        # Deduplicate by chunk_id
        seen = set()
        unique = []
        for c in chunks:
            if c.chunk_id not in seen:
                seen.add(c.chunk_id)
                unique.append(c)
        return unique if unique else self._chunk_by_lines(file_path, source)

    def _split_if_large(
        self, text: str, start: int, end: int, all_lines: list[str]
    ) -> list[dict]:
        """Split a large chunk into MAX_CHUNK_TOKENS-sized pieces."""
        if len(text) <= self.MAX_CHUNK_TOKENS * 4:   # ~4 chars per token
            return [{"text": text, "start": start, "end": end}]
        sub = []
        chunk_size = self.MAX_CHUNK_TOKENS * 3
        text_lines = text.splitlines()
        i = 0
        while i < len(text_lines):
            piece_lines = text_lines[i : i + 40]
            piece = "\n".join(piece_lines)
            sub.append({
                "text": piece,
                "start": start + i,
                "end": start + i + len(piece_lines),
            })
            i += 35  # 5-line overlap
        return sub

    def _chunk_by_lines(self, file_path: Path, source: str, window: int = 60) -> list[CodeChunk]:
        """Fallback: sliding-window line-based chunking."""
        lines = source.splitlines()
        chunks = []
        for i in range(0, len(lines), window - 10):
            piece_lines = lines[i : i + window]
            piece = "\n".join(piece_lines)
            chunk_id = f"{file_path}:{i}:{i + len(piece_lines)}"
            chunks.append(CodeChunk(
                chunk_id=hashlib.md5(chunk_id.encode()).hexdigest(),
                file_path=str(file_path),
                chunk_type="module",
                content=piece,
                start_line=i,
                end_line=i + len(piece_lines),
                table_names=extract_table_names(piece),
            ))
        return chunks


# ---------------------------------------------------------------------------
# SQL file chunker
# ---------------------------------------------------------------------------

class SQLChunker:
    """Extract statement-level chunks from SQL files."""

    _STMT_SPLIT_RE = re.compile(r";\s*\n", re.MULTILINE)

    def chunk_file(self, file_path: Path, source: str) -> list[CodeChunk]:
        stmts = self._STMT_SPLIT_RE.split(source)
        chunks = []
        line_offset = 0
        for stmt in stmts:
            stmt = stmt.strip()
            if not stmt or len(stmt) < 10:
                line_offset += stmt.count("\n") + 1
                continue
            chunk_id = f"{file_path}:{line_offset}"
            chunks.append(CodeChunk(
                chunk_id=hashlib.md5(chunk_id.encode()).hexdigest(),
                file_path=str(file_path),
                chunk_type="raw_sql",
                content=stmt,
                start_line=line_offset,
                end_line=line_offset + stmt.count("\n"),
                table_names=extract_table_names(stmt),
            ))
            line_offset += stmt.count("\n") + 1
        return chunks


# ---------------------------------------------------------------------------
# Repository Scanner
# ---------------------------------------------------------------------------

SKIP_DIRS = {".git", "__pycache__", ".tox", "node_modules", ".venv", "venv", "dist", "build", ".eggs"}
PYTHON_EXTS = {".py"}
SQL_EXTS = {".sql"}
ALL_EXTS = PYTHON_EXTS | SQL_EXTS


def scan_repo(repo_path: str | Path) -> Iterator[tuple[Path, str]]:
    """Yield (path, content) for all indexable files in a repository."""
    root = Path(repo_path)
    for dirpath, dirnames, filenames in os.walk(root):
        # Prune skipped directories in-place
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fname in filenames:
            fpath = Path(dirpath) / fname
            if fpath.suffix in ALL_EXTS:
                try:
                    content = fpath.read_text(encoding="utf-8", errors="ignore")
                    if content.strip():
                        yield fpath, content
                except (OSError, PermissionError):
                    continue


# ---------------------------------------------------------------------------
# Main Indexer
# ---------------------------------------------------------------------------

class RepoIndexer:
    """
    Indexes a code repository using SIE dense + sparse embeddings.

    Stores results in Qdrant (or falls back to in-memory FAISS).
    """

    COLLECTION_NAME = "migrova_repo"

    def __init__(self, sie_client: SIEClient, vector_store_path: str | None = None) -> None:
        self.sie = sie_client
        self.vector_store_path = vector_store_path or get_settings().vector_store_path
        self._py_chunker = PythonChunker()
        self._sql_chunker = SQLChunker()
        self._qdrant: "QdrantClient | None" = None  # type: ignore[name-defined]
        self._faiss_index = None  # fallback
        self._chunks: list[CodeChunk] = []
        self._embeddings: list[list[float]] = []

    def _get_qdrant(self):
        """Return Qdrant client using embedded (on-disk) mode, HTTP, or in-memory."""
        if self._qdrant is not None:
            return self._qdrant
        try:
            from qdrant_client import QdrantClient
            from qdrant_client.models import Distance, VectorParams

            qdrant_url = get_settings().qdrant_url
            if qdrant_url:
                # Try HTTP server first
                try:
                    client = QdrantClient(url=qdrant_url, timeout=3)
                    client.get_collections()  # probe
                    self._qdrant = client
                    print(f"[indexer] Connected to Qdrant HTTP at {qdrant_url}")
                except Exception:
                    print(f"[indexer] Qdrant HTTP unavailable at {qdrant_url}, falling back to embedded disk mode")
                    qdrant_url = ""

            if not qdrant_url:
                # Embedded on-disk mode — works on Windows without Docker
                db_path = str(Path(self.vector_store_path) / "qdrant_db")
                Path(db_path).mkdir(parents=True, exist_ok=True)
                self._qdrant = QdrantClient(path=db_path)
                print(f"[indexer] Using embedded Qdrant at {db_path}")

            # Create collection if it doesn't exist
            collections = [c.name for c in self._qdrant.get_collections().collections]
            if self.COLLECTION_NAME not in collections:
                dim = self.sie.cfg["models"]["embed"].get("dense_dim", 384)
                self._qdrant.create_collection(
                    collection_name=self.COLLECTION_NAME,
                    vectors_config=VectorParams(size=dim, distance=Distance.COSINE),
                )
        except Exception as exc:
            print(f"[indexer] Qdrant unavailable, using in-memory fallback: {exc}")
            self._qdrant = None
        return self._qdrant

    def chunk_repo(self, repo_path: str | Path) -> list[CodeChunk]:
        """Scan and chunk the entire repository."""
        all_chunks: list[CodeChunk] = []
        for file_path, content in scan_repo(repo_path):
            if file_path.suffix in PYTHON_EXTS:
                chunks = self._py_chunker.chunk_file(file_path, content)
            else:
                chunks = self._sql_chunker.chunk_file(file_path, content)
            all_chunks.extend(chunks)
        return all_chunks

    async def index_repo(self, repo_path: str | Path, force_reindex: bool = False) -> int:
        """
        Index all code chunks from repo_path into the vector store.

        Returns the number of chunks indexed.
        """
        from rich.console import Console
        from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn

        console = Console()
        console.print(f"[bold cyan]Scanning repository:[/] {repo_path}")

        chunks = self.chunk_repo(repo_path)
        console.print(f"[green]Found {len(chunks)} chunks to index[/]")

        if not chunks:
            return 0

        self._chunks = chunks
        texts = [c.content for c in chunks]

        # Compute dense embeddings in batches
        console.print("[cyan]Computing SIE dense embeddings...[/]")
        dense_embeddings = await self.sie.embed_batch(texts, sparse=False)

        self._embeddings = dense_embeddings

        # Store in Qdrant if available
        qdrant = self._get_qdrant()
        if qdrant is not None:
            await self._store_in_qdrant(chunks, dense_embeddings)
        else:
            await self._store_in_faiss(chunks, dense_embeddings)

        console.print(f"[bold green]Indexed {len(chunks)} chunks successfully[/]")
        return len(chunks)

    async def _store_in_qdrant(self, chunks: list[CodeChunk], embeddings: list[list[float]]) -> None:
        """Upsert chunks into Qdrant."""
        from qdrant_client.models import PointStruct
        points = []
        for i, (chunk, embedding) in enumerate(zip(chunks, embeddings)):
            points.append(PointStruct(
                id=i,
                vector=embedding,
                payload={
                    "chunk_id": chunk.chunk_id,
                    "file_path": chunk.file_path,
                    "chunk_type": chunk.chunk_type,
                    "content": chunk.content,
                    "start_line": chunk.start_line,
                    "end_line": chunk.end_line,
                    "table_names": chunk.table_names,
                    "column_names": chunk.column_names,
                },
            ))
        # Upload in batches of 256
        batch_size = 256
        for i in range(0, len(points), batch_size):
            self._qdrant.upsert(
                collection_name=self.COLLECTION_NAME,
                points=points[i : i + batch_size],
            )

    async def _store_in_faiss(self, chunks: list[CodeChunk], embeddings: list[list[float]]) -> None:
        """Store in an in-memory FAISS index as fallback."""
        try:
            import numpy as np
            import faiss  # type: ignore

            dim = len(embeddings[0])
            index = faiss.IndexFlatIP(dim)   # Inner-product (cosine after normalization)
            vectors = np.array(embeddings, dtype=np.float32)
            # L2-normalize for cosine similarity
            faiss.normalize_L2(vectors)
            index.add(vectors)
            self._faiss_index = index
        except ImportError:
            # Store chunks in memory without a vector index
            pass

    async def search(
        self,
        query: str,
        top_k: int = 50,
        table_filter: str | None = None,
    ) -> list[CodeChunk]:
        """
        Hybrid search: dense embedding retrieval + BM25 keyword match.

        Returns top_k most relevant chunks.
        """
        if not self._chunks:
            return []

        # Dense retrieval
        query_embedding = await self.sie.embed([query], sparse=False)
        query_vec = query_embedding[0] if query_embedding else []

        candidates: list[tuple[float, CodeChunk]] = []

        qdrant = self._get_qdrant()
        if qdrant is not None:
            search_filter = None
            if table_filter:
                from qdrant_client.models import Filter, FieldCondition, MatchValue
                search_filter = Filter(
                    must=[FieldCondition(key="table_names", match=MatchValue(value=table_filter))]
                )
            results = qdrant.search(
                collection_name=self.COLLECTION_NAME,
                query_vector=query_vec,
                limit=top_k * 2,
                query_filter=search_filter,
                with_payload=True,
            )
            for r in results:
                # Reconstruct CodeChunk from payload
                p = r.payload or {}
                chunk = CodeChunk(
                    chunk_id=p.get("chunk_id", ""),
                    file_path=p.get("file_path", ""),
                    chunk_type=p.get("chunk_type", "module"),
                    content=p.get("content", ""),
                    start_line=p.get("start_line", 0),
                    end_line=p.get("end_line", 0),
                    table_names=p.get("table_names", []),
                    column_names=p.get("column_names", []),
                )
                candidates.append((r.score, chunk))
        elif self._faiss_index is not None:
            import numpy as np
            import faiss  # type: ignore
            vec = np.array([query_vec], dtype=np.float32)
            faiss.normalize_L2(vec)
            scores, indices = self._faiss_index.search(vec, min(top_k * 2, len(self._chunks)))
            for score, idx in zip(scores[0], indices[0]):
                if 0 <= idx < len(self._chunks):
                    candidates.append((float(score), self._chunks[idx]))
        else:
            # Keyword fallback
            query_lower = query.lower()
            for chunk in self._chunks:
                score = chunk.content.lower().count(query_lower)
                if score > 0:
                    candidates.append((float(score), chunk))
            candidates.sort(key=lambda x: -x[0])

        # Table-name filter (post-filter if not done in Qdrant)
        if table_filter and qdrant is None:
            candidates = [
                (s, c) for s, c in candidates
                if table_filter.lower() in [t.lower() for t in c.table_names]
                or table_filter.lower() in c.content.lower()
            ]

        return [chunk for _, chunk in candidates[:top_k]]
