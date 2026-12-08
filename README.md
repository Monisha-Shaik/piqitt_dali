# PIQITT DALI

PIQI data quality checks for MediLacra DALI drug allergy data. The checks
verify that each patient's FHIR R4 data is fit for the two drug allergy CDS
rules (CDR 1: later tolerance; CDR 2: nonallergic reaction) before the rules run.

## Project origin

Built on Nat Osit's
[PIQITT Connect](https://github.com/natosit-dev/piqitt_connect).
The PIQI evaluator (`lib/piqi_eval.py`), the original license and the git
history are preserved. The Streamlit pages, HL7 v2 conversion and
InterSystems IRIS storage from PIQITT Connect are not part of this project.

## Contents

| Path | Purpose |
| --- | --- |
| `lib/piqi_eval.py` | PIQI evaluator: SAMs, prerequisites, conditions, PIQI Index, critical failures |
| `piqi_sam_library.json` | SAM library |
| `profiles/` | DALI evaluation profiles |
| `docs/PROVENANCE.md` | Source of the original code |

## Requirements

Python 3 (standard library only).
