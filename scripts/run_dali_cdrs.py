import csv
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

BASE = "https://natosit-dev.github.io/medilacra_dali"
EXT = BASE + "/fhir/StructureDefinition/ClinicalSourceResidual"
OBS = BASE + "/CodeSystem/clinical-observation"
RX = "http://www.nlm.nih.gov/research/umls/rxnorm"
STATUS = "http://terminology.hl7.org/CodeSystem/allergyintolerance-clinical"
ING = {"5640": "5640", "310965": "5640", "723": "723", "308191": "723"}
FLAG, NO, UNKNOWN = "FLAGGED", "NOT FLAGGED", "INSUFFICIENT EVIDENCE"

def codes(concept, system):
    return {c["code"] for c in (concept or {}).get("coding", [])
            if c.get("system") == system and c.get("code")}

def ingredient(concept):
    ids = codes(concept, RX)
    mapped = {ING.get(i) for i in ids}
    return next(iter(mapped)) if len(mapped) == 1 else None

def fields(resource):
    result = {}
    for ext in resource.get("extension", []):
        if ext.get("url") != EXT:
            continue
        for field in ext.get("extension", []):
            if field.get("url") != "field":
                continue
            parts = {e["url"]: e for e in field.get("extension", [])}
            path = parts.get("path", {}).get("valueString")
            present = parts.get("state", {}).get("valueString") == "present"
            result[path] = parts.get("typed", {}) if present else {}
    return result

def ref(obj):
    return (obj or {}).get("reference")

def dose_ref(resource):
    return ref(fields(resource).get("/administration_documentation_id", {})
               .get("valueReference"))

def time(value):
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return t if t.utcoffset() is not None else None
    except (AttributeError, ValueError, TypeError):
        return None

