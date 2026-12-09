"""Run PIQI checks on both DALI corpora, reading patient data from hapi-fhir.

For each patient, the script asks the FHIR repository (hapi-fhir) for all of the
patient's records (Patient/<id>/$everything), runs the DALI evaluation profile
with the PIQI evaluator, and saves the result as JSON.

Output (results/):
  replicates_100/<patient>.json      PIQI result per patient (score + every step)
  scenarios_32/<scenario>.json       PIQI result per scenario
  replicates_100_summary.json        PIQI Index and critical failures per patient
  scenarios_32_summary.json
"""
import json, pathlib, statistics, sys, urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lib.piqi_eval import PIQIEvaluator  # noqa: E402

FHIR = "http://localhost:8081/fhir"           # hapi-fhir (the FHIR repository)
LAB = pathlib.Path.home() / "dali-lab/nisha"
SAM_LIBRARY = ROOT / "piqi_sam_library.json"
PROFILE_FILE = ROOT / "profiles" / "dali_medication_coding.json"
RXNORM_CACHE = ROOT / "ref" / "rxnorm_cache.json"   # NLM RxNav answers, saved for repeatable runs
PROFILE_NAME = json.loads(PROFILE_FILE.read_text())["profile"]["name"]

# Which patients belong to each corpus (patient IDs are read from the generated bundles)
CORPORA = {
    "replicates_100": {
        "description": "MediLacra DALI, 10 scenarios x 10 patients",
        "data": LAB / "population-runs/72632834-bec1-4e99-a77d-3ac22112e8e2/clinical",
        "scenario_of": lambda name: name.rsplit("-P", 1)[0],
    },
    "scenarios_32": {
        "description": "MediLacra DALI, 32 registered scenarios, 1 patient each",
        "data": LAB / "corpus-runs/fc97dcdd-22df-4bf9-9d6f-0786bb50700b",
        "scenario_of": lambda name: name,
    },
}


def get(url):
    req = urllib.request.Request(url, headers={"Accept": "application/fhir+json"})
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read())


def fetch_patient(pid):
    """All records for one patient from hapi-fhir, following paging links."""
    entries, url = [], f"{FHIR}/Patient/{pid}/$everything?_count=200"
    while url:
        page = get(url)
        entries.extend(page.get("entry", []))
        url = next((l["url"] for l in page.get("link", []) if l.get("relation") == "next"), None)
    return {"resourceType": "Bundle", "type": "collection", "entry": entries}


def run_corpus(evaluator, name, cfg):
    out_dir = ROOT / "results" / name
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for d in sorted(p for p in cfg["data"].iterdir() if (p / "bundle.fhir.json").exists()):
        local = json.loads((d / "bundle.fhir.json").read_text())
        pid = next(e["resource"]["id"] for e in local["entry"]
                   if e["resource"]["resourceType"] == "Patient")
        bundle = fetch_patient(pid)
        result = evaluator.evaluate_bundle(bundle, PROFILE_NAME)
        result.update({"patient": d.name, "scenario": cfg["scenario_of"](d.name), "fhir_id": pid,
                       "resourcesRead": len(bundle["entry"]), "profile": PROFILE_NAME})
        (out_dir / f"{d.name}.json").write_text(json.dumps(result, indent=2))
        rows.append({k: result[k] for k in ("patient", "scenario", "fhir_id", "resourcesRead",
                                            "piqiIndex", "numerator", "denominator",
                                            "criticalFailureCount")})

    scores = [r["piqiIndex"] for r in rows if r["piqiIndex"] is not None]
    summary = {
        "profile": PROFILE_NAME, "corpus": cfg["description"], "fhir_repository": FHIR,
        "summary": {
            "patients": len(rows),
            "meanPiqiIndex": round(statistics.mean(scores), 2) if scores else None,
            "minPiqiIndex": min(scores) if scores else None,
            "patientsWithCriticalFailures": sum(r["criticalFailureCount"] > 0 for r in rows),
        },
        "patients": rows,
    }
    out = ROOT / "results" / f"{name}_summary.json"
    out.write_text(json.dumps(summary, indent=2))

    s = summary["summary"]
    print(f"\n{name}: {s['patients']} patients, mean PIQI Index {s['meanPiqiIndex']}, "
          f"lowest {s['minPiqiIndex']}, with critical failures {s['patientsWithCriticalFailures']}")
    for r in rows:
        if r["piqiIndex"] is not None and r["piqiIndex"] < 100:
            print(f"  below 100: {r['patient']}  index {r['piqiIndex']}  "
                  f"({r['numerator']}/{r['denominator']})")
    print(f"  Saved: {out.relative_to(ROOT)} and {out_dir.relative_to(ROOT)}/")


if __name__ == "__main__":
    evaluator = PIQIEvaluator(str(SAM_LIBRARY), [str(PROFILE_FILE)], rxnorm_cache=str(RXNORM_CACHE))
    print(f"Profile: {PROFILE_NAME}   FHIR repository: {FHIR}")
    for name, cfg in CORPORA.items():
        run_corpus(evaluator, name, cfg)
