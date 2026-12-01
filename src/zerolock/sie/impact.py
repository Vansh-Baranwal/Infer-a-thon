"""
Hybrid retrieval + SIE rerank + SIE decide confidence gating.

Finds all codebase locations impacted by a schema change using:
1. Dense + BM25 hybrid search via the RepoIndexer
2. SIE rerank to precision-sort the candidates
3. SIE decide to gate autonomous execution vs. human abstention
"""

from __future__ import annotations

from typing import Literal

from ..config import get_settings
from ..models import ImpactAnalysis, ImpactSite
from .client import SIEClient
from .indexer import CodeChunk, RepoIndexer


class ImpactAnalyzer:
    """
    Discovers all codebase impact sites for a schema change request.

    Uses SIE embed → hybrid search → SIE rerank → SIE decide.
    """

    def __init__(self, sie_client: SIEClient, indexer: RepoIndexer) -> None:
        self.sie = sie_client
        self.indexer = indexer

    async def analyze(
        self,
        request_description: str,
        target_table: str,
        target_columns: list[str],
        top_k_retrieve: int = 50,
        top_k_rerank: int = 20,
    ) -> ImpactAnalysis:
        """
        Run full impact analysis for a schema change.

        Returns ImpactAnalysis with ranked impact sites and a confidence score.
        If confidence < threshold, sets should_abstain=True.
        """
        # 1. Build search query from change description + target context
        search_query = self._build_query(request_description, target_table, target_columns)

        # 2. Hybrid retrieval (dense + table-name filter)
        raw_candidates = await self.indexer.search(
            query=search_query,
            top_k=top_k_retrieve,
            table_filter=target_table,
        )

        # Also search without table filter to catch ORM references via model name
        all_candidates = await self.indexer.search(
            query=search_query,
            top_k=top_k_retrieve,
        )
        # Merge and deduplicate by chunk_id
        seen_ids: set[str] = set()
        merged: list[CodeChunk] = []
        for chunk in raw_candidates + all_candidates:
            if chunk.chunk_id not in seen_ids:
                seen_ids.add(chunk.chunk_id)
                merged.append(chunk)

        if not merged:
            return ImpactAnalysis(
                target_table=target_table,
                target_columns=target_columns,
                impact_sites=[],
                total_files_scanned=0,
                sie_confidence=0.0,
                should_abstain=True,
                abstain_reason="No code chunks found in the vector store. Run 'zerolock index' first.",
            )

        # 3. SIE rerank
        reranked = await self._rerank(search_query, merged, top_k=top_k_rerank)

        # 4. Build ImpactSite objects
        impact_sites = self._build_impact_sites(reranked, target_table, target_columns)

        # 5. SIE decide: should the agent proceed or abstain?
        confidence, should_abstain, abstain_reason = await self._decide(
            request_description=request_description,
            target_table=target_table,
            target_columns=target_columns,
            impact_sites=impact_sites,
        )

        return ImpactAnalysis(
            target_table=target_table,
            target_columns=target_columns,
            impact_sites=impact_sites,
            total_files_scanned=len(merged),
            retrieval_recall_estimate=self._estimate_recall(impact_sites),
            sie_confidence=confidence,
            should_abstain=should_abstain,
            abstain_reason=abstain_reason if should_abstain else None,
        )

    def _build_query(
        self,
        description: str,
        table: str,
        columns: list[str],
    ) -> str:
        """Construct an effective retrieval query string."""
        col_str = ", ".join(columns) if columns else ""
        return (
            f"{description} table:{table} columns:{col_str} "
            f"ORM model migration serializer view queryset raw SQL"
        )

    async def _rerank(
        self,
        query: str,
        chunks: list[CodeChunk],
        top_k: int = 20,
    ) -> list[tuple[float, CodeChunk]]:
        """Rerank chunks by relevance to the query using SIE rerank."""
        texts = [c.content for c in chunks]
        try:
            rerank_results = await self.sie.rerank(
                query=query,
                candidates=texts,
                top_k=min(top_k, len(texts)),
            )
            reranked: list[tuple[float, CodeChunk]] = []
            for r in rerank_results:
                idx = r["index"]
                score = r["score"]
                if 0 <= idx < len(chunks):
                    reranked.append((score, chunks[idx]))
            return reranked
        except Exception as exc:
            # Fallback: return chunks in original order
            print(f"[impact] SIE rerank failed, using original order: {exc}")
            return [(float(i) / len(chunks), c) for i, c in enumerate(reversed(chunks))][:top_k]

    def _build_impact_sites(
        self,
        reranked: list[tuple[float, CodeChunk]],
        target_table: str,
        target_columns: list[str],
    ) -> list[ImpactSite]:
        """Convert reranked chunks into typed ImpactSite objects."""
        sites = []
        for rerank_score, chunk in reranked:
            impact_type = self._classify_chunk_type(chunk)
            # Relevance = how directly this chunk references the target
            relevance = self._compute_relevance(chunk, target_table, target_columns)
            sites.append(ImpactSite(
                file_path=chunk.file_path,
                function_name=chunk.metadata.get("node_name"),
                class_name=None,
                line_start=chunk.start_line,
                line_end=chunk.end_line,
                snippet=chunk.content[:1500],
                impact_type=impact_type,
                relevance_score=relevance,
                rerank_score=rerank_score,
                table_names=chunk.table_names,
                column_names=chunk.column_names,
            ))
        # Sort by rerank_score descending
        sites.sort(key=lambda s: (s.rerank_score or 0.0), reverse=True)
        return sites

    def _classify_chunk_type(self, chunk: CodeChunk) -> str:
        """Classify a chunk's impact type from its file path and content."""
        path_lower = chunk.file_path.lower()
        content_lower = chunk.content.lower()
        if "migration" in path_lower:
            return "MIGRATION"
        if "serializer" in path_lower or "serializer" in content_lower:
            return "SERIALIZER"
        if "model" in path_lower and "django" in content_lower or "models.model" in content_lower:
            return "ORM_MODEL"
        if "view" in path_lower or "viewset" in content_lower or "apiview" in content_lower:
            return "VIEW"
        if "test" in path_lower:
            return "TEST"
        if chunk.chunk_type == "raw_sql" or chunk.file_path.endswith(".sql"):
            return "RAW_SQL"
        return "OTHER"

    def _compute_relevance(
        self,
        chunk: CodeChunk,
        target_table: str,
        target_columns: list[str],
    ) -> float:
        """Score 0.0–1.0 based on direct table/column references."""
        score = 0.0
        content_lower = chunk.content.lower()
        table_lower = target_table.lower()

        if table_lower in content_lower:
            score += 0.5
        if table_lower in [t.lower() for t in chunk.table_names]:
            score += 0.2
        for col in target_columns:
            if col.lower() in content_lower:
                score += 0.1

        return min(score, 1.0)

    async def _decide(
        self,
        request_description: str,
        target_table: str,
        target_columns: list[str],
        impact_sites: list[ImpactSite],
    ) -> tuple[float, bool, str | None]:
        """
        Call SIE decide to determine if agent should proceed or abstain.

        Returns (confidence, should_abstain, reason).
        """
        context = {
            "request": request_description,
            "target_table": target_table,
            "target_columns": target_columns,
            "impact_site_count": len(impact_sites),
            "impact_types": list({s.impact_type for s in impact_sites}),
            "avg_rerank_score": (
                sum(s.rerank_score or 0.0 for s in impact_sites) / len(impact_sites)
                if impact_sites else 0.0
            ),
            "max_relevance": max((s.relevance_score for s in impact_sites), default=0.0),
        }

        try:
            result = await self.sie.decide(context=context)
            confidence = float(result.get("confidence", 0.0))
            should_proceed = bool(result.get("proceed", False))
            reason = result.get("reason", "")

            threshold = get_settings().sie_confidence_threshold
            should_abstain = not should_proceed or confidence < threshold

            if should_abstain and not reason:
                reason = (
                    f"SIE confidence {confidence:.2f} is below threshold {threshold:.2f}. "
                    "Please clarify the business logic for this schema change."
                )
            return confidence, should_abstain, reason if should_abstain else None

        except Exception as exc:
            # Fail-safe: abstain on decide error
            return 0.0, True, f"SIE decide error — abstaining for safety: {exc}"

    def _estimate_recall(self, impact_sites: list[ImpactSite]) -> float:
        """Rough recall estimate based on diversity of impact types found."""
        if not impact_sites:
            return 0.0
        expected_types = {"ORM_MODEL", "MIGRATION", "SERIALIZER", "VIEW"}
        found_types = {s.impact_type for s in impact_sites}
        coverage = len(expected_types & found_types) / len(expected_types)
        return round(coverage, 2)
