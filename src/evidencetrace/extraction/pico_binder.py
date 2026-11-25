"""High-recall offset-locked clinical PICO field binder for real published trial prose.

``RuleFieldTagger`` in ``fields.py`` is kept frozen as the M1 baseline, but only fills ~10% of
intervention/outcome pairs on real PMC clinical trials—leaving cross-study conflict detection
dormant. ``ClinicalPICOFieldTagger`` covers real biomedical syntax (passive/prepositional
constructions, leading "Compared with...", "HR for <outcome> with <drug> vs <comparator>",
"treatment with <drug> reduced <outcome>", "<outcome> occurred in ... in the <drug> and <cmp>
groups", and title/abstract trial-arm inheritance for drug-omitted Results sentences), while
guaranteeing that every returned field is copied verbatim from canonical text (never generated).
"""

from __future__ import annotations

import re

from evidencetrace.extraction.fields import Fields, RuleFieldTagger
from evidencetrace.ingest.document import Document
from evidencetrace.schemas import Finding

_BAD_FIELD = re.compile(
    r"[\[\]()%=<>]|"
    r"\b(?:was|were|is|are|be|been|being|had|has|have|which|that|this|these|those|"
    r"however|whereas|although|significantly|respectively|table|figure|supplementary|"
    r"hazard\s+ratio|odds\s+ratio|risk\s+ratio|relative\s+risk|mean\s+difference|"
    r"risk\s+difference|confidence\s+interval|randomized\s+clinical\s+trial|study\s+comparing|"
    r"without|with|between|within|during|after|before|among|patients|participants|subjects|"
    r"intervention|treatment|therapy|control|group|groups|arm|arms)\b",
    re.IGNORECASE,
)

# Standalone generic words that shouldn't be the *entire* intervention/comparator/outcome
_GENERIC_ONLY = re.compile(
    r"^(?:the|a|an|all|any|both|each|other|same|similar|total|mean|median|overall|primary|"
    r"secondary|composite|clinical|event|events|outcome|outcomes|endpoint|endpoints|"
    r"result|results|finding|findings|analysis|analyses|data|time|year|years|month|months|"
    r"day|days|week|weeks|baseline|follow-up|change|changes|difference|differences|"
    r"ratio|ratios|rate|rates|risk|score|scores|level|levels|index|factor|factors|"
    r"subgroup|subgroups|cohort|population|sample|trial|trials|study|studies|soc)$",
    re.IGNORECASE,
)

# Comparator patterns ("compared with placebo", "vs. standard care", "versus control")
_COMP_RE = re.compile(
    r"(?:compared\s+(?:with|to)|versus|vs\.?|relative\s+to)\s+(?:the\s+)?(?P<cmp>[A-Za-z0-9][A-Za-z0-9\s\-/+]{1,50}?)"
    r"(?=[,.;:()]|\s+(?:in|among|for|on|at|over|during|after|with|was|were|had|did|and\s+(?:had|was|were|reduced|increased))|$)",
    re.IGNORECASE,
)

# Leading comparator: "Compared with placebo, semaglutide reduced MACE ..."
_LEAD_CMP_SVO = re.compile(
    r"^(?:(?:In|Among)\s+(?P<pop>[^,;]{3,70}),\s+)?"
    r"(?:Compared\s+(?:with|to)|Versus|Vs\.?|Relative\s+to)\s+(?P<cmp>[^,;()]{2,55}?),\s+"
    r"(?:treatment\s+with\s+|use\s+of\s+)?(?P<int>[A-Za-z0-9][^,;()]{1,55}?)\s+"
    r"(?:(?:did|does|do)\s+not\s+(?:significantly\s+)?(?:reduce|lower|decrease|increase|improve|affect|change)"
    r"|(?:was|were)\s+associated\s+with\s+(?:a\s+)?(?:significantly\s+)?(?:lower|reduced|higher|increased|greater|decreased|improved)"
    r"|(?:significantly\s+|markedly\s+|modestly\s+)?(?:reduced|lowered|decreased|increased|improved|raised|worsened|prevented)"
    r"|had\s+no\s+(?:significant\s+)?(?:effect|impact)\s+on)\s+"
    r"(?:the\s+)?(?:(?:risk|rate|rates|incidence|hazard|odds|composite)\s+of\s+)?"
    r"(?P<out>[^,;()]{2,80}?)\s*(?:[(,;.]|$)",
    re.IGNORECASE,
)

