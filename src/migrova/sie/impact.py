"""
Impact discovery and confidence gating.

1. Hybrid search over the SIE-indexed repo (bge-m3 dense + sparse, fused with RRF)
2. SIE rerank (Qwen3-Reranker) of the candidates against the change request
3. SIE decide (GLiNER2.5-Decide) on whether the request is specified well enough
   to proceed without a human, combined with the retrieval evidence
"""

from __future__ import annotations

from ..config import get_settings
from ..models import ImpactAnalysis, ImpactSite
from .client import SIEClient
from .indexer import CodeChunk, RepoIndexer

MIN_TOP_RERANK = 0.30   # below this the codebase gave no clear evidence for the change


class ImpactAnalyzer:
    def __init__(self, sie_client: SIEClient, indexer: RepoIndexer) -> None:
        self.sie = sie_client
        self.indexer = indexer

    async def analyze(
        self,
        request_description: str,
        target_table: str,
        target_columns: list[str],
        top_k_retrieve: int = 60,
        top_k_rerank: int = 20,
    ) -> ImpactAnalysis:
        query = self._build_query(request_description, target_table, target_columns)
        candidates = await self.indexer.search(query, top_k=top_k_retrieve)
        if not candidates:
            return ImpactAnalysis(
                target_table=target_table, target_columns=target_columns, impact_sites=[],
                total_files_scanned=0, sie_confidence=0.0, should_abstain=True,
                abstain_reason="The vector index is empty. Run 'migrova index' first.",
            )

        rerank_query = (f"Code that reads, writes, filters, serializes or validates "
                        f"{target_table} columns {', '.join(target_columns)}: {request_description}")
        ranked = await self.sie.rerank(rerank_query, [self._doc(c) for c in candidates], top_k=top_k_rerank)
        sites = [self._site(candidates[r["index"]], r["score"], target_table, target_columns) for r in ranked]

        confidence, abstain, reason, decide_raw = await self._decide(request_description, sites)
        return ImpactAnalysis(
            target_table=target_table,
            target_columns=target_columns,
            impact_sites=sites,
            total_files_scanned=len({c.file_path for c in candidates}),
            retrieval_recall_estimate=None,
            sie_confidence=confidence,
            should_abstain=abstain,
            abstain_reason=reason,
            decide_detail=decide_raw,
        )

    @staticmethod
    def _build_query(description: str, table: str, columns: list[str]) -> str:
        # NetBox tables are app_model (ipam_ipaddress -> IPAddress); include both spellings.
        model_hint = table.split("_", 1)[-1]
        return f"{description}\n{table} {model_hint} {' '.join(columns)}"

    @staticmethod
    def _doc(c: CodeChunk) -> str:
        return f"# {c.file_path}\n{c.content}"

    @staticmethod
    def _site(c: CodeChunk, score: float, table: str, columns: list[str]) -> ImpactSite:
        path = c.file_path.lower()
        text = c.content.lower()
        if "/migrations/" in path:
            kind = "MIGRATION"
        elif "/tests/" in path or path.startswith("tests/"):
            kind = "TEST"
        elif "serializer" in path:
            kind = "SERIALIZER"
        elif "/models/" in path or path.endswith("models.py"):
            kind = "ORM_MODEL"
        elif "views" in path or "filtersets" in path or "/api/" in path:
            kind = "VIEW"
        elif c.chunk_type == "raw_sql":
            kind = "RAW_SQL"
        else:
            kind = "OTHER"
        hits = sum(col.lower() in text for col in columns)
        relevance = min(1.0, 0.25 * hits + (0.25 if table.split("_", 1)[-1] in text else 0.0))
        return ImpactSite(
            file_path=c.file_path, function_name=c.metadata.get("node_name"), line_start=c.start_line,
            line_end=c.end_line, snippet=c.content[:1500], impact_type=kind, relevance_score=relevance,
            rerank_score=round(float(score), 4), table_names=c.table_names, column_names=columns,
        )

    async def _decide(self, description: str, sites: list[ImpactSite]):
        threshold = get_settings().sie_confidence_threshold
        top = max((s.rerank_score or 0.0 for s in sites), default=0.0)
        # Only the request text goes to SIE decide: adding retrieval evidence to the
        # text lowered separation between precise and vague requests in calibration.
        result = await self.sie.decide({"change request": description})
        confidence = float(result.get("confidence", 0.0))
        reasons = []
        if top < MIN_TOP_RERANK:
            reasons.append(f"no code site scored above {MIN_TOP_RERANK} relevance (top {top:.2f})")
        if confidence < threshold:
            reasons.append(f"SIE decide confidence {confidence:.2f} < threshold {threshold:.2f}"
                           + (f" ({result['reason']})" if result.get("reason") else ""))
        abstain = bool(reasons)
        return confidence, abstain, ("; ".join(reasons) if abstain else None), result
