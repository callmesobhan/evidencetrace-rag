"""Real-paper A/B quantitative gain audit: RuleFieldTagger vs pico-v2 vs live MedGemma 2 (Ollama).

Evaluates two real gains on committed CC BY 4.0 PMC clinical trials (`data/raw/pmc/`):
  1. Offset-locked PICO binding rate (intervention + outcome), mechanical `Verifier` pass rate,
     and cross-study conflict activation across multi-trial cardiometabolic PMC papers.
  2. Semantic NLI verification accuracy (MedGemmaNLIVerifier vs mechanical provenance alone) on
     true extracted findings vs adversarial traps (swapped arms, wrong-outcome binding, negation).

Usage:
    python scripts/audit_medgemma_gain.py --model medgemma2 --max-papers 15 --out reports/medgemma_audit.json
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from evidencetrace.config import ConflictConfig
from evidencetrace.extraction.extractor import extract_findings
from evidencetrace.extraction.fields import RuleFieldTagger
from evidencetrace.extraction.medgemma_tagger import (
    MedGemmaPICOFieldTagger,
    OllamaMedGemmaClient,
    infer_document_arms_with_medgemma,
)
from evidencetrace.extraction.pico_binder import ClinicalPICOFieldTagger, enrich_document_pico
from evidencetrace.ingest.document import Document, Section
from evidencetrace.ingest.parsers import parse_file
from evidencetrace.schemas import Attribution
from evidencetrace.verification.conflicts import detect_conflicts
from evidencetrace.verification.entailment import MedGemmaNLIVerifier
from evidencetrace.verification.provenance import Verifier

ROOT = Path(__file__).resolve().parents[1]
PMC_DIR = ROOT / "data" / "raw" / "pmc"


def _select_multi_trial_papers(max_papers: int) -> list[Path]:
    """Select real PMC papers prioritizing shared-drug clinical trials (empagliflozin/dapagliflozin/etc.)."""
    all_xml = sorted(PMC_DIR.glob("*.xml"))
    priority_terms = ("empagliflozin", "dapagliflozin", "semaglutide", "finerenone", "metformin")
    prioritized: list[Path] = []
    rest: list[Path] = []
    for p in all_xml:
        head = p.read_text(encoding="utf-8-sig", errors="ignore")[:6000].lower()
        if any(t in head for t in priority_terms):
            prioritized.append(p)
        else:
            rest.append(p)
    return (prioritized + rest)[:max_papers]


def _run_nli_adversarial_suite(client: OllamaMedGemmaClient) -> dict:
    """Test MedGemmaNLIVerifier on 8 paired cases where mechanical provenance passes ALL 8 (4 true + 4 traps)."""
    cases = [
        # 4 TRUE entailed findings
        (
            "true_basic",
            True,
            "Compared with placebo, empagliflozin significantly reduced cardiovascular death (HR 0.62, 95% CI 0.49 to 0.77, p<0.001).",
            {"intervention": "empagliflozin", "comparator": "placebo", "outcome": "cardiovascular death"},
        ),
        (
            "true_null_effect",
            True,
            "Dapagliflozin did not significantly change stroke incidence versus placebo (HR 0.96, 95% CI 0.78 to 1.18, p=0.71).",
            {"intervention": "Dapagliflozin", "comparator": "placebo", "outcome": "stroke incidence"},
        ),
        (
            "true_md",
            True,
            "Semaglutide lowered HbA1c compared with sitagliptin (mean difference -0.9%, 95% CI -1.1 to -0.7, p<0.001).",
            {"intervention": "Semaglutide", "comparator": "sitagliptin", "outcome": "HbA1c"},
        ),
        (
            "true_renal",
            True,
            "Finerenone reduced kidney failure relative to placebo (HR 0.63, 95% CI 0.42 to 0.95, p=0.02).",
            {"intervention": "Finerenone", "comparator": "placebo", "outcome": "kidney failure"},
        ),
        # 4 ADVERSARIAL TRAPS (all strings and numbers literally appear in the span, so mechanical Verifier PASSES!)
        (
            "trap_swapped_arms",
            False,
            "Compared with placebo, empagliflozin significantly reduced cardiovascular death (HR 0.62, 95% CI 0.49 to 0.77, p<0.001).",
            {"intervention": "placebo", "comparator": "empagliflozin", "outcome": "cardiovascular death"},
        ),
        (
            "trap_wrong_outcome_same_sentence",
            False,
            "Empagliflozin had no effect on stroke (HR 1.02, 95% CI 0.84 to 1.24) but significantly reduced heart failure hospitalization (HR 0.65, 95% CI 0.50 to 0.85).",
            {"intervention": "Empagliflozin", "comparator": None, "outcome": "heart failure hospitalization"},  # bound to HR 1.02 (first candidate = stroke!)
        ),
        (
            "trap_swapped_arms_active_control",
            False,
            "Semaglutide lowered HbA1c compared with sitagliptin (mean difference -0.9%, 95% CI -1.1 to -0.7, p<0.001).",
            {"intervention": "sitagliptin", "comparator": "Semaglutide", "outcome": "HbA1c"},
        ),
        (
            "trap_wrong_arm_subgroup",
            False,
            "Among patients without diabetes, dapagliflozin lowered worsening heart failure (HR 0.73, 95% CI 0.60 to 0.88), whereas placebo had higher event rates in diabetes.",
            {"intervention": "placebo", "comparator": "dapagliflozin", "outcome": "worsening heart failure"},
        ),
    ]

    nli = MedGemmaNLIVerifier(client=client)
    mech_correct = 0
    nli_correct = 0
    details = []
    for cid, expected, sent, slots in cases:
        doc = Document.from_text(cid, sent, title=cid, sections=[Section(name="results", start=0, end=len(sent))])
        f = extract_findings(doc)[0].model_copy(update=slots)
        mech_ok = Verifier({doc.doc_id: doc}).verify(f).ok
        mech_correct += int(mech_ok == expected)
        j = nli.judge(f)
        nli_correct += int(j.entails == expected)
        details.append(
            {
                "case_id": cid,
                "expected": expected,
                "mechanical_verifier_ok": mech_ok,
                "medgemma_nli_entails": j.entails,
                "verdict": j.verdict,
                "confidence": j.confidence,
                "reason": j.reason,
            }
        )
    return {
        "total_cases": len(cases),
        "mechanical_verifier_accuracy": round(mech_correct / len(cases), 4),
        "medgemma_nli_accuracy": round(nli_correct / len(cases), 4),
        "details": details,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="medgemma2")
    ap.add_argument("--base-url", default="http://127.0.0.1:11434")
    ap.add_argument("--max-papers", type=int, default=12)
    ap.add_argument("--max-findings-per-paper", type=int, default=10)
    ap.add_argument("--out", default="reports/medgemma_gain_audit.json")
    args = ap.parse_args()

    files = _select_multi_trial_papers(args.max_papers)
    docs = [parse_file(fp) for fp in files]
    client = OllamaMedGemmaClient(model=args.model, base_url=args.base_url)

    t0 = time.perf_counter()
    rt = RuleFieldTagger()
    pt = ClinicalPICOFieldTagger()
    mt = MedGemmaPICOFieldTagger(client=client, fallback_to_rules=True)

    results: dict[str, dict] = {}
    for label, tagger, use_arm_enrich in (
        ("rules_m1", rt, False),
        ("pico_v2", pt, True),
        ("medgemma2_span_locked", mt, True),
    ):
        t_start = time.perf_counter()
        all_own = []
        verified_ok = 0
        raw_total = 0
        for doc in docs:
            fs = [f for f in extract_findings(doc, tagger) if f.attribution is Attribution.OWN]
            fs = fs[: args.max_findings_per_paper]
            verifier = Verifier({doc.doc_id: doc})
            for f in fs:
                raw_total += 1
                if verifier.verify(f).ok:
                    verified_ok += 1
            if use_arm_enrich:
                fs = enrich_document_pico(doc, fs)
                if label == "medgemma2_span_locked":
                    need_arm = any(f.outcome and not f.intervention for f in fs)
                    if need_arm:
                        abstract = next(
                            (doc.text[s.start : min(s.end, s.start + 1800)] for s in doc.sections if s.name == "abstract"),
                            "",
                        )
                        iv, cm = infer_document_arms_with_medgemma(doc.title, abstract, client)
                        if iv:
                            fs = [
                                f.model_copy(
                                    update={
                                        **({"intervention": iv} if not f.intervention else {}),
                                        **({"comparator": cm} if not f.comparator and cm else {}),
                                    }
                                )
                                if f.outcome
                                else f
                                for f in fs
                            ]
            all_own.extend(fs)

        has_int = sum(1 for f in all_own if f.intervention)
        has_out = sum(1 for f in all_own if f.outcome)
        has_both = sum(1 for f in all_own if f.intervention and f.outcome)
        conflicts = detect_conflicts(all_own, ConflictConfig())
        results[label] = {
            "papers": len(docs),
            "own_findings": len(all_own),
            "intervention_bound": has_int,
            "outcome_bound": has_out,
            "pico_both_bound": has_both,
            "pico_fill_rate_pct": round(100.0 * has_both / max(1, len(all_own)), 2),
            "mechanical_verifier_pass_pct": round(100.0 * verified_ok / max(1, raw_total), 2),
            "cross_study_conflicts": len(conflicts),
            "elapsed_sec": round(time.perf_counter() - t_start, 2),
        }

    nli_report = _run_nli_adversarial_suite(client)
    payload = {
        "model": args.model,
        "papers_audited": [d.doc_id for d in docs],
        "extraction_comparison": results,
        "medgemma_tagger_stats": mt.stats,
        "nli_adversarial_audit": nli_report,
        "total_elapsed_sec": round(time.perf_counter() - t0, 2),
    }

    out_path = ROOT / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
