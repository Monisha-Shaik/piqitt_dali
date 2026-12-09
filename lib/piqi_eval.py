# piqi_eval.py
"""
PIQI Evaluator (MVP)
- Loads a JSON SAM library and one or more Evaluation Profiles
- Applies SAMs to FHIR Bundles (Patient-centric) and computes scores
- Returns message-level results + drill-downs you can aggregate per patient or facility

Scoring model (unweighted default):
- For each configured assessment step we increment denominator by 1.
- If the SAM returns PASS -> numerator += 1
- If the SAM returns SKIP/INDETERMINATE -> denominator += 0 (excluded)
- PIQI Index = 100 * numerator/denominator  (safe-divide)

Entity & mapping:
- We evaluate FHIR resources present in your bundle (Patient, Observation, Claim, etc.)
- Profiles declare which resource paths and attributes to test.

Extend by:
- Adding SAM functions below
- Adding more profile steps in JSON
"""

from __future__ import annotations
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any, Dict, List, Optional, Callable, Set
import re
import json
import difflib
import urllib.request
from pathlib import Path
import os

Result = Dict[str, Any]


@dataclass
class SamSpec:
    mnemonic: str
    dimension: str
    entity_type: str
    prereq: Optional[str] = None
    exec_type: str = "Primitive_Logic"
    params_schema: Optional[Dict[str, Any]] = None


@dataclass
class StepSpec:
    id: str
    resource: str
    path: str
    sam: str
    params: Dict[str, Any]
    effect: str = "Scoring"
    weight: float = 1.0
    critical: bool = False
    condition: Optional[Dict[str, Any]] = None
    # DALI addition 2: run the step only on resources whose field at
    # where["path"] has one of the values in where["in"],
    # e.g. {"path": "code.coding.code", "in": ["documented-reaction"]}
    where: Optional[Dict[str, Any]] = None


def _deep_get(obj: Any, path: str) -> List[Any]:
    if not path or obj is None:
        return []
    parts = path.split(".")
    current = [obj]
    for p in parts:
        nxt = []
        star = p.endswith("*")
        key = p[:-1] if star else p
        for node in current:
            if isinstance(node, dict) and key in node:
                val = node[key]
                if star and isinstance(val, list):
                    nxt.extend(val)
                else:
                    nxt.append(val)
            elif isinstance(node, list):
                for it in node:
                    if isinstance(it, dict) and key in it:
                        val = it[key]
                        if star and isinstance(val, list):
                            nxt.extend(val)
                        else:
                            nxt.append(val)
        current = nxt
    return current


# --- DALI addition 1: MediLacra residual-extension reader -------------------
# MediLacra keeps some source fields (record links, reaction classification,
# product code) in the ClinicalSourceResidual extension instead of standard
# FHIR elements. A profile step reads them with a path such as
#   "residual:/classification"
#   "residual:/reaction_details/*/reaction_documentation_id"   (* = any index)
# Present fields return their typed value; null or absent fields return None.
RESIDUAL_URL_SUFFIX = "ClinicalSourceResidual"


def _residual_fields(resource: Dict[str, Any]):
    """Yield (path, state, typed_value) for each residual field on a resource."""
    for ext in resource.get("extension") or []:
        if not str(ext.get("url", "")).endswith(RESIDUAL_URL_SUFFIX):
            continue
        for field in ext.get("extension") or []:
            parts = {sub.get("url"): sub for sub in field.get("extension") or []}
            path = (parts.get("path") or {}).get("valueString")
            state = (parts.get("state") or {}).get("valueString")
            typed = parts.get("typed") or {}
            value = next((v for k, v in typed.items() if k.startswith("value")), None)
            yield path, state, value


def _residual_get(resource: Dict[str, Any], pattern: str) -> List[Any]:
    """Values of residual fields whose path matches pattern (* matches one segment)."""
    rx = re.compile("^" + "/".join(
        "[^/]+" if seg == "*" else re.escape(seg) for seg in pattern.split("/")) + "$")
    return [value if state == "present" else None
            for path, state, value in _residual_fields(resource)
            if path and rx.match(path)]


def _safe_float(s: Any) -> Optional[float]:
    try:
        return float(s)
    except Exception:
        return None


def _loinc_like(system: str) -> bool:
    if not system:
        return False
    s = system.strip().lower()
    return s in {"loinc", "http://loinc.org", "urn:oid:2.16.840.1.113883.6.1", "ln"}