# Prepositional metric pattern:
# "hazard ratio [at year 2] [versus placebo] for [time to / change from baseline in] <outcome> [with <int>] [vs <cmp>] was 0.80"
_METRIC_PREP = re.compile(
    r"(?:adjusted\s+|unadjusted\s+|pooled\s+|estimated\s+)?(?:hazard\s+ratio|odds\s+ratio|risk\s+ratio|relative\s+risk|"
    r"incidence\s+rate\s+ratio|mean\s+difference|risk\s+difference|difference|HR|OR|RR|IRR|MD|SMD|RD)\s+"
    r"(?:(?:at|over|during)\s+[A-Za-z0-9\s\-]{2,20}?\s+)?"
    r"(?:(?:compared\s+(?:with|to)|versus|vs\.?)\s+(?P<cmp0>[A-Za-z0-9][A-Za-z0-9\s\-/+]{1,40}?)\s+)?"
    r"(?:for|of|in)\s+(?:the\s+)?(?:(?:risk|rate|incidence|composite|time\s+to|change\s+from\s+baseline\s+in|change\s+in)\s+(?:of\s+)?)?"
    r"(?P<out>[A-Za-z0-9][^,;()]{2,80}?)"
    r"(?:\s+(?:with|for|in\s+the)\s+(?P<int>[A-Za-z0-9][^,;()]{1,50}?))?"
    r"(?:\s+(?:compared\s+(?:with|to)|versus|vs\.?)\s+(?P<cmp>[A-Za-z0-9][^,;()]{1,50}?))?"
    r"(?:\s+(?:in|among)\s+(?:patients|participants|subjects)[^,;()]{0,60})?"
    r"\s+(?:was|were|is|=|:|\()",
    re.IGNORECASE,
)

# Outcome-lead pattern:
# "For <outcome>, <intervention> reduced/had HR ... compared with <comparator>"
_FOR_OUTCOME = re.compile(
    r"^(?:For|Regarding|With\s+respect\s+to)\s+(?:the\s+)?(?:primary\s+(?:endpoint|outcome)\s+of\s+|secondary\s+(?:endpoint|outcome)\s+of\s+)?"
    r"(?P<out>[A-Za-z0-9][^,;()]{2,80}?),\s+"
    r"(?:(?:treatment\s+with\s+)?(?P<int>[A-Za-z0-9][^,;()]{1,50}?)\s+"
    r"(?:(?:was|were)\s+associated\s+with|reduced|lowered|decreased|increased|improved|resulted\s+in|had))?",
    re.IGNORECASE,
)

# Clinical trial event-count sentence:
# "<outcome> occurred in 75 of 440 (17%) ... in the <int> and <cmp> groups"
_OCCURRED_IN = re.compile(
    r"^(?:The\s+)?(?:primary\s+(?:composite\s+)?(?:outcome|endpoint)\s+of\s+|secondary\s+(?:outcome|endpoint)\s+of\s+)?"
    r"(?P<out>[A-Za-z][A-Za-z0-9\s\-/,]{2,85}?)\s+"
    r"(?:occurred|developed|happened|was\s+observed|was\s+reported)\s+in\b",
    re.IGNORECASE,
)

# Inline arm pair: "in the <int> and <cmp> groups" or "with <int> versus <cmp>"
_ARM_PAIR = re.compile(
    r"(?:\bin\s+the\s+(?P<int1>[A-Za-z0-9][A-Za-z0-9\s\-/+]{1,35}?)\s+and\s+(?P<cmp1>[A-Za-z0-9][A-Za-z0-9\s\-/+]{1,35}?)\s+(?:groups?|arms?)"
    r"|\bwith\s+(?P<int2>[A-Za-z0-9][A-Za-z0-9\s\-/+]{1,35}?)\s+(?:compared\s+(?:with|to)|versus|vs\.?)\s+(?P<cmp2>[A-Za-z0-9][A-Za-z0-9\s\-/+]{1,35}?)(?=[,.;:()]|\s+(?:during|over|at|in|for|was|were)|$)"
    r"|\bin\s+favo(?:u)?r\s+of\s+(?P<int3>[A-Za-z0-9][A-Za-z0-9\s\-/+]{1,40}?)(?=[,.;:()]|$))",
    re.IGNORECASE,
)

