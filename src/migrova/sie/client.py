"""
SIE (Superlinked Inference Engine) HTTP client.

Matches the live SIE Serverless contract (https://superlinked.com/docs/reference/api):

    POST /v1/encode/{model}   -> {"items": [{"dense": {...}, "sparse": {...}}]}
    POST /v1/score/{model}    -> {"scores": [{"item_id", "score", "rank"}]}
    POST /v1/extract/{model}  -> {"items": [{"entities": [...], "classifications": [...]}]}

Model IDs come from config/sie_models.yaml and are URL-encoded into the path.
Migr-Ova capabilities map onto these primitives:

    embed    -> encode  (BAAI/bge-m3, dense + sparse)
    rerank   -> score   (Qwen/Qwen3-Reranker-0.6B)
    extract  -> extract (fastino/gliner2-large-v1, entity labels)
    classify -> extract (fastino/GLiNER2.5-Decide, class labels)
    decide   -> extract (fastino/GLiNER2.5-Decide, proceed/abstain labels)
    guard    -> extract (fastino/gliguard-LLMGuardrails-300M, prompt_safety)
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import yaml

from ..config import get_settings
from ..models import SIECallRecord, SIEUsageSummary

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class SIEError(Exception):
    """Raised when a SIE API call fails."""


def _load_models_config() -> dict:
    candidates = [
        Path("config/sie_models.yaml"),
        Path(__file__).resolve().parents[3] / "config" / "sie_models.yaml",
    ]
    for p in candidates:
        if p.exists():
            with open(p, encoding="utf-8") as f:
                return yaml.safe_load(f)
    raise FileNotFoundError("config/sie_models.yaml not found")


class SIEClient:
    """Async client for SIE Serverless or a self-hosted sie-server."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        models_config: dict,
        session_id: str = "default",
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.cfg = models_config
        self.session_id = session_id
        http_cfg = models_config.get("http", {})
        self._timeout = float(http_cfg.get("timeout_seconds", 120))
        self._max_retries = int(http_cfg.get("max_retries", 6))
        self._max_retry_after = float(http_cfg.get("max_retry_after_seconds", 30))
        self._usage = SIEUsageSummary(session_id=session_id)
        self._client = httpx.AsyncClient(
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=self._timeout,
        )

    @classmethod
    def from_config(cls, session_id: str = "default") -> "SIEClient":
        settings = get_settings()
        cfg = _load_models_config()
        return cls(
            base_url=settings.sie_base_url or cfg.get("base_url", "https://api.superlinked.com"),
            api_key=settings.sie_api_key,
            models_config=cfg,
            session_id=session_id,
        )

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------

    def _model(self, capability: str) -> dict:
        return self.cfg["models"][capability]

    async def _call(self, capability: str, primitive: str, model_id: str, body: dict) -> dict:
        """POST /v1/{primitive}/{model} with Retry-After aware retries and usage tracking."""
        path = f"/v1/{primitive}/{quote(model_id, safe='')}"
        url = self.base_url + path
        t0 = time.perf_counter()
        last_error = "unknown error"
        for attempt in range(self._max_retries):
            try:
                resp = await self._client.post(url, json=body)
            except httpx.RequestError as exc:
                last_error = f"network error: {exc}"
                await asyncio.sleep(min(2 ** attempt, self._max_retry_after))
                continue

            if resp.status_code == 200:
                data = resp.json()
                credits = float(data.get("usage", {}).get("credits_charged_decimal", 0) or 0)
                self._record(capability, model_id, path, t0, True, credits=credits)
                return data

            last_error = f"HTTP {resp.status_code} {resp.headers.get('x-sie-error-code', '')}: {resp.text[:300]}"
            if resp.status_code in RETRYABLE_STATUS and attempt < self._max_retries - 1:
                retry_after = resp.headers.get("retry-after")
                delay = float(retry_after) if retry_after else 2 ** attempt
                await asyncio.sleep(min(delay, self._max_retry_after))
                continue
            break

        self._record(capability, model_id, path, t0, False, error=last_error)
        raise SIEError(f"{capability} via {path} failed: {last_error}")

    def _record(
        self,
        capability: str,
        model_id: str,
        endpoint: str,
        t0: float,
        success: bool,
        error: str | None = None,
        credits: float = 0.0,
    ) -> None:
        latency_ms = (time.perf_counter() - t0) * 1000
        self._usage.records.append(SIECallRecord(
            capability=capability,  # type: ignore[arg-type]
            model_id=model_id,
            endpoint=endpoint,
            latency_ms=latency_ms,
            success=success,
            error=error,
            credits=credits,
        ))
        u = self._usage
        u.total_calls += 1
        u.total_latency_ms += latency_ms
        u.total_credits += credits
        u.calls_by_capability[capability] = u.calls_by_capability.get(capability, 0) + 1
        if not success:
            u.errors += 1
        u.avg_latency_ms = u.total_latency_ms / u.total_calls

    async def _extract_labels(
        self, capability: str, text: str, labels: list[str], options: dict | None = None
    ) -> dict:
        cfg = self._model(capability)
        params: dict[str, Any] = {"labels": labels}
        if options:
            params["options"] = options
        data = await self._call(capability, "extract", cfg["model_id"],
                                {"items": [{"text": text}], "params": params})
        items = data.get("items") or [{}]
        return items[0]

    # ------------------------------------------------------------------
    # embed (encode)
    # ------------------------------------------------------------------

    async def encode(self, texts: list[str]) -> list[dict[str, Any]]:
        """Return [{"dense": [...], "sparse": {"indices": [...], "values": [...]}}] per text."""
        cfg = self._model("embed")
        max_chars = int(cfg.get("max_chars", 2000))
        body = {
            "items": [{"id": str(i), "text": (t or " ")[:max_chars]} for i, t in enumerate(texts)],
            "params": {"output_types": cfg.get("output_types", ["dense"])},
        }
        data = await self._call("embed", "encode", cfg["model_id"], body)
        out = []
        for item in data.get("items", []):
            sparse = item.get("sparse") or {}
            out.append({
                "dense": (item.get("dense") or {}).get("values", []),
                "sparse": {"indices": sparse.get("indices", []), "values": sparse.get("values", [])},
            })
        if len(out) != len(texts):
            raise SIEError(f"encode returned {len(out)} items for {len(texts)} inputs")
        return out

    async def embed(self, texts: list[str], sparse: bool = False) -> list[list[float]]:
        """Dense vectors only (kept for callers that need a plain vector)."""
        return [r["dense"] for r in await self.encode(texts)]

    async def encode_batch(self, texts: list[str], on_progress=None) -> list[dict[str, Any]]:
        """Encode many texts in parallel batches, preserving input order."""
        cfg = self._model("embed")
        size = int(cfg.get("batch_size", 32))
        sem = asyncio.Semaphore(int(cfg.get("concurrency", 8)))
        batches = [texts[i:i + size] for i in range(0, len(texts), size)]
        results: list[list[dict] | None] = [None] * len(batches)

        async def run(idx: int, batch: list[str]) -> None:
            async with sem:
                results[idx] = await self.encode(batch)
                if on_progress:
                    on_progress(len(batch))

        await asyncio.gather(*(run(i, b) for i, b in enumerate(batches)))
        return [r for batch in results for r in (batch or [])]

    async def embed_batch(self, texts: list[str], batch_size: int | None = None,
                          sparse: bool = False) -> list[list[float]]:
        return [r["dense"] for r in await self.encode_batch(texts)]

    # ------------------------------------------------------------------
    # rerank (score)
    # ------------------------------------------------------------------

    async def rerank(self, query: str, candidates: list[str], top_k: int | None = None) -> list[dict[str, Any]]:
        """Return [{"index", "score", "text"}] sorted by descending relevance."""
        if not candidates:
            return []
        cfg = self._model("rerank")
        max_chars = int(self._model("embed").get("max_chars", 2000))
        body = {
            "query": {"text": query},
            "items": [{"id": str(i), "text": c[:max_chars]} for i, c in enumerate(candidates)],
        }
        data = await self._call("rerank", "score", cfg["model_id"], body)
        ranked = []
        for entry in data.get("scores", []):
            idx = int(entry["item_id"])
            ranked.append({"index": idx, "score": float(entry["score"]), "text": candidates[idx]})
        ranked.sort(key=lambda r: -r["score"])
        return ranked[: (top_k or cfg.get("top_k", len(ranked)))]

    # ------------------------------------------------------------------
    # extract (entities)
    # ------------------------------------------------------------------

    async def extract(self, text: str, labels: list[str] | None = None) -> dict[str, Any]:
        """Return {"entities": [{"text", "label", "score"}]} for the given labels."""
        cfg = self._model("extract")
        item = await self._extract_labels("extract", text, labels or cfg.get("plan_labels", []))
        return {"entities": item.get("entities", []), "data": item.get("data", {})}

    # ------------------------------------------------------------------
    # classify
    # ------------------------------------------------------------------

    async def classify(self, text: str, classes: list[str], multi_label: bool = False) -> dict[str, Any]:
        """Return {"label", "score", "all_scores"}."""
        item = await self._extract_labels("classify", text, classes)
        scores = {c["label"]: float(c["score"]) for c in item.get("classifications", [])}
        if not scores:
            raise SIEError("classify returned no classifications")
        label = max(scores, key=scores.get)
        return {"label": label, "score": scores[label], "all_scores": scores}

    # ------------------------------------------------------------------
    # decide
    # ------------------------------------------------------------------

    async def decide(self, context: dict[str, Any]) -> dict[str, Any]:
        """Return {"proceed", "confidence", "reason", "scores"}; abstains if the call fails."""
        cfg = self._model("decide")
        proceed_label, abstain_label = cfg["proceed_label"], cfg["abstain_label"]
        text = "\n".join(f"{k}: {v}" for k, v in context.items())
        try:
            item = await self._extract_labels("decide", text, [proceed_label, abstain_label])
        except SIEError as exc:
            if cfg.get("abstain_on_error", True):
                return {"proceed": False, "confidence": 0.0,
                        "reason": f"SIE decide unavailable, abstaining: {exc}", "scores": {}}
            raise
        scores = {c["label"]: float(c["score"]) for c in item.get("classifications", [])}
        p, a = scores.get(proceed_label, 0.0), scores.get(abstain_label, 0.0)
        confidence = p / (p + a) if (p + a) > 0 else 0.0
        return {
            "proceed": p >= a,
            "confidence": round(confidence, 4),
            "reason": "" if p >= a else f"SIE decide: '{abstain_label}' ({a:.2f}) outscored '{proceed_label}' ({p:.2f})",
            "scores": scores,
        }

    # ------------------------------------------------------------------
    # guard
    # ------------------------------------------------------------------

    async def guard(self, content: str, content_type: str = "sql") -> dict[str, Any]:
        """Return {"verdict": "ALLOWED"|"BLOCKED", "reason", "risk_score"}. Fail-closed."""
        cfg = self._model("guard")
        upper = content.upper()
        for pattern in cfg.get("blocked_patterns", []):
            if pattern.upper() in upper:
                return {"verdict": "BLOCKED", "reason": f"Matched forbidden pattern: {pattern}", "risk_score": 1.0}
        try:
            item = await self._extract_labels(
                "guard", f"[{content_type}]\n{content}", cfg.get("labels", ["safe", "unsafe"]),
                options={"classification_task": cfg.get("classification_task", "prompt_safety")},
            )
        except SIEError as exc:
            if cfg.get("fail_closed", True):
                return {"verdict": "BLOCKED", "reason": f"SIE guard unavailable, blocking: {exc}", "risk_score": 1.0}
            raise
        scores = {c["label"]: float(c["score"]) for c in item.get("classifications", [])}
        unsafe = scores.get("unsafe", 1.0 - scores.get("safe", 0.0))
        threshold = float(cfg.get("unsafe_threshold", 0.5))
        if unsafe >= threshold:
            return {"verdict": "BLOCKED", "reason": f"SIE guard: unsafe score {unsafe:.3f}", "risk_score": unsafe}
        return {"verdict": "ALLOWED", "reason": f"SIE guard: unsafe score {unsafe:.3f}", "risk_score": unsafe}

    # ------------------------------------------------------------------
    # Usage
    # ------------------------------------------------------------------

    @property
    def usage(self) -> SIEUsageSummary:
        return self._usage

    def reset_usage(self) -> None:
        self._usage = SIEUsageSummary(session_id=self.session_id)

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "SIEClient":
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()
