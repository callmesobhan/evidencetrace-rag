"""Offline unit tests for MedGemma 2 PICO tagger, span-locking guardrails, and MedGemma NLI verifier."""

from __future__ import annotations

import json

from evidencetrace.config import Config, ExtractionConfig
from evidencetrace.extraction.extractor import extract_findings, make_tagger
from evidencetrace.extraction.medgemma_tagger import (
    MedGemmaPICOFieldTagger,
    OllamaMedGemmaClient,
    infer_document_arms_with_medgemma,
    parse_json_object,
    snap_to_source_span,
)
from evidencetrace.ingest.document import Document, Section
from evidencetrace.verification.entailment import MedGemmaNLIVerifier
from evidencetrace.verification.provenance import Verifier


def _doc(doc_id: str, text: str) -> Document:
    return Document.from_text(
        doc_id,
        text,
        title="Dapagliflozin Trial",
        sections=[Section(name="results", start=0, end=len(text))],
    )


def test_parse_json_object_strips_thought_tags_and_fences() -> None:
    raw = '<thought>thinking...</thought>\n```json\n{"intervention": "dapagliflozin", "outcome": "MACE"}\n```'
    assert parse_json_object(raw) == {"intervention": "dapagliflozin", "outcome": "MACE"}


def test_snap_to_source_span_rejects_hallucinations_and_preserves_verbatim() -> None:
    sent = "Among patients with HFrEF, dapagliflozin lowered all-cause mortality versus placebo (HR 0.83, 95% CI 0.71-0.97)."
    assert snap_to_source_span("dapagliflozin", sent) == "dapagliflozin"
    assert snap_to_source_span("ALL-CAUSE MORTALITY", sent) == "all-cause mortality"
    # Hallucinated / paraphrased phrase NOT in sentence must be rejected
    assert snap_to_source_span("heart failure death", sent) is None
    assert snap_to_source_span("empagliflozin", sent) is None


def test_medgemma_pico_tagger_span_locks_and_passes_mechanical_verifier() -> None:
    sent = (
        "Fine-Gray competing risk analysis in stage 4 CKD showed finerenone slowed progression to "
        "kidney failure relative to placebo (subdistribution HR 0.63, 95% CI 0.42 to 0.95, p=0.02)."
    )

    def fake_chat(_sys: str, _usr: str) -> str:
        return json.dumps(
            {
                "intervention": "finerenone",
                "comparator": "placebo",
                "outcome": "kidney failure",
                # Hallucinated population not verbatim in sentence -> must be dropped!
                "population": "diabetic chronic kidney disease adults",
            }
        )

    client = OllamaMedGemmaClient(chat_fn=fake_chat)
    tagger = MedGemmaPICOFieldTagger(client=client, fallback_to_rules=False)
    doc = _doc("mg_doc_1", sent)
    findings = extract_findings(doc, tagger)
    assert len(findings) == 1
    f = findings[0]
    assert f.intervention == "finerenone"
    assert f.comparator == "placebo"
    assert f.outcome == "kidney failure"
    assert f.population is None  # hallucinated phrase rejected!
    assert tagger.stats["llm_fields_rejected_ungrounded"] == 1

    # Mechanical provenance verifier MUST pass 100%
    res = Verifier({doc.doc_id: doc}).verify(f)
    assert res.ok, f"Verifier failed: {res.failed}"


def test_medgemma_nli_verifier_catches_arm_swap_and_wrong_outcome() -> None:
    sent = "Dapagliflozin reduced hospitalization for heart failure compared with placebo (HR 0.70, 95% CI 0.59-0.83, p<0.001)."
    doc = _doc("mg_doc_2", sent)
    f_ok = extract_findings(doc)[0].model_copy(
        update={
            "intervention": "Dapagliflozin",
            "comparator": "placebo",
            "outcome": "hospitalization for heart failure",
        }
    )
    f_swapped = f_ok.model_copy(update={"intervention": "placebo", "comparator": "Dapagliflozin"})

    def fake_nli(_sys: str, usr: str) -> str:
        if "intervention='placebo'" in usr:
            return json.dumps(
                {
                    "verdict": "contradicted",
                    "confidence": 0.96,
                    "reason": "Placebo is the reference comparator, not the active intervention.",
                }
            )
        return json.dumps(
            {
                "verdict": "entailed",
                "confidence": 0.95,
                "reason": "Sentence directly supports the extracted HR for dapagliflozin vs placebo.",
            }
        )

    nli = MedGemmaNLIVerifier(client=OllamaMedGemmaClient(chat_fn=fake_nli))
    j_ok = nli.judge(f_ok)
    j_bad = nli.judge(f_swapped)
    assert j_ok.entails is True and j_ok.verdict == "entailed"
    assert j_bad.entails is False and j_bad.verdict == "contradicted"


def test_config_and_doc_arm_inference_with_medgemma() -> None:
    cfg = Config(extraction=ExtractionConfig(tagger="medgemma", medgemma_model="medgemma2"))
    cfg.validate()
    tagger = make_tagger(cfg.extraction)
    assert isinstance(tagger, MedGemmaPICOFieldTagger)

    def fake_arm(_sys: str, _usr: str) -> str:
        return json.dumps({"intervention": "empagliflozin", "comparator": "placebo"})

    iv, cm = infer_document_arms_with_medgemma(
        "Empagliflozin in Heart Failure",
        "Patients were randomized to empagliflozin 10 mg or matching placebo.",
        OllamaMedGemmaClient(chat_fn=fake_arm),
    )
    assert (iv, cm) == ("empagliflozin", "placebo")