# "Effect of <int> on <outcome>"
_EFFECT_OF = re.compile(
    r"\beffects?\s+of\s+(?P<int>[A-Za-z0-9][A-Za-z0-9\s\-/+]{1,45}?)\s+on\s+(?:the\s+)?"
    r"(?:(?:risk|rate|incidence)\s+of\s+)?(?P<out>[A-Za-z0-9][^,;()]{2,70}?)(?=[,.;:()]|\s+(?:was|were|is|in|among)|$)",
    re.IGNORECASE,
)

# "Treatment with <int> reduced/was associated with <out>" (anywhere in clause, case-insensitive)
_TREAT_WITH = re.compile(
    r"(?:(?:treatment|therapy|supplementation|administration|intervention|randomization|allocation)\s+(?:with|to)\s+|"
    r"(?:patients|participants|subjects)\s+(?:receiving|assigned\s+to|treated\s+with)\s+)"
    r"(?P<int>[A-Za-z0-9][A-Za-z0-9\s\-/+]{1,45}?)"
    r"(?:\s+(?:compared\s+(?:with|to)|versus|vs\.?)\s+(?P<cmp>[A-Za-z0-9][A-Za-z0-9\s\-/+]{1,45}?))?"
    r"\s+(?:(?:was|were)\s+associated\s+with\s+(?:a\s+)?(?:significantly\s+)?(?:lower|reduced|higher|increased|decreased|greater)\s+"
    r"|(?:significantly\s+)?(?:reduced|lowered|decreased|increased|improved|experienced\s+lower|experienced\s+higher|had\s+(?:a\s+)?(?:lower|higher|reduced|increased))\s+)"
    r"(?:the\s+)?(?:(?:risk|rate|incidence|odds|hazard)\s+of\s+)?"
    r"(?P<out>[A-Za-z0-9][^,;()]{2,75}?)\s*(?:[(,;.]|$)",
    re.IGNORECASE,
)

# Outcome directly before metric token: "<outcome> (HR 0.78, 95% CI ...)" or "reduced <outcome> (OR = ...)"
_OUTCOME_BEFORE_METRIC = re.compile(
    r"(?:risk\s+of|rate\s+of|incidence\s+of|for|in|reduced|lowered|decreased|increased|improved|on)\s+"
    r"(?:the\s+)?(?P<out>[A-Za-z][A-Za-z0-9\s\-/]{2,65}?)\s*"
    r"(?:\(\s*(?:adjusted\s+)?(?:HR|OR|RR|IRR|MD|SMD|RD|aHR|aOR|aRR|hazard\s+ratio|odds\s+ratio|mean\s+difference)\b"
    r"|,\s*(?:HR|OR|RR|IRR|MD|SMD|RD|aHR|aOR|aRR)\b)",
    re.IGNORECASE,
)

# Paper title / abstract trial-arm extractors (in priority order):
# 1. Explicit randomization: "randomly assigned to receive <int> or <cmp>"
_RAND_ARM = re.compile(
    r"\b(?:randomly\s+assigned|randomized|randomised|allocated)\s+(?:\([^)]{1,15}\)\s+)?to\s+"
    r"(?:receive\s+|either\s+)?"
    r"(?P<int>[A-Za-z][A-Za-z0-9\-/]+(?:\s+[A-Za-z0-9\-/]+){0,3}?)"
    r"(?:\s+\([^)]{1,40}\))?(?:\s+\d+(?:\.\d+)?\s*(?:mg|mcg|ug|g|ml|iu|units?)(?:\s+(?:once|twice)\s+daily)?)?"
    r"\s+(?:or|versus|vs\.?)\s+(?:matching\s+)?"
    r"(?P<cmp>placebo|usual\s+care|standard\s+(?:of\s+)?care|control|[A-Za-z][A-Za-z0-9\-/]+(?:\s+[A-Za-z0-9\-/]+){0,2}?)"
    r"(?=[,.;:()]|\s+(?:daily|once|twice|for|in|among|over|at|to|and)\b|$)",
    re.IGNORECASE,
)

