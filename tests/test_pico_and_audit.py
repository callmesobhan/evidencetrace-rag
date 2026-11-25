"""Tests for ClinicalPICOFieldTagger, paper-arm binding, JATS table auditing, and corpus consistency audit."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from evidencetrace.cli import main as cli_main
from evidencetrace.config import Config, ExtractionConfig
from evidencetrace.extraction.extractor import extract_findings, make_tagger
from evidencetrace.extraction.fields import RuleFieldTagger
from evidencetrace.extraction.pico_binder import (
    ClinicalPICOFieldTagger,
    enrich_document_pico,
    infer_document_arms,
)
from evidencetrace.ingest.document import Document, Section
from evidencetrace.ingest.parsers import parse_file
from evidencetrace.schemas import Attribution
from evidencetrace.verification.audit import (
    audit_corpus,
    audit_paper_consistency,
    extract_jats_table_estimates,
)
from evidencetrace.verification.conflicts import detect_conflicts
from evidencetrace.verification.provenance import Verifier

ROOT = Path(__file__).resolve().parents[1]
PMC_DIR = ROOT / "data" / "raw" / "pmc"
FRESH_DIR = ROOT / "data" / "raw" / "fresh"


def _doc_from_sections(doc_id: str, title: str, sections: list[tuple[str, str]]) -> Document:
    parts: list[str] = []
    sec_objs: list[Section] = []
    pos = 0
    for name, body in sections:
        if parts:
            parts.append("\n\n")
            pos += 2
        start = pos
        parts.append(body)
        pos += len(body)
        sec_objs.append(Section(name=name, start=start, end=pos))
    return Document.from_text(doc_id, "".join(parts), title=title, sections=sec_objs)


def test_config_and_make_tagger_support_pico() -> None:
    cfg = Config(extraction=ExtractionConfig(tagger="pico"))
    cfg.validate()
    tagger = make_tagger(cfg.extraction)
    assert isinstance(tagger, ClinicalPICOFieldTagger)
    assert tagger.name == "pico-v2"


def test_clinical_pico_tagger_parses_real_trial_constructions_and_passes_verifier() -> None:
    text = (
        "Compared with placebo, semaglutide significantly reduced major adverse cardiovascular events "
        "(HR 0.80, 95% CI 0.72 to 0.90, p<0.001). "
        "The hazard ratio for all-cause mortality with empagliflozin versus placebo was 0.68 "
        "(95% CI 0.57 to 0.82, p<0.001). "
        "Kidney failure occurred in 42 of 300 patients in the finerenone and placebo groups "
        "(HR 0.63, 95% CI 0.42 to 0.95)."
    )
    doc = _doc_from_sections("trial_1", "Cardiometabolic Outcomes Trial", [("results", text)])
    tagger = ClinicalPICOFieldTagger()
    findings = extract_findings(doc, tagger)
    assert len(findings) == 3

    verifier = Verifier({doc.doc_id: doc})
    for f in findings:
        res = verifier.verify(f)
        assert res.ok, f"Provenance failed for {f}: {res.failed}"
        assert f.intervention is not None
        assert f.outcome is not None
        assert f.comparator is not None and f.comparator.lower() == "placebo"


def test_enrich_document_pico_binds_title_abstract_arms_to_own_results_and_activates_conflicts() -> None:
    doc_a = _doc_from_sections(
        "trial_a",
        "Efficacy and Safety of Vericiguat in Patients With Heart Failure",
        [
            ("abstract", "Patients were randomly assigned to receive vericiguat or placebo for 12 months."),
            ("results", "The hazard ratio for all-cause mortality was 0.72 (95% CI 0.58 to 0.89, p=0.002)."),
        ],
    )
    doc_b = _doc_from_sections(
        "trial_b",
        "Effect of Vericiguat vs Placebo on Survival in Advanced Heart Failure",
        [
            ("abstract", "A double-blind trial comparing vericiguat versus placebo."),
            ("results", "The hazard ratio for all-cause mortality was 1.38 (95% CI 1.10 to 1.73, p=0.005)."),
        ],
    )

    assert infer_document_arms(doc_a) == ("vericiguat", "placebo")
    assert infer_document_arms(doc_b) == ("Vericiguat", "Placebo")

    tagger = ClinicalPICOFieldTagger()
    fa = enrich_document_pico(doc_a, extract_findings(doc_a, tagger))
    fb = enrich_document_pico(doc_b, extract_findings(doc_b, tagger))
    assert fa[0].intervention == "vericiguat" and fa[0].outcome == "all-cause mortality"
    assert fb[0].intervention == "Vericiguat" and fb[0].outcome == "all-cause mortality"

    conflicts = detect_conflicts([*fa, *fb])
    assert any(c.kind.value == "direction" for c in conflicts)


def test_audit_paper_consistency_catches_ci_violation_and_abstract_results_mismatch() -> None:
    doc = _doc_from_sections(
        "bad_paper",
        "Trial of Drug X vs Placebo",
        [
            (
                "abstract",
                "Compared with placebo, Drug X reduced stroke (HR 0.65, 95% CI 0.50 to 0.85, p=0.002).",
            ),
            (
                "results",
                "Compared with placebo, Drug X reduced stroke (HR 0.78, 95% CI 0.50 to 0.85, p=0.002). "
                "For myocardial infarction, the odds ratio was 1.95 (95% CI 0.80 to 1.20, p=0.41).",
            ),
        ],
    )
    discs, _ = audit_paper_consistency(doc)
    kinds = {d.kind for d in discs}
    assert "CI_BOUNDS_VIOLATION" in kinds
    assert "ABSTRACT_RESULTS_MISMATCH" in kinds


def test_audit_paper_consistency_catches_jats_table_vs_prose_mismatch() -> None:
    xml = """<article>
      <front><article-meta><title-group><article-title>Test JATS Trial</article-title></title-group>
        <abstract><p>Drug X reduced mortality (HR 0.72, 95% CI 0.58 to 0.90, p=0.004).</p></abstract>
      </article-meta></front>
      <body>
        <sec><title>Results</title>
          <p>Drug X reduced mortality (HR 0.72, 95% CI 0.58 to 0.90, p=0.004).</p>
          <table-wrap id="tab2"><label>Table 2</label>
            <table>
              <thead><tr><th>Outcome</th><th>Hazard Ratio (95% CI)</th></tr></thead>
              <tbody>
                <tr><td>Mortality</td><td>0.81 (0.58-0.90)</td></tr>
                <tr><td>Broken row</td><td>2.40 (0.90-1.10)</td></tr>
              </tbody>
            </table>
          </table-wrap>
        </sec>
      </body>
    </article>"""
    ests = extract_jats_table_estimates("jats_test", xml)
    assert len(ests) == 2

    doc = _doc_from_sections(
        "jats_test",
        "Test JATS Trial",
        [("results", "Drug X reduced mortality (HR 0.72, 95% CI 0.58 to 0.90, p=0.004).")],
    )
    discs, _ = audit_paper_consistency(doc, xml_text=xml)
    kinds = {d.kind for d in discs}
    assert "PROSE_TABLE_MISMATCH" in kinds
    assert "CI_BOUNDS_VIOLATION" in kinds


def test_clean_paper_produces_zero_discrepancies() -> None:
    doc = _doc_from_sections(
        "clean_paper",
        "Clean Trial of Drug Y vs Placebo",
        [
            ("abstract", "Compared with placebo, Drug Y reduced stroke (HR 0.75, 95% CI 0.62 to 0.91, p=0.003)."),
            ("results", "Compared with placebo, Drug Y reduced stroke (HR 0.75, 95% CI 0.62 to 0.91, p=0.003)."),
        ],
    )
    discs, _ = audit_paper_consistency(doc)
    assert discs == []


@pytest.mark.skipif(not (PMC_DIR / "PMC12254891.xml").exists(), reason="committed PMC fixtures absent")
def test_real_pmc_papers_surface_verified_internal_discrepancies_and_boost_pico() -> None:
    real_files = [
        PMC_DIR / "PMC12254891.xml",
        PMC_DIR / "PMC12803603.xml",
        FRESH_DIR / "PMC12492051.xml",
        FRESH_DIR / "PMC8908069.xml",
    ]
    existing = [p for p in real_files if p.exists()]
    rep = audit_corpus(existing)
    by_doc = {(d.doc_id, d.kind) for d in rep.internal_discrepancies}
    assert ("PMC12254891", "ABSTRACT_RESULTS_MISMATCH") in by_doc
    assert ("PMC12803603", "CI_BOUNDS_VIOLATION") in by_doc
    if (FRESH_DIR / "PMC12492051.xml").exists():
        assert ("PMC12492051", "ABSTRACT_RESULTS_MISMATCH") in by_doc
    if (FRESH_DIR / "PMC8908069.xml").exists():
        assert ("PMC8908069", "PROSE_TABLE_MISMATCH") in by_doc

    # Verify ClinicalPICOFieldTagger + arm binding outperforms RuleFieldTagger on real PMC XMLs
    sample = sorted(PMC_DIR.glob("*.xml"))[:20]
    rt, pt = RuleFieldTagger(), ClinicalPICOFieldTagger()
    r_bound = p_bound = 0
    for fp in sample:
        doc = parse_file(fp)
        r_bound += sum(
            1 for f in extract_findings(doc, rt) if f.attribution is Attribution.OWN and f.intervention and f.outcome
        )
        p_bound += sum(
            1
            for f in enrich_document_pico(doc, extract_findings(doc, pt))
            if f.attribution is Attribution.OWN and f.intervention and f.outcome
        )
    assert p_bound > r_bound


def test_cli_audit_writes_json_report(tmp_path: Path) -> None:
    paper = tmp_path / "trial.txt"
    paper.write_text(
        "Abstract\nCompared with placebo, Drug Z reduced stroke (HR 0.60, 95% CI 0.45 to 0.80, p=0.001).\n\n"
        "Results\nCompared with placebo, Drug Z reduced stroke (HR 0.70, 95% CI 0.45 to 0.80, p=0.001).\n",
        encoding="utf-8",
    )
    out = tmp_path / "audit.json"
    rc = cli_main(["audit", str(paper), "--json", "--out", str(out)])
    assert rc == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["summary"]["documents"] == 1
    assert payload["summary"]["internal_discrepancies"] >= 1
    assert payload["internal_discrepancies"][0]["kind"] == "ABSTRACT_RESULTS_MISMATCH"