def _value_preview(value: Any, max_len: int = 120) -> Optional[str]:
    def trunc(s: str) -> str:
        s = s.strip()
        return s if len(s) <= max_len else (s[: max_len - 3] + "...")

    if value is None:
        return None
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return trunc(value)

    if (
        isinstance(value, dict)
        and "value" in value
        and ("unit" in value or "code" in value or "system" in value)
    ):
        v = value.get("value")
        u = value.get("unit") or value.get("code") or ""
        return trunc(f"{v} {u}".strip())

    if isinstance(value, dict) and {"code", "system"} & set(value.keys()):
        code = (value.get("code") or "").strip()
        system = (value.get("system") or "").strip()
        display = (value.get("display") or "").strip()
        base = f"{code}|{system}" if code or system else display
        return trunc(f"{base} ({display})" if display and base != display else base)

    if isinstance(value, dict) and "coding" in value:
        codings = value.get("coding") or []
        if codings and isinstance(codings[0], dict):
            return _value_preview(codings[0], max_len=max_len)
        text = value.get("text")
        return trunc(text) if text else None

    if isinstance(value, dict) and (
        {"low", "high"} & set(value.keys())
        or {"lowValue", "highValue"} & set(value.keys())
    ):
        low = value.get("low") or value.get("lowValue")
        high = value.get("high") or value.get("highValue")

        def qv(q):
            if isinstance(q, dict):
                if "value" in q:
                    u = q.get("unit") or ""
                    return f"{q.get('value')} {u}".strip()
                return str(q)
            return str(q)

        if low is not None or high is not None:
            return trunc(f"{qv(low)} - {qv(high)}")

    if isinstance(value, dict):
        for k in ("valueString", "valueDateTime"):
            if k in value:
                return trunc(str(value[k]))
        if "valueQuantity" in value:
            return _value_preview(value["valueQuantity"], max_len=max_len)
        if "valueCodeableConcept" in value:
            return _value_preview(value["valueCodeableConcept"], max_len=max_len)

    if isinstance(value, list):
        parts = []
        for item in value[:3]:
            p = _value_preview(item, max_len=max_len // 3)
            if p:
                parts.append(p)
        return trunc("; ".join(parts)) if parts else None

    try:
        import json

        s = json.dumps(value, ensure_ascii=False)
        return trunc(s)
    except Exception:
        return None


def load_plausibility_json(path: str | None = None) -> dict:
    def_ref = _default_ref_dir()
    p = Path(path) if path else (def_ref / "plausibility.json")
    if not p.exists():
        return {"by_loinc": {}, "by_class": {}}
    data = json.loads(p.read_text(encoding="utf-8")) or {}
    return {"by_loinc": data.get("by_loinc", {}), "by_class": data.get("by_class", {})}


def _obs_first_loinc(obs: dict) -> tuple[str | None, str | None]:
    code = (obs.get("code") or {}).get("coding") or []
    for c in code:
        sys = (c.get("system") or "").lower()
        if "loinc" in sys or "2.16.840.1.113883.6.1" in sys:
            return c.get("code"), c.get("display")
    return None, None


def _obs_loinc_class_hint(obs: dict) -> str | None:
    return None


# --- RxNorm terminology (NLM RxNav, cached) ---------------------------------
# PIQI validates codes against a terminology server. RxNorm codes are looked up
# once in NLM RxNav and the answer is kept in a cache file, so later runs are
# repeatable and work offline.
RXNORM_ALIASES = {"http://www.nlm.nih.gov/research/umls/rxnorm", "RXNORM", "RxNorm",
                  "urn:oid:2.16.840.1.113883.6.88"}
RXNAV = "https://rxnav.nlm.nih.gov/REST/rxcui/{code}/properties.json"


class RxNormTerminology:
    def __init__(self, cache_path: str):
        self.cache_path = Path(cache_path)
        self.cache = (json.loads(self.cache_path.read_text(encoding="utf-8"))
                      if self.cache_path.exists() else {})

    def lookup(self, code: str) -> Optional[Dict[str, Any]]:
        """{"member": bool, "name": str|None}, or None if RxNav cannot be reached."""
        if not code:
            return {"member": False, "name": None}
        if code in self.cache:
            return self.cache[code]
        if not code.isdigit():  # RxCUIs are numeric
            entry = {"member": False, "name": None, "checked": date.today().isoformat()}
        else:
            try:
                with urllib.request.urlopen(RXNAV.format(code=code), timeout=15) as r:
                    props = (json.loads(r.read()) or {}).get("properties") or {}
            except Exception:
                return None
            entry = {"member": bool(props.get("rxcui")), "name": props.get("name"),
                     "tty": props.get("tty"), "checked": date.today().isoformat()}
        self.cache[code] = entry
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(self.cache, indent=2, sort_keys=True) + "\n",
                                   encoding="utf-8")
        return entry