# 2. Title explicit contrast: "<Drug> vs <Comparator> on/in/for ..."
_TITLE_VS_ARM = re.compile(
    r"(?:effects?\s+of|efficacy\s+(?:and\s+safety\s+)?of|impact\s+of|safety\s+of|trial\s+of)?\s*"
    r"(?P<int>[A-Za-z][A-Za-z0-9\-/]+(?:\s+[A-Za-z0-9\-/]+){0,3}?)\s+"
    r"(?:compared\s+(?:with|to)|versus|vs\.?)\s+"
    r"(?P<cmp>[A-Za-z][A-Za-z0-9\-/]+(?:\s+[A-Za-z0-9\-/]+){0,3}?)"
    r"(?=\s+(?:on|for|in|among|after|during|to)\b|[,:;.]|$)",
    re.IGNORECASE,
)

# 3. Title single-drug declaration: "Effect of <Drug> on ...", "Efficacy of <Drug> in ...",
#    "<Drug> in Patients With ...", "<Drug> and Prevention of ..."
_TITLE_DRUG = re.compile(
    r"^(?:(?:The\s+)?(?:Effects?|Efficacy(?:\s+and\s+Safety)?|Safety(?:\s+and\s+Efficacy)?|Impact|Benefits?)\s+of\s+"
    r"(?:(?:the\s+)?(?:SGLT-?2\s+inhibitor|GLP-?1\s+receptor\s+agonist|MRA|ARNI|PCSK9\s+inhibitor)\s*,?\s*)?"
    r"(?P<int1>[A-Za-z][A-Za-z0-9\-/+]+(?:\s+[A-Za-z0-9\-/+]+){0,2}?)"
    r"(?=\s*,?\s+(?:on|in|for|among|versus|vs\.?|compared)\b)"
    r"|(?P<int2>[A-Za-z][A-Za-z0-9\-/+]+)\s+(?:in\s+(?:Patients|Adults|Participants|Individuals)|for\s+the\s+(?:Treatment|Prevention)|and\s+(?:Prevention|Outcomes|Cardiovascular|Renal|Kidney|Heart\s+Failure)))",
    re.IGNORECASE,
)

_POP_RE = re.compile(
    r"\b(?:in|among)\s+(?P<pop>(?:patients|adults|participants|individuals|subjects|men|women|children)"
    r"(?:\s+with\s+[A-Za-z0-9\s\-/]{2,50}?)?)(?=[,.;:()]|\s+(?:and|who|with\s+a\s+mean|compared|versus|vs\.)|$)",
    re.IGNORECASE,
)


def _clean_phrase(s: str | None, *, max_words: int = 8) -> str | None:
    if not s:
        return None
    s = re.sub(r"\s+", " ", s).strip(" ,.;:()\"'")
    s = re.sub(
        r"^(?:the|a|an|of|for|in|on|to|primary|secondary|composite|outcome\s+of|endpoint\s+of|risk\s+of|rate\s+of|"
        r"incidence\s+of|time\s+to|change\s+from\s+baseline\s+in|change\s+in)\s+",
        "",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"\s+(?:group|arm|cohort|patients|participants|respectively)$", "", s, flags=re.IGNORECASE).strip(" ,.;:")
    if not s or len(s) < 2 or len(s.split()) > max_words:
        return None
    if _BAD_FIELD.search(s) or _GENERIC_ONLY.fullmatch(s):
        return None
    if re.fullmatch(r"[\d.\-+/%]+", s):
        return None
    return s


