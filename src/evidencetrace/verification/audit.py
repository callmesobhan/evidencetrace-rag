"""Within-paper consistency auditor (Abstract vs Results vs JATS Tables) and corpus conflict audit.

Even paid evidence platforms (Elicit, Scite, Covidence, DistillerSR, Laser AI) do not perform
deterministic, offset-verified numeric consistency auditing inside and across clinical trial papers:
  1. ``CI_BOUNDS_VIOLATION``: reported point estimate lies outside its own reported 95% CI
     (or lower bound >= upper bound) — catches real published typos deterministically.
  2. ``ABSTRACT_RESULTS_MISMATCH``: same paper reports a different value or CI for the same
     metric & outcome in its Abstract vs its Results section.
  3. ``PROSE_TABLE_MISMATCH``: JATS XML ``<table-wrap>`` cell reports a different estimate or CI
     than the paper's prose for the same metric & row/outcome label.
  4. Cross-study quantitative conflicts (DIRECTION / MAGNITUDE / SIGNIFICANCE) activated on real
     papers via ``ClinicalPICOFieldTagger`` + paper-arm binding.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from evidencetrace.config import ConflictConfig
from evidencetrace.extraction.candidates import find_effect_candidates
from evidencetrace.extraction.extractor import dedupe, extract_findings
from evidencetrace.extraction.pico_binder import ClinicalPICOFieldTagger, enrich_document_pico
from evidencetrace.ingest.document import Document
from evidencetrace.ingest.parsers import SUPPORTED, parse_file
from evidencetrace.schemas import Attribution, Conflict, Finding, Metric
from evidencetrace.textnorm import jaccard, tokenize
from evidencetrace.verification.conflicts import detect_conflicts


@dataclass(frozen=True)
class TableEstimate:
    """One quantitative estimate extracted directly from a JATS XML <table-wrap> cell."""

    doc_id: str
    table_label: str
    row_label: str
    col_label: str
    metric: Metric
    value: float
    ci_low: float | None
    ci_high: float | None
    p_value: float | None
    cell_text: str


@dataclass(frozen=True)
class InternalDiscrepancy:
    """One deterministic numeric or statistical inconsistency inside a single paper."""

    doc_id: str
    kind: Literal["CI_BOUNDS_VIOLATION", "ABSTRACT_RESULTS_MISMATCH", "PROSE_TABLE_MISMATCH"]
    severity: Literal["high", "medium"]
    metric: str
    explanation: str
    source_a: str
    quote_a: str
    source_b: str = ""
    quote_b: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "doc_id": self.doc_id,
            "kind": self.kind,
            "severity": self.severity,
            "metric": self.metric,
            "explanation": self.explanation,
            "source_a": self.source_a,
            "quote_a": self.quote_a,
            "source_b": self.source_b,
            "quote_b": self.quote_b,
        }


@dataclass
class CorpusAuditReport:
    """Full corpus-level audit: PICO fill rate, cross-trial conflicts, and within-paper discrepancies."""

    documents: int
    own_findings: int
    pico_complete_findings: int
    table_estimates: int
    cross_study_conflicts: list[Conflict] = field(default_factory=list)
    internal_discrepancies: list[InternalDiscrepancy] = field(default_factory=list)

    @property
    def pico_fill_rate(self) -> float:
        return self.pico_complete_findings / self.own_findings if self.own_findings else 0.0

    def to_dict(self) -> dict:
        return {
            "summary": {
                "documents": self.documents,
                "own_findings": self.own_findings,
                "pico_complete_findings": self.pico_complete_findings,
                "pico_fill_rate": round(self.pico_fill_rate, 4),
                "table_estimates": self.table_estimates,
                "cross_study_conflicts": len(self.cross_study_conflicts),
                "internal_discrepancies": len(self.internal_discrepancies),
            },
            "cross_study_conflicts": [c.model_dump() for c in self.cross_study_conflicts],
            "internal_discrepancies": [d.to_dict() for d in self.internal_discrepancies],
        }

    def to_markdown(self) -> str:
        lines = [
            "# EvidenceTrace Scientific Corpus Audit",
            "",
            f"- **Documents audited:** {self.documents}",
            f"- **Own quantitative findings:** {self.own_findings}",
            f"- **Findings with intervention + outcome bound:** {self.pico_complete_findings} ({self.pico_fill_rate:.1%})",
            f"- **JATS table estimates parsed:** {self.table_estimates}",
            f"- **Cross-study quantitative conflicts detected:** {len(self.cross_study_conflicts)}",
            f"- **Within-paper internal discrepancies detected:** {len(self.internal_discrepancies)}",
            "",
            "## Within-Paper Numeric & Statistical Discrepancies",
            "",
        ]
        if not self.internal_discrepancies:
            lines.append("No within-paper discrepancies found.")
        else:
            for d in self.internal_discrepancies[:30]:
                lines.append(f"- **[{d.severity.upper()}] `{d.doc_id}` `{d.kind}` ({d.metric})**: {d.explanation}")
                lines.append(f"  - A ({d.source_a}): `{d.quote_a[:160]}`")
                if d.quote_b:
                    lines.append(f"  - B ({d.source_b}): `{d.quote_b[:160]}`")
        lines += ["", "## Cross-Study Quantitative Conflicts", ""]
        if not self.cross_study_conflicts:
            lines.append("No cross-study conflicts detected.")
        else:
            for c in self.cross_study_conflicts[:30]:
                lines.append(f"- **[{c.severity.upper()}] `{c.kind.value.upper()}`**: {c.explanation}")
        return "\n".join(lines) + "\n"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _cell_text(el: ET.Element) -> str:
    return " ".join("".join(el.itertext()).split())


_BARE_EST_CI = re.compile(
    r"(?P<val>-?\d+(?:\.\d+)?)\s*\(\s*(?P<lo>-?\d+(?:\.\d+)?)\s*(?:to|,|[-–—])\s*(?P<hi>-?\d+(?:\.\d+)?)\s*\)"
)
# Direct prose scan for explicit "<metric> ... <val> (95% CI <lo> to <hi>)" because
# find_effect_candidates intentionally strips malformed CIs rather than surfacing source typos.
_PROSE_EXPLICIT_CI = re.compile(
    r"\b(?P<metric>hazard\s+ratio|odds\s+ratio|risk\s+ratio|relative\s+risk|"
    r"incidence\s+rate\s+ratio|mean\s+difference|risk\s+difference|"
    r"aHR|aOR|aRR|HR|OR|RR|IRR|SMD|MD|RD)\b"
    r"(?:\s*(?:was|were|is|=|:|of))?\s+"
    r"(?P<val>[-\u2212]?\d+(?:\.\d+)?)\s*"
    r"(?:\(\s*|,\s*)(?:9[059](?:\.\d+)?%\s*)?(?:CI|confidence\s+interval|CrI|credible\s+interval)"
    r"[:,]?\s*(?P<lo>[-\u2212]?\d+(?:\.\d+)?)\s*(?:to|,|[-–—])\s*(?P<hi>[-\u2212]?\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_HEADER_METRIC: tuple[tuple[re.Pattern[str], Metric], ...] = (
    (re.compile(r"\b(?:hazard\s+ratio|HR|aHR)\b", re.I), Metric.HR),
    (re.compile(r"\b(?:odds\s+ratio|OR|aOR)\b", re.I), Metric.OR),
    (re.compile(r"\b(?:risk\s+ratio|relative\s+risk|RR|aRR)\b", re.I), Metric.RR),
    (re.compile(r"\b(?:incidence\s+rate\s+ratio|IRR)\b", re.I), Metric.IRR),
    (re.compile(r"\b(?:standardi[sz]ed\s+mean\s+difference|SMD)\b", re.I), Metric.SMD),
    (re.compile(r"\b(?:mean\s+difference|MD)\b", re.I), Metric.MD),
    (re.compile(r"\b(?:risk\s+difference|RD)\b", re.I), Metric.RD),
)


def _metric_from_header(text: str) -> Metric | None:
    for pat, metric in _HEADER_METRIC:
        if pat.search(text):
            return metric
    return None


def extract_jats_table_estimates(doc_id: str, xml_text: str) -> list[TableEstimate]:
    """Parse JATS XML <table-wrap> tables to extract effect sizes & 95% CIs with row/col labels."""
    if "<!ENTITY" in xml_text:
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    out: list[TableEstimate] = []
    for tw in root.iter():
        if _local(tw.tag) != "table-wrap":
            continue
        lbl_el = tw.find("label")
        t_label = _cell_text(lbl_el) if lbl_el is not None else (tw.get("id") or "Table")
        table = next((el for el in tw.iter() if _local(el.tag) == "table"), None)
        if table is None:
            continue

        headers: list[str] = []
        thead = next((el for el in table if _local(el.tag) == "thead"), None)
        if thead is not None:
            h_rows = [r for r in thead if _local(r.tag) == "tr"]
            if h_rows:
                headers = [_cell_text(c) for c in h_rows[-1] if _local(c.tag) in ("th", "td")]

        tbody = next((el for el in table if _local(el.tag) == "tbody"), None)
        if tbody is None:
            continue
        for tr in tbody:
            if _local(tr.tag) != "tr":
                continue
            cells = [_cell_text(c) for c in tr if _local(c.tag) in ("td", "th")]
            if len(cells) < 2:
                continue
            row_label = cells[0]
            for j, cell in enumerate(cells[1:], start=1):
                col_label = headers[j] if j < len(headers) else f"col_{j}"
                # First try explicit metric parser on the cell
                cands = find_effect_candidates(cell, 0)
                if cands:
                    for c in cands:
                        out.append(
                            TableEstimate(
                                doc_id=doc_id,
                                table_label=t_label,
                                row_label=row_label,
                                col_label=col_label,
                                metric=c.metric,
                                value=c.value,
                                ci_low=c.ci_low,
                                ci_high=c.ci_high,
                                p_value=c.p_value,
                                cell_text=cell,
                            )
                        )
                    continue
                # Otherwise infer metric from column header (e.g. "HR (95% CI)" -> cell "0.78 (0.64-0.95)")
                col_metric = _metric_from_header(col_label)
                if col_metric is None:
                    continue
                m = _BARE_EST_CI.search(cell)
                if not m:
                    continue
                val, lo, hi = float(m.group("val")), float(m.group("lo")), float(m.group("hi"))
                if col_metric.is_ratio and (val <= 0 or lo <= 0 or hi <= 0):
                    continue
                if lo <= hi:
                    out.append(
                        TableEstimate(
                            doc_id=doc_id,
                            table_label=t_label,
                            row_label=row_label,
                            col_label=col_label,
                            metric=col_metric,
                            value=val,
                            ci_low=lo,
                            ci_high=hi,
                            p_value=None,
                            cell_text=cell,
                        )
                    )
    return out


def _close(a: float, b: float, *, abs_tol: float = 0.015, rel_tol: float = 0.015) -> bool:
    return abs(a - b) <= max(abs_tol, rel_tol * max(abs(a), abs(b)))


def _ci_contains_value(val: float, lo: float, hi: float) -> bool:
    # Allow 1-ULP rounding slack (0.015) on published 2-decimal statistics
    return (lo - 0.015) <= val <= (hi + 0.015)


def audit_paper_consistency(
    doc: Document,
    *,
    raw_findings: list[Finding] | None = None,
    xml_text: str | None = None,
) -> tuple[list[InternalDiscrepancy], list[TableEstimate]]:
    """Audit a single paper for self-contradictions across its own sentences, Abstract/Results, and tables."""
    tagger = ClinicalPICOFieldTagger()
    # Must run WITHOUT deduplication so both Abstract and Results copies remain visible!
    findings = raw_findings if raw_findings is not None else extract_findings(doc, tagger, dedupe_findings=False)
    own = [f for f in findings if f.attribution is Attribution.OWN]
    discrepancies: list[InternalDiscrepancy] = []

    # 1. Mathematical self-consistency: point estimate MUST lie inside its own reported CI
    seen_ci_viol: set[tuple[int, float, float, float]] = set()
    for f in own:
        if f.ci is not None and not _ci_contains_value(f.value, f.ci.low, f.ci.high):
            key = (f.span.start, f.value, f.ci.low, f.ci.high)
            if key not in seen_ci_viol:
                seen_ci_viol.add(key)
                discrepancies.append(
                    InternalDiscrepancy(
                        doc_id=doc.doc_id,
                        kind="CI_BOUNDS_VIOLATION",
                        severity="high",
                        metric=f.metric.value,
                        explanation=(
                            f"Reported {f.metric.value} = {f.value:g} lies outside its own reported "
                            f"CI [{f.ci.low:g}, {f.ci.high:g}]."
                        ),
                        source_a=f"{f.span.citation} ({f.span.section})",
                        quote_a=f.span.text,
                    )
                )
        # Also scan raw sentence text for explicit labelled CIs that candidates.py silently stripped as malformed
        for m in _PROSE_EXPLICIT_CI.finditer(f.span.text):
            val = float(m.group("val").replace("\u2212", "-"))
            lo = float(m.group("lo").replace("\u2212", "-"))
            hi = float(m.group("hi").replace("\u2212", "-"))
            if lo > hi or not _ci_contains_value(val, lo, hi):
                key = (f.span.start, val, lo, hi)
                if key not in seen_ci_viol:
                    seen_ci_viol.add(key)
                    met = _metric_from_header(m.group("metric"))
                    met_label = met.value if met else m.group("metric").upper()
                    discrepancies.append(
                        InternalDiscrepancy(
                            doc_id=doc.doc_id,
                            kind="CI_BOUNDS_VIOLATION",
                            severity="high",
                            metric=met_label,
                            explanation=(
                                f"Reported {met_label} = {val:g} lies outside its own reported "
                                f"CI [{lo:g}, {hi:g}]."
                            ),
                            source_a=f"{f.span.citation} ({f.span.section})",
                            quote_a=f.span.text,
                        )
                    )

    # 2. Abstract vs Results discrepancy check (same metric + strong outcome/context overlap,
    #    matching one half of the statistic or outcome while disagreeing on point or CI bounds)
    abstract_f = [f for f in own if f.span.section == "abstract" and f.ci is not None]
    results_f = [f for f in own if f.span.section == "results" and f.ci is not None]

    for fa in abstract_f:
        assert fa.ci is not None
        # If an exact match exists in Results, this abstract finding is consistent
        if any(
            fr.metric == fa.metric
            and fr.ci is not None
            and _close(fr.value, fa.value)
            and _close(fr.ci.low, fa.ci.low)
            and _close(fr.ci.high, fa.ci.high)
            for fr in results_f
        ):
            continue
        # Look for a Results finding with the SAME outcome & metric (or identical CI bounds / identical value)
        for fr in results_f:
            if fr.metric != fa.metric or fr.ci is None:
                continue
            same_outcome = (
                bool(fa.outcome and fr.outcome)
                and jaccard(tokenize(fa.outcome), tokenize(fr.outcome)) >= 0.6
            )
            same_ci = _close(fa.ci.low, fr.ci.low) and _close(fa.ci.high, fr.ci.high)
            same_val = _close(fa.value, fr.value)
            clause_ov = jaccard(tokenize(fa.clause or fa.span.text), tokenize(fr.clause or fr.span.text))
            if (same_ci and not same_val) or (same_outcome and clause_ov >= 0.45 and (not same_val or not same_ci)):
                discrepancies.append(
                    InternalDiscrepancy(
                        doc_id=doc.doc_id,
                        kind="ABSTRACT_RESULTS_MISMATCH",
                        severity="high" if not same_val else "medium",
                        metric=fa.metric.value,
                        explanation=(
                            f"Abstract reports {fa.brief()} while Results reports {fr.brief()} "
                            f"for matching {fa.outcome or 'context'}."
                        ),
                        source_a=f"{fa.span.citation} (abstract)",
                        quote_a=fa.span.text,
                        source_b=f"{fr.span.citation} (results)",
                        quote_b=fr.span.text,
                    )
                )
                break

    # 3. JATS Table vs Prose check
    table_ests = extract_jats_table_estimates(doc.doc_id, xml_text) if xml_text else []
    for te in table_ests:
        if te.ci_low is not None and te.ci_high is not None and not _ci_contains_value(te.value, te.ci_low, te.ci_high):
            discrepancies.append(
                InternalDiscrepancy(
                    doc_id=doc.doc_id,
                    kind="CI_BOUNDS_VIOLATION",
                    severity="high",
                    metric=te.metric.value,
                    explanation=(
                        f"{te.table_label} row '{te.row_label}' reports {te.metric.value} = {te.value:g} "
                        f"outside its own CI [{te.ci_low:g}, {te.ci_high:g}]."
                    ),
                    source_a=f"{doc.doc_id} {te.table_label} [{te.row_label} | {te.col_label}]",
                    quote_a=te.cell_text,
                )
            )
        # Check if prose has an identical CI or high row-label match with a conflicting point estimate
        if te.ci_low is None or te.ci_high is None:
            continue
        row_toks = tokenize(te.row_label)
        if not row_toks:
            continue
        prose_matches = [f for f in own if f.metric == te.metric and f.ci is not None]
        if any(
            f.ci is not None
            and _close(f.value, te.value)
            and _close(f.ci.low, te.ci_low)
            and _close(f.ci.high, te.ci_high)
            for f in prose_matches
        ):
            continue
        for f in prose_matches:
            assert f.ci is not None
            same_ci = _close(f.ci.low, te.ci_low) and _close(f.ci.high, te.ci_high)
            out_toks = tokenize(f.outcome) if f.outcome else set()
            same_row = bool(out_toks) and jaccard(row_toks, out_toks) >= 0.65
            if same_ci and not _close(f.value, te.value):
                discrepancies.append(
                    InternalDiscrepancy(
                        doc_id=doc.doc_id,
                        kind="PROSE_TABLE_MISMATCH",
                        severity="high",
                        metric=te.metric.value,
                        explanation=(
                            f"Prose reports {f.brief()} while {te.table_label} ('{te.row_label}') reports "
                            f"{te.metric.value} {te.value:g} ({te.ci_low:g}-{te.ci_high:g}) with identical CI."
                        ),
                        source_a=f"{f.span.citation} ({f.span.section})",
                        quote_a=f.span.text,
                        source_b=f"{doc.doc_id} {te.table_label} [{te.row_label} | {te.col_label}]",
                        quote_b=te.cell_text,
                    )
                )
                break
            if same_row and _close(f.value, te.value) and not same_ci and abs(f.ci.high - te.ci_high) > 0.05:
                discrepancies.append(
                    InternalDiscrepancy(
                        doc_id=doc.doc_id,
                        kind="PROSE_TABLE_MISMATCH",
                        severity="medium",
                        metric=te.metric.value,
                        explanation=(
                            f"Prose reports {f.brief()} while {te.table_label} ('{te.row_label}') reports "
                            f"{te.metric.value} {te.value:g} ({te.ci_low:g}-{te.ci_high:g})."
                        ),
                        source_a=f"{f.span.citation} ({f.span.section})",
                        quote_a=f.span.text,
                        source_b=f"{doc.doc_id} {te.table_label} [{te.row_label} | {te.col_label}]",
                        quote_b=te.cell_text,
                    )
                )
                break

    return discrepancies, table_ests


def audit_corpus(
    paths: list[Path | str],
    *,
    conflict_cfg: ConflictConfig | None = None,
    tagger: Any | None = None,
    medgemma_client: Any | None = None,
) -> CorpusAuditReport:
    """Run full PICO-bound cross-study conflict detection + within-paper discrepancy audit on a corpus."""
    files: list[Path] = []
    for p in map(Path, paths):
        files += sorted(q for q in p.rglob("*") if q.suffix.lower() in SUPPORTED) if p.is_dir() else [p]

    active_tagger = tagger or ClinicalPICOFieldTagger()
    all_own_deduped: list[Finding] = []
    all_discrepancies: list[InternalDiscrepancy] = []
    total_table_ests = 0

    for fp in files:
        doc = parse_file(fp)
        xml_text = fp.read_text(encoding="utf-8-sig") if fp.suffix.lower() == ".xml" else None
        raw_f = extract_findings(doc, active_tagger, dedupe_findings=False)
        discs, t_ests = audit_paper_consistency(doc, raw_findings=raw_f, xml_text=xml_text)
        all_discrepancies.extend(discs)
        total_table_ests += len(t_ests)

        deduped = dedupe(raw_f)
        enriched = enrich_document_pico(doc, deduped)
        if medgemma_client is not None:
            from evidencetrace.extraction.medgemma_tagger import infer_document_arms_with_medgemma

            need_arm = any(
                f.attribution is Attribution.OWN and f.outcome and not f.intervention for f in enriched
            )
            if need_arm:
                abstract = ""
                for sec in doc.sections:
                    if sec.name == "abstract":
                        abstract = doc.text[sec.start : min(sec.end, sec.start + 2200)]
                        break
                mg_int, mg_cmp = infer_document_arms_with_medgemma(doc.title, abstract, medgemma_client)
                if mg_int:
                    enriched = [
                        f.model_copy(
                            update={
                                **({"intervention": mg_int} if not f.intervention else {}),
                                **({"comparator": mg_cmp} if not f.comparator and mg_cmp else {}),
                            }
                        )
                        if f.attribution is Attribution.OWN and f.outcome
                        else f
                        for f in enriched
                    ]
        all_own_deduped.extend(f for f in enriched if f.attribution is Attribution.OWN)

    cfg = conflict_cfg or ConflictConfig()
    conflicts = detect_conflicts(all_own_deduped, cfg)
    pico_complete = sum(1 for f in all_own_deduped if f.intervention and f.outcome)
    return CorpusAuditReport(
        documents=len(files),
        own_findings=len(all_own_deduped),
        pico_complete_findings=pico_complete,
        table_estimates=total_table_ests,
        cross_study_conflicts=conflicts,
        internal_discrepancies=all_discrepancies,
    )
