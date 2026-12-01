"""
SIE (Superlinked Inference Engine) HTTP client.

All SIE API calls go through this module. Model IDs and endpoint paths
are read from config/sie_models.yaml — never hardcoded here.

Usage:
    client = SIEClient.from_config()
    embeddings = await client.embed(["some code snippet", "another snippet"])
    ranked = await client.rerank(query="migration", candidates=["..."], top_k=10)
    extracted = await client.extract(text=explain_json, schema=ExplainMetrics)
    classification = await client.classify(text=ddl_sql, classes=DDL_CLASSES)
    decision = await client.decide(context=context_dict)
    verdict = await client.guard(content=sql_statement)
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, TypeVar

import httpx
import yaml
from pydantic import BaseModel
from tenacity import retry, stop_after_attempt, wait_exponential

from ..config import get_settings
from ..models import SIECallRecord, SIEUsageSummary

T = TypeVar("T", bound=BaseModel)


class SIEError(Exception):
    """Raised when a SIE API call fails."""
    pass


class SIEClient:
    """
    HTTP client for SIE Serverless (console.superlinked.com) or self-hosted SIE.

    All model slugs and endpoint paths are read from config/sie_models.yaml
    so they can be swapped in one place without touching this file.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        models_config: dict,
        timeout: float = 30.0,
        max_retries: int = 3,
        session_id: str = "default",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.cfg = models_config
        self.session_id = session_id
        self._timeout = timeout
        self._max_retries = max_retries
        self._usage = SIEUsageSummary(session_id=session_id)
        self._client = httpx.AsyncClient(
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            timeout=timeout,
        )

    @classmethod
    def from_config(cls, session_id: str = "default") -> "SIEClient":
        """Create a SIEClient from environment settings and sie_models.yaml."""
        settings = get_settings()
        # Locate sie_models.yaml
        config_paths = [
            Path("config/sie_models.yaml"),
            Path(__file__).parent.parent.parent.parent / "config" / "sie_models.yaml",
        ]
        cfg = {}
        for p in config_paths:
            if p.exists():
                with open(p) as f:
                    cfg = yaml.safe_load(f)
                break
        if not cfg:
            raise FileNotFoundError("config/sie_models.yaml not found")

        # Override base_url from env if set
        base_url = settings.sie_base_url or cfg.get("base_url", "https://api.superlinked.com")
        return cls(
            base_url=base_url,
            api_key=settings.sie_api_key,
            models_config=cfg,
            timeout=cfg.get("http", {}).get("timeout_seconds", 30.0),
            max_retries=cfg.get("http", {}).get("max_retries", 3),
            session_id=session_id,
        )

    # -------------------------------------------------------------------------
    # Internal helpers
    # -------------------------------------------------------------------------

    async def _post(self, endpoint: str, payload: dict) -> dict:
        """POST to the SIE API with retry logic."""
        url = f"{self.base_url}{endpoint}"
        last_exc: Exception | None = None
        backoff = 1.0
        for attempt in range(self._max_retries):
            try:
                response = await self._client.post(url, json=payload)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status in (429, 500, 502, 503, 504) and attempt < self._max_retries - 1:
                    import asyncio
                    await asyncio.sleep(backoff)
                    backoff *= 1.5
                    last_exc = exc
                    continue
                raise SIEError(f"SIE API error {status} at {endpoint}: {exc.response.text}") from exc
            except httpx.RequestError as exc:
                if attempt < self._max_retries - 1:
                    import asyncio
                    await asyncio.sleep(backoff)
                    backoff *= 1.5
                    last_exc = exc
                    continue
                raise SIEError(f"SIE network error at {endpoint}: {exc}") from exc
        raise SIEError(f"SIE call failed after {self._max_retries} retries") from last_exc

    def _record(
        self,
        capability: str,
        model_id: str,
        endpoint: str,
        latency_ms: float,
        success: bool,
        error: str | None = None,
        input_size: int = 0,
        output_size: int = 0,
    ) -> None:
        """Record a SIE call in the usage tracker."""
        record = SIECallRecord(
            capability=capability,  # type: ignore[arg-type]
            model_id=model_id,
            endpoint=endpoint,
            latency_ms=latency_ms,
            success=success,
            error=error,
            input_size=input_size,
            output_size=output_size,
        )
        self._usage.records.append(record)
        self._usage.total_calls += 1
        self._usage.total_latency_ms += latency_ms
        self._usage.calls_by_capability[capability] = (
            self._usage.calls_by_capability.get(capability, 0) + 1
        )
        if not success:
            self._usage.errors += 1
        if self._usage.total_calls > 0:
            self._usage.avg_latency_ms = (
                self._usage.total_latency_ms / self._usage.total_calls
            )

    # -------------------------------------------------------------------------
    # Public SIE capabilities
    # -------------------------------------------------------------------------

    async def embed(
        self,
        texts: list[str],
        sparse: bool = False,
    ) -> list[list[float]]:
        """
        Compute dense (or sparse) embeddings for a list of text chunks.

        Returns list of embedding vectors.
        """
        model_cfg = self.cfg["models"]["embed"]
        if sparse:
            endpoint = model_cfg.get("sparse_endpoint", "/embed/sparse")
            model_id = model_cfg.get("sparse_model_id", model_cfg["model_id"])
        else:
            endpoint = model_cfg["endpoint"]
            model_id = model_cfg["model_id"]

        payload = {"model": model_id, "input": texts}
        t0 = time.perf_counter()
        try:
            result = await self._post(endpoint, payload)
            latency_ms = (time.perf_counter() - t0) * 1000
            self._record("embed", model_id, endpoint, latency_ms, True, input_size=sum(len(t) for t in texts))
            # OpenAI-compatible format: {"data": [{"embedding": [...]}]}
            if "data" in result:
                return [item["embedding"] for item in result["data"]]
            # Simple list format
            if isinstance(result, list):
                return result
            # Fallback
            return result.get("embeddings", [])
        except SIEError as exc:
            latency_ms = (time.perf_counter() - t0) * 1000
            self._record("embed", model_id, endpoint, latency_ms, False, error=str(exc))
            raise

    async def rerank(
        self,
        query: str,
        candidates: list[str],
        top_k: int | None = None,
    ) -> list[dict[str, Any]]:
        """
        Rerank candidates by relevance to query.

        Returns list of {"index": int, "score": float, "text": str} dicts,
        sorted by descending score.
        """
        model_cfg = self.cfg["models"]["rerank"]
        endpoint = model_cfg["endpoint"]
        model_id = model_cfg["model_id"]
        k = top_k or model_cfg.get("top_k", len(candidates))

        payload = {
            "model": model_id,
            "query": query,
            "documents": candidates,
            "top_n": k,
            "return_documents": True,
        }
        t0 = time.perf_counter()
        try:
            result = await self._post(endpoint, payload)
            latency_ms = (time.perf_counter() - t0) * 1000
            self._record("rerank", model_id, endpoint, latency_ms, True,
                         input_size=len(query) + sum(len(c) for c in candidates))
            # Cohere-compatible: {"results": [{"index": i, "relevance_score": s, "document": {"text": t}}]}
            if "results" in result:
                return [
                    {
                        "index": r["index"],
                        "score": r.get("relevance_score", r.get("score", 0.0)),
                        "text": r.get("document", {}).get("text", candidates[r["index"]]) if r["index"] < len(candidates) else "",
                    }
                    for r in result["results"]
                ]
            return result
        except SIEError as exc:
            latency_ms = (time.perf_counter() - t0) * 1000
            self._record("rerank", model_id, endpoint, latency_ms, False, error=str(exc))
            raise

    async def extract(
        self,
        text: str,
        schema_description: str,
    ) -> dict[str, Any]:
        """
        Extract structured data from verbose text according to a schema description.

        Returns a dict matching the requested schema.
        """
        model_cfg = self.cfg["models"]["extract"]
        endpoint = model_cfg["endpoint"]
        model_id = model_cfg["model_id"]

        payload = {
            "model": model_id,
            "text": text,
            "schema": schema_description,
        }
        t0 = time.perf_counter()
        try:
            result = await self._post(endpoint, payload)
            latency_ms = (time.perf_counter() - t0) * 1000
            self._record("extract", model_id, endpoint, latency_ms, True, input_size=len(text))
            return result
        except SIEError as exc:
            latency_ms = (time.perf_counter() - t0) * 1000
            self._record("extract", model_id, endpoint, latency_ms, False, error=str(exc))
            if model_cfg.get("fallback_to_llm"):
                # Signal caller to use LLM fallback
                raise SIEError(f"extract failed (fallback_to_llm=true): {exc}") from exc
            raise

    async def classify(
        self,
        text: str,
        classes: list[str],
        multi_label: bool = False,
    ) -> dict[str, Any]:
        """
        Classify text into one (or more) of the given classes.

        Returns {"label": str, "score": float, "all_scores": {class: score}}.
        """
        model_cfg = self.cfg["models"]["classify"]
        endpoint = model_cfg["endpoint"]
        model_id = model_cfg["model_id"]

        payload = {
            "model": model_id,
            "text": text,
            "labels": classes,
            "multi_label": multi_label,
        }
        t0 = time.perf_counter()
        try:
            result = await self._post(endpoint, payload)
            latency_ms = (time.perf_counter() - t0) * 1000
            self._record("classify", model_id, endpoint, latency_ms, True, input_size=len(text))
            return result
        except SIEError as exc:
            latency_ms = (time.perf_counter() - t0) * 1000
            self._record("classify", model_id, endpoint, latency_ms, False, error=str(exc))
            raise

    async def decide(
        self,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Evaluate whether the agent should proceed autonomously or abstain.

        Returns {"proceed": bool, "confidence": float, "reason": str}.
        """
        model_cfg = self.cfg["models"]["decide"]
        endpoint = model_cfg["endpoint"]
        model_id = model_cfg["model_id"]
        threshold = get_settings().sie_confidence_threshold

        payload = {
            "model": model_id,
            "context": context,
            "threshold": threshold,
        }
        t0 = time.perf_counter()
        try:
            result = await self._post(endpoint, payload)
            latency_ms = (time.perf_counter() - t0) * 1000
            self._record("decide", model_id, endpoint, latency_ms, True)
            return result
        except SIEError as exc:
            latency_ms = (time.perf_counter() - t0) * 1000
            self._record("decide", model_id, endpoint, latency_ms, False, error=str(exc))
            # Fail-safe: abstain if decide call fails
            if model_cfg.get("abstain_on_error", True):
                return {
                    "proceed": False,
                    "confidence": 0.0,
                    "reason": f"SIE decide unavailable — abstaining for safety: {exc}",
                }
            raise

    async def guard(
        self,
        content: str,
        content_type: str = "sql",
    ) -> dict[str, Any]:
        """
        Semantic safety check on generated content.

        Returns {"verdict": "ALLOWED"|"BLOCKED", "reason": str, "risk_score": float}.
        Fail-closed: on error, returns BLOCKED.
        """
        model_cfg = self.cfg["models"]["guard"]
        endpoint = model_cfg["endpoint"]
        model_id = model_cfg["model_id"]

        # Belt-and-suspenders: check blocked patterns before hitting API
        blocked_patterns = model_cfg.get("blocked_patterns", [])
        content_upper = content.upper()
        for pattern in blocked_patterns:
            if pattern.upper() in content_upper:
                return {
                    "verdict": "BLOCKED",
                    "reason": f"Matched forbidden pattern: {pattern}",
                    "risk_score": 1.0,
                }

        payload = {
            "model": model_id,
            "content": content,
            "content_type": content_type,
        }
        t0 = time.perf_counter()
        try:
            result = await self._post(endpoint, payload)
            latency_ms = (time.perf_counter() - t0) * 1000
            self._record("guard", model_id, endpoint, latency_ms, True, input_size=len(content))
            return result
        except SIEError as exc:
            latency_ms = (time.perf_counter() - t0) * 1000
            self._record("guard", model_id, endpoint, latency_ms, False, error=str(exc))
            # Fail-closed: guard error → BLOCKED
            if model_cfg.get("fail_closed", True):
                return {
                    "verdict": "BLOCKED",
                    "reason": f"SIE guard unavailable — blocking for safety: {exc}",
                    "risk_score": 1.0,
                }
            raise

    # -------------------------------------------------------------------------
    # Convenience batch helpers
    # -------------------------------------------------------------------------

    async def embed_batch(
        self,
        texts: list[str],
        batch_size: int | None = None,
        sparse: bool = False,
    ) -> list[list[float]]:
        """Embed large lists of texts in batches."""
        b = batch_size or self.cfg["models"]["embed"].get("batch_size", 64)
        all_embeddings: list[list[float]] = []
        for i in range(0, len(texts), b):
            chunk = texts[i : i + b]
            embeddings = await self.embed(chunk, sparse=sparse)
            all_embeddings.extend(embeddings)
        return all_embeddings

    # -------------------------------------------------------------------------
    # Usage telemetry
    # -------------------------------------------------------------------------

    @property
    def usage(self) -> SIEUsageSummary:
        """Return current SIE usage summary."""
        return self._usage

    def reset_usage(self) -> None:
        """Reset usage counters (e.g., between benchmark runs)."""
        self._usage = SIEUsageSummary(session_id=self.session_id)

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    async def __aenter__(self) -> "SIEClient":
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()