class ClinicalPICOFieldTagger:
    """High-recall deterministic PICO tagger for real biomedical clinical trial text."""

    name = "pico-v2"

    def __init__(self) -> None:
        self._base = RuleFieldTagger()

    def tag(self, sentence: str) -> Fields:
        flat = re.sub(r"\s+", " ", sentence).strip()
        base_f = self._base.tag(flat)

        intervention = base_f.intervention
        comparator = base_f.comparator
        outcome = base_f.outcome
        population = base_f.population

        for pattern in (_LEAD_CMP_SVO, _TREAT_WITH, _METRIC_PREP, _FOR_OUTCOME, _EFFECT_OF, _OCCURRED_IN):
            m = pattern.search(flat)
            if not m:
                continue
            gd = m.groupdict()
            if not intervention and gd.get("int"):
                intervention = _clean_phrase(gd["int"], max_words=6)
            if not comparator and (gd.get("cmp") or gd.get("cmp0")):
                comparator = _clean_phrase(gd.get("cmp") or gd.get("cmp0"), max_words=6)
            if not outcome and gd.get("out"):
                outcome = _clean_phrase(gd["out"], max_words=8)
            if not population and gd.get("pop"):
                population = _clean_phrase(gd["pop"], max_words=8)

        if not intervention or not comparator:
            ma = _ARM_PAIR.search(flat)
            if ma:
                gd = ma.groupdict()
                cand_int = gd.get("int1") or gd.get("int2") or gd.get("int3")
                cand_cmp = gd.get("cmp1") or gd.get("cmp2")
                if not intervention and cand_int:
                    intervention = _clean_phrase(cand_int, max_words=5)
                if not comparator and cand_cmp:
                    comparator = _clean_phrase(cand_cmp, max_words=5)

        if not comparator:
            mc = _COMP_RE.search(flat)
            if mc:
                comparator = _clean_phrase(mc.group("cmp"), max_words=6)

        if not outcome:
            mo = _OUTCOME_BEFORE_METRIC.search(flat)
            if mo:
                outcome = _clean_phrase(mo.group("out"), max_words=8)

        if not population:
            mp = _POP_RE.search(flat)
            if mp:
                population = _clean_phrase(mp.group("pop"), max_words=8)

        # Prevent comparator from duplicating intervention
        if intervention and comparator and intervention.lower() == comparator.lower():
            comparator = None

        filled = sum(x is not None for x in (intervention, outcome, comparator))
        conf = max(base_f.confidence, round(filled / 3.0, 4))
        return Fields(
            intervention=intervention,
            comparator=comparator,
            outcome=outcome,
            population=population,
            confidence=conf,
        )


def infer_document_arms(doc: Document) -> tuple[str | None, str | None]:
    """Infer the primary (intervention, comparator) contrast from a paper's title or abstract."""
    abstract = ""
    for sec in doc.sections:
        if sec.name == "abstract":
            abstract = doc.text[sec.start : min(sec.end, sec.start + 2200)]
            break

    # 1. Explicit randomization sentence in abstract ("randomly assigned to receive empagliflozin or placebo")
    if abstract:
        m = _RAND_ARM.search(abstract)
        if m:
            iv = _clean_phrase(m.group("int"), max_words=4)
            cm = _clean_phrase(m.group("cmp"), max_words=4)
            if iv and cm and iv.lower() != cm.lower():
                return iv, cm

    # 2. Explicit contrast in title ("Sacubitril/Valsartan vs Valsartan ...")
    if doc.title:
        m = _TITLE_VS_ARM.search(doc.title)
        if m:
            iv = _clean_phrase(m.group("int"), max_words=4)
            cm = _clean_phrase(m.group("cmp"), max_words=4)
            if iv and cm and iv.lower() != cm.lower():
                return iv, cm

    # 3. Inline arm pair in abstract ("in the finerenone and placebo groups", "with dapagliflozin versus placebo")
    if abstract:
        ma = _ARM_PAIR.search(abstract)
        if ma:
            gd = ma.groupdict()
            iv = _clean_phrase(gd.get("int1") or gd.get("int2"), max_words=4)
            cm = _clean_phrase(gd.get("cmp1") or gd.get("cmp2"), max_words=4)
            if iv and cm and iv.lower() != cm.lower():
                return iv, cm

    # 4. Single-drug title declaration ("Effect of dapagliflozin on ...", "Empagliflozin in Patients With ...")
    if doc.title:
        mt = _TITLE_DRUG.search(doc.title)
        if mt:
            iv = _clean_phrase(mt.group("int1") or mt.group("int2"), max_words=4)
            if iv:
                cm = "placebo" if re.search(r"\bplacebo\b", abstract, re.I) else None
                return iv, cm

    return None, None


def enrich_document_pico(doc: Document, findings: list[Finding]) -> list[Finding]:
    """Backfill missing intervention/comparator on OWN findings using the paper's declared trial arms.

    Only applies to ``Attribution.OWN`` findings that already have an extracted outcome, so
    cross-trial conflict detection can compare Results sentences that omit the trial drug name
    ("the hazard ratio for all-cause mortality was 0.73"). Never invents numbers or alters spans.
    """
    doc_int, doc_cmp = infer_document_arms(doc)
    if not doc_int:
        return findings
    out: list[Finding] = []
    for f in findings:
        if f.attribution.value != "own" or not f.outcome:
            out.append(f)
            continue
        updates: dict[str, object] = {}
        if not f.intervention:
            updates["intervention"] = doc_int
        if not f.comparator and doc_cmp:
            updates["comparator"] = doc_cmp
        if updates:
            out.append(f.model_copy(update=updates))
        else:
            out.append(f)
    return out
