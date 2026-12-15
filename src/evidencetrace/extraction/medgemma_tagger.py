"""Offset-locked MedGemma 2 clinical PICO field tagger (local Ollama / OpenAI-compatible).

Closes the largest remaining recall gap in EvidenceTrace-RAG without relaxing any provenance
guarantee: MedGemma 2 (built on Gemma 4) extracts structured clinical PICO fields from complex
biomedical trial prose, and every returned phrase is mechanically snap-locked to an exact verbatim
substring of the canonical source span before emission. Any hallucinated or paraphrased phrase is
discarded so ``Verifier(require_fields_in_span=True)`` remains 100% deterministic and zero-trust.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from evidencetrace.extraction.fields import Fields
from evidencetrace.extraction.pico_binder import ClinicalPICOFieldTagger
from evidencetrace.textnorm import normalize_phrase

ChatFn = Callable[[str, str], str]

_JSON_BLOCK = re.compile(r"\{[\s\S]*\}")
_THOUGHT_BLOCK = re.compile(r"<(?:thought|think)>[\s\S]*?</(?:thought|think)>", re.IGNORECASE)


def parse_json_object(raw: str) -> dict[str, Any]:
    """Robustly parse a JSON object from model output, stripping thought blocks or code fences."""
    cleaned = _THOUGHT_BLOCK.sub("", raw or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    m = _JSON_BLOCK.search(cleaned)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return {}


class OllamaMedGemmaClient:
    """Zero-dependency stdlib HTTP client for local MedGemma 2 via Ollama ``/api/chat``."""

    def __init__(
        self,
        model: str = "medgemma2",
        base_url: str = "http://127.0.0.1:11434",
        *,
        timeout: float = 90.0,
        think: bool = False,
        chat_fn: ChatFn | None = None,
    ) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.think = think
        self._chat_fn = chat_fn

    def chat_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        """Send a structured JSON prompt to MedGemma 2 and parse the returned object."""
        if self._chat_fn is not None:
            return parse_json_object(self._chat_fn(system_prompt, user_prompt))

        payload: dict[str, Any] = {
            "model": self.model,
            "stream": False,
            "format": "json",
            "think": self.think,
            "options": {"temperature": 0.0, "num_predict": 512},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        req = urllib.request.Request(
            f"{self.base_url}/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"MedGemma 2 local Ollama request failed ({self.base_url}, model={self.model!r}): {exc}"
            ) from exc

        msg = data.get("message") or {}
        content = str(msg.get("content") or "")
        return parse_json_object(content)


def snap_to_source_span(candidate: str | None, source: str) -> str | None:
    """Ensure ``candidate`` literally occurs in ``source`` (under ``normalize_phrase``).

    Returns a verbatim substring from ``source`` when matched (preserving original casing/tokens
    so ``Verifier`` succeeds mechanically), or ``None`` if the model paraphrased or hallucinated.
    """
    if not candidate or not isinstance(candidate, str):
        return None
    cand = re.sub(r"\s+", " ", candidate).strip(" ,.;:()\"'")
    if len(cand) < 2 or len(cand.split()) > 12:
        return None

    # 1. Exact or case-insensitive direct substring match
    if cand in source:
        return cand
    low_src = source.lower()
    idx = low_src.find(cand.lower())
    if idx != -1:
        return source[idx : idx + len(cand)]

    # 2. Normalized phrase match (handles dashes/whitespace differences like en-dash vs hyphen)
    norm_cand = normalize_phrase(cand)
    norm_src = normalize_phrase(source)
    if norm_cand and norm_cand in norm_src:
        # Build regex from tokens to recover verbatim span in source
        toks = re.findall(r"[A-Za-z0-9]+", cand)
        if toks:
            pat = re.compile(r"[\s\-–—/,:()]+".join(re.escape(t) for t in toks), re.IGNORECASE)
            m = pat.search(source)
            if m:
                return m.group(0).strip(" ,.;:")
        return cand
    return None


_PICO_SYSTEM = (
    "You are a clinical biostatistics extractor. Given one sentence or clause from a clinical trial, "
    "extract the exact VERBATIM substrings for intervention, comparator, outcome, and population. "
    "CRITICAL RULES:\n"
    "1. Every value MUST be copied word-for-word from the input sentence (never paraphrase, expand "
    "abbreviations, or invent words not in the sentence).\n"
    "2. Use null for any field not explicitly present in the sentence.\n"
    "3. Keep phrases concise (1 to 8 words): the active treatment/exposure in 'intervention', the "
    "reference/control arm in 'comparator', the clinical endpoint/biomarker in 'outcome', and the "
    "patient group in 'population'.\n"
    '4. Return ONLY a JSON object with keys: "intervention", "comparator", "outcome", "population".'
)


class MedGemmaPICOFieldTagger:
    """MedGemma 2 clinical PICO extractor with deterministic verbatim span-locking and pico-v2 fallback."""

    name = "medgemma2"

    def __init__(
        self,
        model: str = "medgemma2",
        base_url: str = "http://127.0.0.1:11434",
        *,
        client: OllamaMedGemmaClient | None = None,
        fallback_to_rules: bool = True,
    ) -> None:
        self._client = client or OllamaMedGemmaClient(model=model, base_url=base_url)
        self._fallback = ClinicalPICOFieldTagger() if fallback_to_rules else None
        self._cache: dict[str, Fields] = {}
        self.stats: dict[str, int] = {
            "calls": 0,
            "cache_hits": 0,
            "llm_fields_accepted": 0,
            "llm_fields_rejected_ungrounded": 0,
            "errors": 0,
        }

    def tag(self, sentence: str) -> Fields:
        flat = re.sub(r"\s+", " ", sentence).strip()
        if flat in self._cache:
            self.stats["cache_hits"] += 1
            return self._cache[flat]

        base_f = self._fallback.tag(flat) if self._fallback is not None else Fields()
        raw: dict[str, Any] = {}
        try:
            self.stats["calls"] += 1
            raw = self._client.chat_json(_PICO_SYSTEM, f"Sentence:\n{flat}")
        except RuntimeError:
            self.stats["errors"] += 1
            self._cache[flat] = base_f
            return base_f

        resolved: dict[str, str | None] = {}
        for key in ("intervention", "comparator", "outcome", "population"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                snapped = snap_to_source_span(val, flat)
                if snapped is not None:
                    resolved[key] = snapped
                    self.stats["llm_fields_accepted"] += 1
                else:
                    resolved[key] = None
                    self.stats["llm_fields_rejected_ungrounded"] += 1
            else:
                resolved[key] = None

        intervention = resolved["intervention"] or base_f.intervention
        comparator = resolved["comparator"] or base_f.comparator
        outcome = resolved["outcome"] or base_f.outcome
        population = resolved["population"] or base_f.population

        if intervention and comparator and intervention.lower() == comparator.lower():
            comparator = None

        filled = sum(x is not None for x in (intervention, outcome, comparator))
        conf = max(base_f.confidence, round(filled / 3.0, 4))
        result = Fields(
            intervention=intervention,
            comparator=comparator,
            outcome=outcome,
            population=population,
            confidence=conf,
        )
        self._cache[flat] = result
        return result


_DOC_ARM_SYSTEM = (
    "You are a clinical trial metadata extractor. Given a paper's title and abstract, identify the "
    "primary active intervention (drug/procedure/regimen) and primary comparator (e.g., placebo, "
    "usual care, active comparator). Copy short verbatim names from the text (1-5 words). "
    'Return ONLY JSON: {"intervention": string|null, "comparator": string|null}.'
)


def infer_document_arms_with_medgemma(
    title: str,
    abstract: str,
    client: OllamaMedGemmaClient,
) -> tuple[str | None, str | None]:
    """Use MedGemma 2 to infer canonical trial arms from a paper's title and abstract."""
    snippet = f"Title: {title}\n\nAbstract: {abstract[:1800]}"
    try:
        raw = client.chat_json(_DOC_ARM_SYSTEM, snippet)
    except RuntimeError:
        return None, None
    iv = snap_to_source_span(raw.get("intervention"), snippet)
    cm = snap_to_source_span(raw.get("comparator"), snippet)
    if iv and cm and iv.lower() == cm.lower():
        cm = None
    return iv, cm