class SAM:
    """Namespace for SAM functions. Return: 'PASS' | 'FAIL' | 'SKIP'."""

    @staticmethod
    def Attr_IsPopulated(value: Any, **kwargs) -> str:
        if value is None:
            return "FAIL"
        if isinstance(value, str) and value.strip() == "":
            return "FAIL"
        if isinstance(value, list) and len(value) == 0:
            return "FAIL"
        return "PASS"

    @staticmethod
    def Attr_IsNumeric(value: Any, **kwargs) -> str:
        if value is None or (isinstance(value, str) and value.strip() == ""):
            return "SKIP"
        return "PASS" if _safe_float(value) is not None else "FAIL"

    @staticmethod
    def Attr_IsDate(value: Any, **kwargs) -> str:
        if value is None or value == "":
            return "SKIP"
        if not isinstance(value, str):
            return "FAIL"
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return "FAIL"
        try:
            date.fromisoformat(value)
        except ValueError:
            return "FAIL"
        return "PASS"

    @staticmethod
    def Attr_IsPastDate(value: Any, **kwargs) -> str:
        """The date or date-time is before now."""
        if value is None or (isinstance(value, str) and not value.strip()):
            return "SKIP"
        if not isinstance(value, str):
            return "FAIL"
        try:
            when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return "FAIL"
        now = datetime.now(when.tzinfo) if when.tzinfo else datetime.now()
        return "PASS" if when < now else "FAIL"

    @staticmethod
    def Attr_IsTime(value: Any, **kwargs) -> str:
        if value is None:
            return "SKIP"
        if not isinstance(value, str):
            return "FAIL"
        if value.strip() == "":
            return "SKIP"

        try:
            time.fromisoformat(value)
        except ValueError:
            return "FAIL"

        return "PASS"

    @staticmethod
    def Attr_IsTimestamp(value: Any, **kwargs) -> str:
        if value is None:
            return "SKIP"
        if not isinstance(value, str):
            return "FAIL"
        if value.strip() == "":
            return "SKIP"

        pattern = (
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T"
            r"[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:\.[0-9]{1,6})?"
            r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?"
        )
        if not re.fullmatch(pattern, value):
            return "FAIL"

        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return "FAIL"

        return "PASS"

    @staticmethod
    def Attr_IsTimestampTz(value: Any, **kwargs) -> str:
        result = SAM.Attr_IsTimestamp(value)
        if result != "PASS":
            return result

        has_timezone = re.search(r"(?:Z|[+-][0-9]{2}:[0-9]{2})$", value)
        return "PASS" if has_timezone else "FAIL"

    @staticmethod
    def Attr_MatchesRegex(value: Any, Parameter_1: str = None, **kwargs) -> str:
        if not isinstance(Parameter_1, str):
            raise ValueError(
                "Attr_MatchesRegex requires Parameter_1 "
                "containing a regular expression."
            )

        try:
            pattern = re.compile(Parameter_1)
        except re.error as exc:
            raise ValueError("Attr_MatchesRegex: invalid regular expression.") from exc

        if value is None:
            return "SKIP"
        if not isinstance(value, str):
            return "FAIL"
        if value.strip() == "":
            return "SKIP"

        return "PASS" if pattern.fullmatch(value) else "FAIL"

    @staticmethod
    def Attr_InList(
        value: Any,
        Parameter_1: str = None,
        enumerated_value_sets: dict = None,
        **kwargs,
    ) -> str:
        # Parameter_1 identifies a configured list by mnemonic.
        if not isinstance(Parameter_1, str) or not Parameter_1.strip():
            raise ValueError("Attr_InList requires a value-set mnemonic.")

        if not isinstance(enumerated_value_sets, dict):
            raise ValueError("Attr_InList requires configured value sets.")

        if Parameter_1 not in enumerated_value_sets:
            raise ValueError(f"Unknown value set: {Parameter_1}")

        allowed = enumerated_value_sets[Parameter_1]
        if not isinstance(allowed, (list, tuple, set, frozenset)):
            raise ValueError("The configured value set must be a collection.")

        scalar_types = (str, int, float, bool)
        if any(not isinstance(item, scalar_types) for item in allowed):
            raise ValueError("Value-set members must be simple values.")

        if value is None:
            return "SKIP"
        if isinstance(value, str) and value.strip() == "":
            return "SKIP"
        if not isinstance(value, scalar_types):
            return "FAIL"

        # Exact, case-sensitive matching; avoid treating True as 1.
        matches = any(
            type(value) is type(item) and value == item
            for item in allowed
        )
        return "PASS" if matches else "FAIL"

    @staticmethod
    def _concept_codings(value: Any) -> list:
        if not isinstance(value, dict):
            return []

        if "coding" in value:
            codings = value["coding"]
            if not isinstance(codings, list):
                return []
            return [item for item in codings if isinstance(item, dict)]

        # Also support an individual FHIR Coding object.
        if any(key in value for key in ("code", "system", "display")):
            return [value]

        return []

    @staticmethod
    def _has_text(value: Any) -> bool:
        return isinstance(value, str) and bool(value.strip())

    @staticmethod
    def Concept_HasCodeSystem(value: Any, **kwargs) -> str:
        found = any(
            SAM._has_text(coding.get("system"))
            for coding in SAM._concept_codings(value)
        )
        return "PASS" if found else "FAIL"

    @staticmethod
    def Concept_HasDisplay(value: Any, **kwargs) -> str:
        found = any(
            SAM._has_text(coding.get("display"))
            for coding in SAM._concept_codings(value)
        )
        return "PASS" if found else "FAIL"

    @staticmethod
    def Concept_IsComplete(value: Any, **kwargs) -> str:
        found = any(
            all(
                SAM._has_text(coding.get(field))
                for field in ("code", "system", "display")
            )
            for coding in SAM._concept_codings(value)
        )
        return "PASS" if found else "FAIL"

    @staticmethod
    def Concept_HasCode(value: Any, **kwargs) -> str:
        if value is None:
            return "FAIL"
        if isinstance(value, dict) and "coding" in value:
            codings = value.get("coding") or []
            ok = any(
                (c.get("code") or "").strip() for c in codings if isinstance(c, dict)
            )
            return "PASS" if ok else "FAIL"
        if isinstance(value, dict):
            return "PASS" if (value.get("code") or "").strip() else "FAIL"
        return "SKIP"

    @staticmethod
    def _rxnorm_codings(value: Any) -> list:
        return [c for c in SAM._concept_codings(value)
                if str(c.get("system") or "").strip() in RXNORM_ALIASES]

    @staticmethod
    def Concept_IsValidMember(
        value: Any, value_sets: Dict[str, Set[str]] = None, rxnorm=None, **kwargs
    ) -> str:
        """The code is a member of the named code system (Parameter_1 or system).

        RXNORM is checked against NLM RxNav (cached). Other systems use the
        configured value sets.
        """
        system_param = (kwargs.get("Parameter_1") or kwargs.get("system") or "").upper()
        if value is None:
            return "FAIL"  # nothing coded, so not a member
        if system_param == "RXNORM":
            codings = SAM._rxnorm_codings(value)
            if not codings:
                return "FAIL"  # no coding in the expected code system
            if rxnorm is None:
                return "SKIP"
            results = [rxnorm.lookup(str(c.get("code") or "").strip()) for c in codings]
            if any(r and r["member"] for r in results):
                return "PASS"
            if any(r is None for r in results):
                return "SKIP"  # terminology server unreachable: could not assess
            return "FAIL"
        allowed = (value_sets or {}).get(system_param, set())
        codes = [str(c.get("code") or "").strip().upper() for c in SAM._concept_codings(value)]
        if not codes:
            return "SKIP"
        return "PASS" if any(c in allowed for c in codes) else "FAIL"

    @staticmethod
    def Concept_IsConsistent(value: Any, rxnorm=None, Parameter_1: Any = 90, **kwargs) -> str:
        """The display is semantically consistent with the code's preferred name.

        Parameter_1 = similarity tolerance percentage (default 90). Case is ignored.
        """
        codings = SAM._rxnorm_codings(value)
        if not codings or rxnorm is None:
            return "SKIP"
        tolerance = float(Parameter_1) / 100.0
        assessed = False
        for c in codings:
            ref = rxnorm.lookup(str(c.get("code") or "").strip())
            if not ref or not ref["member"] or not ref.get("name"):
                continue
            assessed = True
            shown = " ".join(str(c.get("display") or "").lower().split())
            name = " ".join(ref["name"].lower().split())
            if shown == name or difflib.SequenceMatcher(None, shown, name).ratio() >= tolerance:
                return "PASS"
        return "FAIL" if assessed else "SKIP"

    @staticmethod
    def ObservationValue_IsNumeric(value: Any, **kwargs) -> str:
        if value is None:
            return "SKIP"
        if isinstance(value, dict) and "value" in value:
            return "PASS" if _safe_float(value["value"]) is not None else "FAIL"
        return "PASS" if _safe_float(value) is not None else "FAIL"

    @staticmethod
    def RangeValue_IsComplete(value: Any, **kwargs) -> str:
        if not isinstance(value, dict):
            return "SKIP"
        low = value.get("low") or value.get("lowValue")
        high = value.get("high") or value.get("highValue")
        return "PASS" if (low is not None and high is not None) else "FAIL"

    @staticmethod
    def RangeValue_IsValid(value: Any, **kwargs) -> str:
        """Low value is not greater than high value (numbers, or ISO date-times for a Period)."""
        if not isinstance(value, dict):
            return "SKIP"
        low = value.get("low") or value.get("lowValue")
        high = value.get("high") or value.get("highValue")
        if low is None or high is None:
            return "SKIP"
        lo_n, hi_n = _safe_float(low), _safe_float(high)
        if lo_n is not None and hi_n is not None:
            return "PASS" if lo_n <= hi_n else "FAIL"
        try:
            lo_t = datetime.fromisoformat(str(low).replace("Z", "+00:00"))
            hi_t = datetime.fromisoformat(str(high).replace("Z", "+00:00"))
            return "PASS" if lo_t <= hi_t else "FAIL"
        except (ValueError, TypeError):
            return "FAIL"

    @staticmethod
    def LabResult_ValueIsPlausible(obs: Dict[str, Any], **kwargs) -> str:
        code = obs.get("code") or {}
        codings = code.get("coding") or []
        loinc = any(_loinc_like(c.get("system", "")) for c in codings)
        if not loinc:
            return "SKIP"
        vq = obs.get("valueQuantity")
        if vq is None:
            return "SKIP"
        return "PASS" if _safe_float(vq.get("value")) is not None else "FAIL"

    @staticmethod
    def Observation_UnitAllowed(obs: Dict[str, Any], **kwargs) -> str:
        cfg = kwargs.get("plausibility_cfg") or {}
        vq = obs.get("valueQuantity")
        if not isinstance(vq, dict):
            return "SKIP"
        unit = (vq.get("unit") or "").strip()
        if not unit:
            return "FAIL"
        loinc, _ = _obs_first_loinc(obs)
        by_loinc = cfg.get("by_loinc") or {}
        by_class = cfg.get("by_class") or {}
        if loinc and loinc in by_loinc:
            allowed = set(by_loinc[loinc].get("units") or [])
            return "PASS" if unit in allowed else "FAIL"
        loinc_class = _obs_loinc_class_hint(obs)
        if loinc_class and loinc_class in by_class:
            allowed = set(by_class[loinc_class].get("units") or [])
            return "PASS" if unit in allowed else "FAIL"
        return "SKIP"

    @staticmethod
    def Observation_ValueWithinRange(obs: Dict[str, Any], **kwargs) -> str:
        cfg = kwargs.get("plausibility_cfg") or {}
        vq = obs.get("valueQuantity")
        if not isinstance(vq, dict) or "value" not in vq:
            return "SKIP"
        val = _safe_float(vq.get("value"))
        if val is None:
            return "FAIL"
        loinc, _ = _obs_first_loinc(obs)
        by_loinc = cfg.get("by_loinc") or {}
        by_class = cfg.get("by_class") or {}

        def in_range(rec: dict) -> bool:
            mn = rec.get("min")
            mx = rec.get("max")
            try:
                if mn is not None and val < float(mn):
                    return False
                if mx is not None and val > float(mx):
                    return False
                return True
            except Exception:
                return False

        if loinc and loinc in by_loinc:
            return "PASS" if in_range(by_loinc[loinc]) else "FAIL"
        loinc_class = _obs_loinc_class_hint(obs)
        if loinc_class and loinc_class in by_class:
            return "PASS" if in_range(by_class[loinc_class]) else "FAIL"
        return "SKIP"


