"""Optional semantic check: does the source sentence *entail* the structured claim?

The mechanical checks in ``provenance`` prove the numbers are in the span; they cannot prove the
span says what the finding claims (e.g. a number from a subgroup, a swapped treatment/comparator
arm, or a negated sentence). An NLI model closes that gap.

Supports:
  - ``NLIVerifier``: HuggingFace cross-encoder pipeline (``[verification] nli_model = "<hf-id>"``)
  - ``MedGemmaNLIVerifier``: local MedGemma 2 via Ollama (``nli_model = "ollama:medgemma2"``)
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from evidencetrace.schemas import Finding


def claim_text(f: Finding) -> str:
    """Template hypothesis built only from the finding's structured fields."""
    subject = f.intervention or "The intervention"
    outcome = f.outcome or "the outcome"
    comp = f" compared with {f.comparator}" if f.comparator else ""
    ci_str = f" (95% CI {f.ci.low:g} to {f.ci.high:g})" if f.ci else ""
    return f"{subject} was evaluated on {outcome}{comp}, with a reported {f.metric.value} of {f.value:g}{ci_str}."


class NLIVerifier:
    def __init__(
        self,
        model: str | None = None,
        *,
        threshold: float = 0.7,
        classifier: Callable[[dict[str, str]], list[dict[str, Any]]] | None = None,
    ) -> None:
        if classifier is None:
            if model is None:
                raise ValueError("NLIVerifier needs a model name or an injected classifier")
            from transformers import pipeline  # lazy: optional dependency

            classifier = pipeline("text-classification", model=model, top_k=None)
        self._clf = classifier
        self._threshold = threshold

    def entails(self, f: Finding) -> bool:
        scores = self._clf({"text": f.span.text, "text_pair": claim_text(f)})
        if scores and isinstance(scores[0], list):  # pipeline(top_k=None) nests per input
            scores = scores[0]
        by_label = {str(s["label"]).lower(): float(s["score"]) for s in scores}
        return by_label.get("entailment", 0.0) >= self._threshold


@dataclass(frozen=True)
class NLIJudgment:
    """Structured semantic entailment verdict from MedGemma 2."""

    verdict: Literal["entailed", "contradicted", "not_supported"]
    confidence: float
    reason: str
    entails: bool


_NLI_SYSTEM = (
    "You are a strict biomedical evidence verification auditor. Decide whether the SOURCE SENTENCE "
    "strictly entails the STRUCTURED CLAIM.\n"
    "Check carefully for:\n"
    "1. Wrong outcome binding (the reported number actually belongs to a DIFFERENT outcome in the sentence).\n"
    "2. Swapped intervention vs comparator (e.g. claiming placebo is the active intervention when placebo is the reference arm).\n"
    "3. Sign, direction, or negation errors (e.g. claiming a benefit when the sentence reports harm or opposite direction).\n"
    "4. Subgroup or cited-study distortion.\n"
    'Return ONLY a JSON object: {"verdict": "entailed"|"contradicted"|"not_supported", '
    '"confidence": 0.0-1.0, "reason": "one short sentence"}.'
)


class MedGemmaNLIVerifier:
    """Local MedGemma 2 semantic entailment verifier catching arm-swaps, wrong-outcome bindings, and negations."""

    def __init__(
        self,
        model: str = "medgemma2",
        base_url: str = "http://127.0.0.1:11434",
        *,
        min_confidence: float = 0.6,
        client: Any | None = None,
    ) -> None:
        if client is None:
            from evidencetrace.extraction.medgemma_tagger import OllamaMedGemmaClient

            client = OllamaMedGemmaClient(model=model, base_url=base_url)
        self._client = client
        self._min_confidence = min_confidence

    def judge(self, f: Finding) -> NLIJudgment:
        prompt = (
            f"SOURCE SENTENCE:\n{f.span.text}\n\n"
            f"STRUCTURED CLAIM:\n{claim_text(f)}\n"
            f"Extracted slots -> intervention={f.intervention!r}, comparator={f.comparator!r}, "
            f"outcome={f.outcome!r}, metric={f.metric.value}, value={f.value:g}"
        )
        raw = self._client.chat_json(_NLI_SYSTEM, prompt)
        v_raw = str(raw.get("verdict") or "not_supported").strip().lower()
        verdict: Literal["entailed", "contradicted", "not_supported"]
        if v_raw == "entailed":
            verdict = "entailed"
        elif v_raw == "contradicted":
            verdict = "contradicted"
        else:
            verdict = "not_supported"
        try:
            conf = float(raw.get("confidence", 0.5))
        except (TypeError, ValueError):
            conf = 0.5
        conf = max(0.0, min(1.0, conf))
        reason = str(raw.get("reason") or "").strip()
        ok = verdict == "entailed" and conf >= self._min_confidence
        return NLIJudgment(verdict=verdict, confidence=conf, reason=reason, entails=ok)

    def entails(self, f: Finding) -> bool:
        return self.judge(f).entails