def evaluate(bundle):
    index, resources = {}, []
    for e in bundle["entry"]:
        r = e["resource"]
        resources.append(r)
        for key in (e.get("fullUrl"), f"{r['resourceType']}/{r['id']}"):
            if key:
                index[key] = r
    patients = [r for r in resources if r["resourceType"] == "Patient"]
    if len(patients) != 1:
        raise ValueError("Expected one patient in this DALI bundle")
    patient = patients[0]

    def belongs(r):
        return index.get(ref(r.get("subject") or r.get("patient"))) is patient

    def drug(dose):
        med = index.get(ref(dose.get("medicationReference")), {})
        return ingredient(dose.get("medicationCodeableConcept") or
                          (med.get("code") if med.get("resourceType") == "Medication" else None))

    def obs(r, code):
        return r.get("resourceType") == "Observation" and code in codes(r.get("code"), OBS)

    labels = [r for r in resources if r["resourceType"] == "AllergyIntolerance"]
    doses = [r for r in resources if r["resourceType"] == "MedicationAdministration"
             and belongs(r) and r.get("status") == "completed"]
    outcomes = [r for r in resources if belongs(r) and obs(r, "documented-exposure-outcome")]
    findings = [[], []]

    for label in labels:
        def mark(rule, status, reason):
            findings[rule-1].append((status, f"{label['id']}: {reason}"))

        if not belongs(label) or label.get("type") not in {"allergy", "intolerance"}:
            for rule in (1, 2):
                mark(rule, UNKNOWN, "unresolved patient or label type")
            continue
        if label["type"] != "allergy":
            continue

        ing = ingredient(label.get("code"))
        pointers = [ref(v.get("valueReference")) for k, v in fields(label).items()
                    if k and re.fullmatch(r"/reaction_details/\d+/reaction_documentation_id", k)]
        linked, incomplete = [], not pointers
        for pointer in pointers:
            r = index.get(pointer, {})
            if not obs(r, "documented-reaction") or not belongs(r):
                incomplete = True
                continue
            d = index.get(dose_ref(r), {})
            if (not ing or d.get("resourceType") != "MedicationAdministration"
                    or not belongs(d) or drug(d) != ing):
                incomplete = True
                continue
            classification = fields(r).get("/classification", {}).get("valueString")
            if classification not in {"allergic_reaction", "nonallergic_reaction"}:
                incomplete = True
            linked.append((r, classification))

        nonallergic = [r["id"] for r, c in linked if c == "nonallergic_reaction"]
        if nonallergic:
            mark(2, FLAG, "linked explicitly nonallergic reaction: " + ", ".join(nonallergic))
        elif incomplete:
            mark(2, UNKNOWN, "reaction linkage or classification incomplete")
        else:
            mark(2, NO, "no linked reaction explicitly classified nonallergic")

        status = codes(label.get("clinicalStatus"), STATUS)
        if status in ({"inactive"}, {"resolved"}):
            mark(1, NO, "label is not active")
            continue
        if status != {"active"} or incomplete:
            mark(1, UNKNOWN, "status, reaction linkage, or classification incomplete")
            continue

        allergic = [r for r, c in linked if c == "allergic_reaction"]
        starts = [time((r.get("effectivePeriod") or {}).get("start")) for r in allergic]
        if not starts:
            mark(1, NO, "no linked allergic reaction")
            continue
        if None in starts:
            mark(1, UNKNOWN, "missing or invalid allergic reaction time")
            continue
        latest = max(starts)

        flags, gaps = [], []
        for d in doses:
            when = time(d.get("effectiveDateTime") or (d.get("effectivePeriod") or {}).get("start"))
            if when is not None and when <= latest:
                continue
            di = drug(d)
            if di is not None and di != ing:
                continue
            if when is None or di is None:
                gaps.append("unresolved dose time or ingredient: " + d["id"])
                continue

            matches = [o for o in outcomes if index.get(dose_ref(o)) is d]
            if len(matches) != 1:
                gaps.append("missing or ambiguous outcome for dose " + d["id"])
                continue
            o = matches[0]
            period = o.get("effectivePeriod") or {}
            lo, hi = time(period.get("start")), time(period.get("end"))
            values = {c.get("code") for c in (o.get("valueCodeableConcept") or {}).get("coding", [])
                      if c.get("system", "").startswith(BASE + "/CodeSystem/") and c.get("code")}
            if not (lo and hi and when <= lo < hi) or len(values) != 1:
                gaps.append("invalid period or missing/ambiguous coded outcome: " + o["id"])
            elif values == {"no_reaction"}:
                flags.append(f"dose {d['id']}; no_reaction observation {o['id']}")
            else:
                gaps.append("other coded outcome; review: " + ", ".join(values))

        if flags:
            mark(1, FLAG, "; ".join(flags))
        elif gaps:
            mark(1, UNKNOWN, "; ".join(gaps))
        else:
            mark(1, NO, "no qualifying later completed same-ingredient administration")

    def summarize(items):
        for status in (FLAG, UNKNOWN, NO):
            reasons = [reason for s, reason in items if s == status]
            if reasons:
                return status, " | ".join(reasons)
        return NO, "no applicable allergy label"

    return (patient["id"], *summarize(findings[0]), *summarize(findings[1]))

root = Path(sys.argv[1]).expanduser()
files = sorted(root.glob("*/bundle.fhir.json"))
if len(files) != 100:
    raise SystemExit(f"Expected 100 bundles; found {len(files)} under {root}")

rows = [(p.parent.name, *evaluate(json.loads(p.read_text()))) for p in files]
if len({row[1] for row in rows}) != 100:
    raise SystemExit("Patient IDs are not unique across bundles; check before reporting counts.")

out = Path("results") / ("dali-cdr-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".csv")
out.parent.mkdir(exist_ok=True)
with out.open("x", newline="") as f:
    writer = csv.writer(f)
    writer.writerow(["case_id", "patient_id", "cdr1_result", "cdr1_evidence",
                     "cdr2_result", "cdr2_evidence"])
    writer.writerows(rows)

print("Patients evaluated:", len(rows))
for name, col in [("CDR 1", 2), ("CDR 2", 4)]:
    counts = Counter(row[col] for row in rows)
    print(name, "|", " | ".join(f"{s}: {counts[s]}" for s in (FLAG, NO, UNKNOWN)))
    print("  Flagged cases:", ", ".join(row[0] for row in rows if row[col] == FLAG) or "none")
print("CSV:", out.resolve())