# --- DALI SAMs (cross-record) ------------------------------------------------
# These SAMs compare two or more records, so they receive the evaluator (ctx),
# which holds the whole patient bundle (DALI addition 3).
OUTCOME_CODE = "documented-exposure-outcome"


def _ref_str(ref: Any) -> Optional[str]:
    if isinstance(ref, dict):
        ref = ref.get("reference")
    return ref if isinstance(ref, str) and ref else None


def _when(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


class DALI:
    @staticmethod
    def RecordsSamePatient(value: Any, res=None, ctx=None, **kwargs) -> str:
        """The record's patient reference points to the bundle's one Patient."""
        patients = [k for k in ctx.bundle_index if k.startswith("Patient/")]
        ref = _ref_str(value)
        if ref is None:
            return "FAIL"
        if len(patients) != 1:
            return "FAIL"  # records for more than one patient in one message
        target = ctx.resolve(ref)
        return "PASS" if target is not None and target.get("resourceType") == "Patient" else "FAIL"

    @staticmethod
    def LinkResolves(value: Any, res=None, ctx=None, type: str = None, **kwargs) -> str:
        """The link points to a record that exists in the bundle (of the expected type)."""
        if _ref_str(value) is None:
            return "FAIL"
        target = ctx.resolve(value)
        if target is None:
            return "FAIL"
        if type and target.get("resourceType") != type:
            return "FAIL"
        return "PASS"

    @staticmethod
    def AdministrationHasOutcome(value: Any, res=None, ctx=None, **kwargs) -> str:
        """A completed administration has an exposure-outcome record linked to it."""
        if not res or res.get("resourceType") != "MedicationAdministration":
            return "SKIP"
        me = f"MedicationAdministration/{res.get('id')}"
        for key, rec in ctx.bundle_index.items():
            if rec.get("resourceType") != "Observation":
                continue
            codes = _deep_get(rec, "code.coding.code")
            if OUTCOME_CODE not in codes:
                continue
            if any(_ref_str(v) == me for v in _residual_get(rec, "/administration_documentation_id")):
                return "PASS"
        return "FAIL"

    @staticmethod
    def OutcomeAfterAdministration(value: Any, res=None, ctx=None, **kwargs) -> str:
        """The outcome's observation period starts at or after its linked administration."""
        admin = ctx.resolve(value)
        starts = _deep_get(res or {}, "effectivePeriod.start")
        start = _when(starts[0]) if starts else None
        given = _when(admin.get("effectiveDateTime")) if admin else None
        if start is None or given is None:
            return "SKIP"
        if (start.tzinfo is None) != (given.tzinfo is None):
            return "SKIP"
        return "PASS" if start >= given else "FAIL"


class PIQIEvaluator:
    def __init__(
        self,
        sam_library_path: str,
        profile_paths: List[str],
        loinc_codes: Optional[Set[str]] = None,
        cpt_codes: Optional[Set[str]] = None,
        plausibility_cfg: Optional[Dict[str, Any]] = None,
        rxnorm_cache: Optional[str] = None,
    ):
        self.sam_defs: Dict[str, SamSpec] = self._load_sam_library(sam_library_path)
        self.plausibility_cfg = plausibility_cfg or {}
        self.enumerated_value_sets: Dict[str, List[Any]] = {}
        self.profiles: Dict[str, List[StepSpec]] = self._load_profiles(profile_paths)
        self.value_sets: Dict[str, Set[str]] = {
            "LOINC": loinc_codes or set(),
            "CPT": cpt_codes or set(),
        }
        self.rxnorm = RxNormTerminology(rxnorm_cache) if rxnorm_cache else None
        # DALI addition 3: SAMs listed here also receive the whole bundle (ctx)
        self.context_sams: Set[str] = {
            "DALI_RecordsSamePatient", "DALI_LinkResolves",
            "DALI_AdministrationHasOutcome", "DALI_OutcomeAfterAdministration",
        }
        self.sam_dispatch: Dict[str, Callable[..., str]] = {
            "Attr_IsPopulated": SAM.Attr_IsPopulated,
            "Attr_IsNumeric": SAM.Attr_IsNumeric,
            "Attr_IsDate": SAM.Attr_IsDate,
            "Attr_IsTime": SAM.Attr_IsTime,
            "Attr_IsTimestamp": SAM.Attr_IsTimestamp,
            "Attr_MatchesRegex": SAM.Attr_MatchesRegex,
            "Attr_IsTimestampTz": SAM.Attr_IsTimestampTz,
            "Attr_InList": SAM.Attr_InList,
            "Concept_HasCodeSystem": SAM.Concept_HasCodeSystem,
            "Concept_HasDisplay": SAM.Concept_HasDisplay,
            "Concept_HasCode": SAM.Concept_HasCode,
            "Concept_IsComplete": SAM.Concept_IsComplete,
            "Concept_IsValidMember": lambda value, **p: SAM.Concept_IsValidMember(
                value, value_sets=self.value_sets, rxnorm=self.rxnorm, **p
            ),
            "Concept_IsConsistent": lambda value, **p: SAM.Concept_IsConsistent(
                value, rxnorm=self.rxnorm, **p
            ),
            "Attr_IsPastDate": SAM.Attr_IsPastDate,
            "DALI_RecordsSamePatient": DALI.RecordsSamePatient,
            "DALI_LinkResolves": DALI.LinkResolves,
            "DALI_AdministrationHasOutcome": DALI.AdministrationHasOutcome,
            "DALI_OutcomeAfterAdministration": DALI.OutcomeAfterAdministration,
            "ObservationValue_IsNumeric": SAM.ObservationValue_IsNumeric,
            "RangeValue_IsComplete": SAM.RangeValue_IsComplete,
            "RangeValue_IsValid": SAM.RangeValue_IsValid,
            "LabResult_ValueIsPlausible": SAM.LabResult_ValueIsPlausible,
            "Observation_UnitAllowed": lambda value, **p: SAM.Observation_UnitAllowed(
                value, **p
            ),
            "Observation_ValueWithinRange": lambda value, **p: SAM.Observation_ValueWithinRange(
                value, **p
            ),
        }

    def _load_sam_library(self, path: str) -> Dict[str, SamSpec]:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        out: Dict[str, SamSpec] = {}
        for item in data.get("sams", []):
            # Accepts SAM Guide v1.1 field names (and the older short names).
            out[item["mnemonic"]] = SamSpec(
                mnemonic=item["mnemonic"],
                dimension=item.get("HDQTDimensionMnemonic") or item.get("dimension", ""),
                entity_type=item.get("inputType") or item.get("entity_type", ""),
                prereq=(item.get("prerequisiteSAMMnemonic") or item.get("prerequisite")) or None,
                exec_type=item.get("executionType") or item.get("exec_type", "Primitive_Logic"),
                params_schema=item.get("parameters") or item.get("params_schema"),
            )
        return out

    def _load_profiles(self, paths: List[str]) -> Dict[str, List[StepSpec]]:
        profs: Dict[str, List[StepSpec]] = {}
        for p in paths:
            y = json.loads(Path(p).read_text(encoding="utf-8"))
            name = y["profile"]["name"]
            # Enumerated value sets used by Attr_InList (Parameter_1 = set mnemonic)
            self.enumerated_value_sets.update(y["profile"].get("valueSets", {}))
            steps: List[StepSpec] = []
            for s in y["profile"]["steps"]:
                steps.append(
                    StepSpec(
                        id=s["id"],
                        resource=s["resource"],
                        path=s["path"],
                        sam=s["sam"],
                        params=s.get("params", {}),
                        effect=s.get("effect", "Scoring"),
                        weight=float(s.get("weight", 1.0)),
                        critical=bool(s.get("critical", False)),
                        condition=s.get("condition"),
                        where=s.get("where"),
                    )
                )
            profs[name] = steps
        return profs

    def evaluate_bundle(self, bundle: Dict[str, Any], profile_name: str) -> Result:
        steps = self.profiles.get(profile_name) or []
        entries = bundle.get("entry") or []
        by_type: Dict[str, List[Dict[str, Any]]] = {}
        for e in entries:
            r = e.get("resource") or {}
            by_type.setdefault(r.get("resourceType", "Unknown"), []).append(r)

        # DALI addition 3: index every record in the bundle so references can be
        # followed and cross-record SAMs can see the whole patient.
        self.bundle_index = {
            f"{e['resource'].get('resourceType')}/{e['resource'].get('id')}": e["resource"]
            for e in entries if e.get("resource")
        }

        message_header = (by_type.get("MessageHeader") or [{}])[0]
        sending = (message_header.get("source") or {}).get("name")
        msg_id = message_header.get("id")

        numerator = 0.0
        denominator = 0.0
        weighted_num = 0.0
        weighted_den = 0.0
        critical_fails = 0
        details: List[Dict[str, Any]] = []

        for step in steps:
            resources = by_type.get(step.resource, [])
            if not resources:
                continue

            for res in resources:
                if step.where and not self._matches_where(res, step.where):
                    continue  # DALI addition 2: resource filter
                if step.condition:
                    cond_sam = step.condition.get("sam")
                    cond_params = step.condition.get("params", {})
                    cond_val = self._extract_value(res, step.path)
                    cond_status = self._run_sam(
                        cond_sam, cond_val, res=res, params=cond_params
                    )
                    if cond_status != "PASS":
                        continue

                values = self._extract_value(res, step.path)
                if not values:
                    values = [None]

                for v in values:
                    sam_def = self.sam_defs.get(step.sam)
                    if sam_def and sam_def.prereq is not None:
                        pr = sam_def.prereq
                        prereq_status = self._run_sam(
                            pr, v, res=res, params=step.params
                        )
                        if prereq_status == "SKIP":
                            continue
                        if prereq_status == "FAIL":
                            if step.effect == "Scoring":
                                denominator += 1
                                weighted_den += step.weight
                                details.append(
                                    self._mk_detail(step, res, v, pr, "FAIL")
                                )
                                if step.critical:
                                    critical_fails += 1
                            continue

                    status = self._run_sam(step.sam, v, res=res, params=step.params)

                    if status == "SKIP":
                        details.append(self._mk_detail(step, res, v, step.sam, "SKIP"))
                        continue

                    if step.effect == "Scoring":
                        denominator += 1
                        weighted_den += step.weight
                        if status == "PASS":
                            numerator += 1
                            weighted_num += step.weight
                        details.append(self._mk_detail(step, res, v, step.sam, status))
                        if step.critical and status == "FAIL":
                            critical_fails += 1

        idx = 100.0 * numerator / denominator if denominator else None
        w_idx = 100.0 * weighted_num / weighted_den if weighted_den else None

        return {
            "messageId": msg_id,
            "sendingFacility": sending,
            "piqiIndex": round(idx, 2) if idx is not None else None,
            "piqiWeightedIndex": round(w_idx, 2) if w_idx is not None else None,
            "numerator": int(numerator),
            "denominator": int(denominator),
            "weightedNumerator": weighted_num,
            "weightedDenominator": weighted_den,
            "criticalFailureCount": critical_fails,
            "details": details,
        }

    def _mk_detail(
        self, step: StepSpec, res: Dict[str, Any], value: Any, sam: str, status: str
    ) -> Dict[str, Any]:
        sam_def = self.sam_defs.get(sam, SamSpec(sam, "", ""))
        return {
            "stepId": step.id,
            "resourceType": res.get("resourceType"),
            "resourceId": res.get("id"),
            "path": step.path,
            "sam": sam,
            "status": status,
            "dimension": sam_def.dimension,
            "mnemonic": sam_def.mnemonic,
            "entity_type": sam_def.entity_type,
            "prerequisite": sam_def.prereq,
            "params_schema": sam_def.params_schema,
            "severity": "critical" if step.critical else "standard",
            "values": value,
            "valuePreview": _value_preview(value),
        }

    def resolve(self, ref: Any) -> Optional[Dict[str, Any]]:
        """DALI addition 3: the record a reference points to, or None if it is not in the bundle."""
        if isinstance(ref, dict):
            ref = ref.get("reference")
        if not isinstance(ref, str):
            return None
        return getattr(self, "bundle_index", {}).get(ref.split("/_history")[0].split("://")[-1].split("/fhir/")[-1])

    def _matches_where(self, resource: Dict[str, Any], where: Dict[str, Any]) -> bool:
        """DALI addition 2: True if the resource's field has one of the listed values."""
        found = self._extract_value(resource, where["path"])
        return any(v in where["in"] for v in found)

    def _extract_value(self, resource: Dict[str, Any], path: str) -> List[Any]:
        if path.startswith("range:"):  # DALI addition 4: a FHIR Period read as a PIQI RangeValue
            return [
                {"lowValue": p.get("start"), "highValue": p.get("end"),
                 "text": f"{p.get('start')} to {p.get('end')}"} if isinstance(p, dict) else None
                for p in (self._extract_value(resource, path[len("range:"):]) or [None])
            ]
        if "->" in path:  # DALI addition 3: follow a reference, then keep reading
            first, rest = path.split("->", 1)
            out: List[Any] = []
            for ref in self._extract_value(resource, first):
                target = self.resolve(ref)
                out.extend(self._extract_value(target, rest) if target else [None])
            return out
        if path.startswith("residual:"):  # DALI addition 1
            return _residual_get(resource, path[len("residual:"):])
        if resource.get("resourceType") == "Observation" and path == "value[x]":
            out = []
            for k in [
                "valueQuantity",
                "valueString",
                "valueCodeableConcept",
                "valueDateTime",
            ]:
                if k in resource:
                    out.append(resource[k])
            return out or [None]
        return _deep_get(resource, path)

    def _run_sam(
        self, mnemonic: str, value: Any, res: Dict[str, Any], params: Dict[str, Any]
    ) -> str:
        fn = self.sam_dispatch.get(mnemonic)
        if not fn:
            return "SKIP"
        if mnemonic == "Attr_InList":
            params = dict(params or {})
            params.setdefault("enumerated_value_sets", self.enumerated_value_sets)
        if mnemonic in self.context_sams:  # DALI addition 3: cross-record SAMs
            return fn(value, res=res, ctx=self, **params)
        if mnemonic in {"Observation_UnitAllowed", "Observation_ValueWithinRange"}:
            params = dict(params or {})
            params.setdefault("plausibility_cfg", self.plausibility_cfg)
            return fn(res, **params)
        return fn(
            value if "LabResult_ValueIsPlausible" not in mnemonic else res, **params
        )


def _default_ref_dir() -> Path:
    env_dir = os.getenv("PIQI_REF_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    here = Path(__file__).resolve()
    candidate = here.parent.parent / "ref"
    return candidate if candidate.exists() else Path.cwd() / "ref"


def load_loinc_codes_from_csv(path: str | None = None) -> set[str]:
    import csv

    if path is None:
        path = _default_ref_dir() / "loinc.csv"
    path = Path(path)
    codes: set[str] = set()
    with path.open(newline="", encoding="utf-8", errors="ignore") as f:
        sample = f.read(4096)
        f.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample)
        except Exception:
            dialect = csv.excel
        reader = csv.DictReader(f, dialect=dialect)
        candidates = [
            c
            for c in (reader.fieldnames or [])
            if c and c.lower() in {"loinc_num", "loinc", "code"}
        ]
        col = candidates[0] if candidates else (reader.fieldnames or [""])[0]
        for row in reader:
            code = (row.get(col) or "").strip().upper()
            if code:
                codes.add(code)
    return codes


def load_cpt_codes_from_csv(path: str | None = None) -> set[str]:
    import csv

    if path is None:
        path = _default_ref_dir() / "cpt.csv"
    path = Path(path)
    codes: set[str] = set()
    with path.open(newline="", encoding="utf-8", errors="ignore") as f:
        reader = csv.DictReader(f)
        candidates = [
            c
            for c in (reader.fieldnames or [])
            if c and c.lower() in {"code", "cpt", "cpt code", "cpt_code"}
        ]
        col = candidates[0] if candidates else (reader.fieldnames or [""])[0]
        for row in reader:
            code = (row.get(col) or "").strip().upper()
            if code:
                codes.add(code)
    return codes
