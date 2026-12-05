"""
AST-aware codebase indexer.

Chunks a 50,000+ LOC Python/SQL repository into semantically meaningful pieces,
computes SIE dense + sparse embeddings, and stores them in a Qdrant collection
(or in-memory FAISS if Qdrant is unavailable).
"""

from __future__ import annotations

import ast
import json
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

RRF_K = 60


class RepoIndexer:
    """
    Indexes a repository with SIE dense + sparse embeddings (BAAI/bge-m3) into
    embedded Qdrant on disk, and answers hybrid queries by fusing the dense and
    sparse rankings with reciprocal rank fusion.

    Qdrant runs in local mode (QdrantClient(path=...)), so no server is needed.
    If QDRANT_URL points at a reachable server, that server is used instead.
    """

    COLLECTION_NAME = "migrova_repo"

    def __init__(self, sie_client: SIEClient, vector_store_path: str | None = None) -> None:
        self.sie = sie_client
        self.vector_store_path = Path(vector_store_path or get_settings().vector_store_path)
        self._py_chunker = PythonChunker()
        self._sql_chunker = SQLChunker()
        self._qdrant = None
        self.backend = "none"

    # -- storage ---------------------------------------------------------------

    def _get_qdrant(self):
        if self._qdrant is not None:
            return self._qdrant
        from qdrant_client import QdrantClient

        url = get_settings().qdrant_url
        if url:
            try:
                client = QdrantClient(url=url, timeout=3)
                client.get_collections()
                self._qdrant, self.backend = client, f"qdrant-http:{url}"
                return self._qdrant
            except Exception:
                pass
        path = self.vector_store_path / "qdrant_db"
        path.mkdir(parents=True, exist_ok=True)
        self._qdrant, self.backend = QdrantClient(path=str(path)), f"qdrant-embedded:{path}"
        return self._qdrant

    def _create_collection(self) -> None:
        from qdrant_client.models import Distance, SparseVectorParams, VectorParams

        q = self._get_qdrant()
        if q.collection_exists(self.COLLECTION_NAME):
            q.delete_collection(self.COLLECTION_NAME)
        q.create_collection(
            self.COLLECTION_NAME,
            vectors_config={"dense": VectorParams(size=self.sie.cfg["models"]["embed"]["dense_dim"],
                                                  distance=Distance.COSINE)},
            sparse_vectors_config={"sparse": SparseVectorParams()},
        )

    def indexed_count(self) -> int:
        q = self._get_qdrant()
        if not q.collection_exists(self.COLLECTION_NAME):
            return 0
        return q.count(self.COLLECTION_NAME, exact=True).count

    # -- chunking --------------------------------------------------------------

    def chunk_repo(self, repo_path: str | Path) -> list[CodeChunk]:
        root = Path(repo_path)
        chunks: list[CodeChunk] = []
        for file_path, content in scan_repo(root):
            rel = file_path.relative_to(root).as_posix()
            chunker = self._py_chunker if file_path.suffix in PYTHON_EXTS else self._sql_chunker
            for c in chunker.chunk_file(Path(rel), content):
                c.file_path = rel
                chunks.append(c)
        return chunks

    @staticmethod
    def _embed_text(c: CodeChunk) -> str:
        name = c.metadata.get("node_name", "")
        return f"{c.file_path} {name}\n{c.content}"

    # -- indexing --------------------------------------------------------------

    async def index_repo(self, repo_path: str | Path, force_reindex: bool = False) -> int:
        from rich.console import Console
        from rich.progress import BarColumn, Progress, TaskProgressColumn, TextColumn, TimeElapsedColumn

        console = Console()
        if not force_reindex and self.indexed_count() > 0:
            n = self.indexed_count()
            console.print(f"[yellow]Index already holds {n:,} chunks ({self.backend}); use --force to rebuild[/]")
            return n

        chunks = self.chunk_repo(repo_path)
        console.print(f"[cyan]{len(chunks):,} chunks from {repo_path}[/]")
        self._create_collection()

        with Progress(TextColumn("SIE encode"), BarColumn(), TaskProgressColumn(), TimeElapsedColumn(),
                      console=console) as progress:
            task = progress.add_task("encode", total=len(chunks))
            vectors = await self.sie.encode_batch(
                [self._embed_text(c) for c in chunks], on_progress=lambda n: progress.advance(task, n)
            )

        from qdrant_client.models import PointStruct, SparseVector

        q = self._get_qdrant()
        points = [
            PointStruct(
                id=i,
                vector={"dense": v["dense"],
                        "sparse": SparseVector(indices=v["sparse"]["indices"], values=v["sparse"]["values"])},
                payload={"chunk_id": c.chunk_id, "file_path": c.file_path, "chunk_type": c.chunk_type,
                         "content": c.content, "start_line": c.start_line, "end_line": c.end_line,
                         "table_names": c.table_names, "node_name": c.metadata.get("node_name")},
            )
            for i, (c, v) in enumerate(zip(chunks, vectors))
        ]
        for i in range(0, len(points), 256):
            q.upsert(self.COLLECTION_NAME, points=points[i:i + 256])

        meta = {"repo": str(repo_path), "chunks": len(chunks), "backend": self.backend,
                "embed_model": self.sie.cfg["models"]["embed"]["model_id"]}
        (self.vector_store_path / "index_meta.json").write_text(json.dumps(meta, indent=2))
        console.print(f"[bold green]Indexed {len(chunks):,} chunks into {self.backend}[/]")
        return len(chunks)

    # -- search ----------------------------------------------------------------

    async def search(self, query: str, top_k: int = 50, table_filter: str | None = None) -> list[CodeChunk]:
        """Hybrid search: dense and sparse rankings fused with reciprocal rank fusion."""
        if self.indexed_count() == 0:
            return []
        from qdrant_client.models import SparseVector

        qv = (await self.sie.encode([query]))[0]
        q = self._get_qdrant()
        dense = q.query_points(self.COLLECTION_NAME, query=qv["dense"], using="dense",
                               limit=top_k * 2, with_payload=True).points
        sparse = q.query_points(self.COLLECTION_NAME,
                                query=SparseVector(indices=qv["sparse"]["indices"], values=qv["sparse"]["values"]),
                                using="sparse", limit=top_k * 2, with_payload=True).points

        fused: dict[int, dict] = {}
        for ranking, label in ((dense, "dense"), (sparse, "sparse")):
            for rank, p in enumerate(ranking):
                entry = fused.setdefault(p.id, {"payload": p.payload, "rrf": 0.0})
                entry["rrf"] += 1.0 / (RRF_K + rank + 1)
                entry[f"{label}_score"] = float(p.score)

        ordered = sorted(fused.values(), key=lambda e: -e["rrf"])[:top_k]
        out = []
        for e in ordered:
            p = e["payload"]
            out.append(CodeChunk(
                chunk_id=p["chunk_id"], file_path=p["file_path"], chunk_type=p["chunk_type"],
                content=p["content"], start_line=p["start_line"], end_line=p["end_line"],
                table_names=p.get("table_names") or [],
                metadata={"node_name": p.get("node_name"), "rrf": e["rrf"],
                          "dense_score": e.get("dense_score"), "sparse_score": e.get("sparse_score")},
            ))
        return out
