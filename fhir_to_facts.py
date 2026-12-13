r"""
fhir_to_facts.py  -  turn a Synthea FHIR patient bundle into a small "facts" JSON (C2).

The matcher reads facts files, never raw FHIR. One facts file per patient, for the patient's
first biologic request (Cimzia / Orencia / Simponi Aria / Xolair / Tezspire).

Usage (from the EMR_synthetic folder):
    python fhir_to_facts.py output_ra/fhir/Brunilda665_....json          -> facts/<patient>.facts.json
    python fhir_to_facts.py output_ra/fhir                                -> one file per biologic patient
    python fhir_to_facts.py output_asthma/fhir --out facts_asthma
The practitionerInformation*.json in the same folder is found automatically (needed for the
prescriber's specialty); pass --practitioners <file> to use another one.

Every fact looks like:
    "total_ige": {"value": 108, "unit": "IU/mL", "date": "2006-03-14",
                  "status": "found", "evidence": [{"resource": "Observation/<id>", ...}]}
status is "found" (value came from the chart) or "missing" (nothing in the chart - the matcher
should say Missing, never Not Met). Counts that the chart always records (ED visits,
oral-steroid bursts...) are "found" even when the count is 0.

Facts are computed "as of" the request date (initial request). The "continuation" block holds
the facts for a renewal, computed at the last follow-up in the chart.
"""
import argparse
import glob
import json
import os
import sys
from datetime import date

SCHEMA_VERSION = "facts-0.1"

# ---- codes used by our Synthea modules -------------------------------------------------------
RA_BIOLOGICS = {"795081": "Cimzia", "616015": "Orencia", "1431647": "Simponi Aria"}
ASTHMA_BIOLOGICS = {"1657212": ("Xolair", "vial (clinic)"), "2058946": ("Xolair", "prefilled syringe"),
                    "2587800": ("Tezspire", "vial (clinic)"), "2587806": ("Tezspire", "prefilled syringe"),
                    "2628923": ("Tezspire", "pen")}
INFLIXIMAB = {"1790546": "Inflectra", "213361": "Remicade"}
OTHER_ASTHMA_BIOLOGICS = {"1720606": "Nucala", "2375329": "Dupixent"}
ALL_BIOLOGICS = {**RA_BIOLOGICS, **{k: v[0] for k, v in ASTHMA_BIOLOGICS.items()},
                 **INFLIXIMAB, **OTHER_ASTHMA_BIOLOGICS}
METHOTREXATE, NAPROXEN, PREDNISONE = "105585", "198014", "312615"
ICS_LABA = {"896229": "high", "896209": "medium"}          # fluticasone/salmeterol 500/50, 250/50
ICS_ONLY = {"896001": "low"}                                # fluticasone 110 mcg
MONTELUKAST, ALBUTEROL = "200224", "745752"
LOINC = {"cdai": "75847-4", "crp": "1988-5", "esr": "4537-7", "weight": "29463-7",
         "ige": "19113-0", "eos": "711-2", "fev1_pct": "20152-5", "fev1_fvc": "19926-5",
         "fev1_pre": "20157-4", "fev1_post": "20155-8", "act": "82668-5", "rescue_use": "82672-7"}
SPECIFIC_IGE = {"6095-4": "dust mite", "6833-8": "cat dander"}
PRICK_TEST, SPIROMETRY = "37968009", "127783003"
URGENT_CARE = "702927004"
STOPPED_INEFFECTIVE, STOPPED_SIDE_EFFECT = "182841002", "182842009"
NUCC = {"207RR0500X": "Rheumatology", "207K00000X": "Allergy & Immunology",
        "207RP1001X": "Pulmonary Disease", "208D00000X": "General Practice"}

d = lambda s: date.fromisoformat(s[:10])


def found(value, evidence=None, **extra):
    out = {"value": value, "status": "found"}
    out.update({k: v for k, v in extra.items() if v is not None})
    out["evidence"] = evidence or []
    return out


def missing(note=None):
    out = {"value": None, "status": "missing", "evidence": []}
    if note:
        out["note"] = note
    return out


def ref(r, display=None, when=None):
    e = {"resource": f"{r['resourceType']}/{r['id']}"}
    if when:
        e["date"] = when.isoformat()
    if display:
        e["display"] = display
    return e


def load_specialties(path):
    by_ref = {}
    for f in ([path] if path and os.path.isfile(path) else glob.glob(os.path.join(path or ".", "*practitionerInformation*.json"))):
        for e in json.load(open(f, encoding="utf-8"))["entry"]:
            r = e["resource"]
            if r["resourceType"] != "PractitionerRole":
                continue
            codes = sorted({c["code"] for s in r.get("specialty", []) for c in s.get("coding", [])})
            prac = r.get("practitioner", {})
            if prac.get("reference"):
                by_ref[prac["reference"]] = codes
            ident = prac.get("identifier", {})
            if ident:
                by_ref[f"Practitioner?identifier={ident.get('system')}|{ident.get('value')}"] = codes
    return by_ref


def patient_facts(path, specialties):
    R = [e["resource"] for e in json.load(open(path, encoding="utf-8"))["entry"]]
    meds = {"urn:uuid:" + r["id"]: r for r in R if r["resourceType"] == "Medication"}

    def coding(r):
        c = r.get("medicationCodeableConcept") or meds[r["medicationReference"]["reference"]]["code"]
        return c["coding"][0]

    def dose(r):
        try:
            dq = r["dosageInstruction"][0]["doseAndRate"][0]["doseQuantity"]
            return dq.get("value"), dq.get("unit")
        except (KeyError, IndexError):
            return None, None

    def interval_weeks(r):
        try:
            rep = r["dosageInstruction"][0]["timing"]["repeat"]
        except (KeyError, IndexError):
            return None
        p, u, n = rep.get("period"), rep.get("periodUnit"), rep.get("frequency", 1) or 1
        if p is None:
            return None
        wk = p * {"wk": 1, "d": 1 / 7, "mo": 4.345, "h": 1 / 168}.get(u, 1)
        return round(wk / n, 3)

    def stop_reason(r):
        sr = r.get("statusReason", {}).get("coding", [])
        return (sr[0].get("code"), sr[0].get("display")) if sr else (None, None)

    mrs = [r for r in R if r["resourceType"] == "MedicationRequest"]
    targets = [r for r in mrs if coding(r)["code"] in RA_BIOLOGICS or coding(r)["code"] in ASTHMA_BIOLOGICS]
    if not targets:
        return None
    req = sorted([r for r in targets if r["status"] == "active"] or targets, key=lambda r: r["authoredOn"])[0]
    c0, t0 = coding(req)["code"], d(req["authoredOn"])
    disease = "rheumatoid_arthritis" if c0 in RA_BIOLOGICS else "asthma"
    drug = RA_BIOLOGICS.get(c0) or ASTHMA_BIOLOGICS[c0][0]
    product = drug if c0 in RA_BIOLOGICS else f"{drug} {ASTHMA_BIOLOGICS[c0][1]}"
    pat = next(r for r in R if r["resourceType"] == "Patient")
    age = (t0 - d(pat["birthDate"])).days // 365

    def obs(loinc, before=True, upto=None):
        out = []
        for r in R:
            if r["resourceType"] == "Observation" and r["code"]["coding"][0]["code"] == loinc and "valueQuantity" in r:
                t = d(r["effectiveDateTime"])
                if (before and t <= t0) or (not before and t > t0 and (upto is None or t <= upto)):
                    out.append((t, r["valueQuantity"]["value"], r["valueQuantity"].get("unit"), r))
        return sorted(out, key=lambda x: x[0])

    def obs_fact(loinc, before=True, which=-1, upto=None):
        xs = obs(loinc, before, upto)
        if not xs:
            return missing()
        t, v, u, r = xs[which]
        return found(v, [ref(r, r["code"]["coding"][0]["display"], t)], unit=u, date=t.isoformat())

    # ---- request ------------------------------------------------------------------------------
    dmg, dunit = dose(req)
    payer, payer_ev, best = None, None, None
    for r in R:
        if r["resourceType"] == "ExplanationOfBenefit":
            t = d(r["billablePeriod"]["start"])
            if t <= t0 and (best is None or t >= best):
                for c in r.get("contained", []):
                    if c["resourceType"] == "Coverage":
                        payer, payer_ev, best = c.get("type", {}).get("text"), ref(r, "Coverage.type", t), t
    requester = req.get("requester", {}).get("reference", "")
    npi = requester.split("|")[-1] if "|" in requester else None
    spec_codes = specialties.get(requester)
    admins = sorted(((d(r.get("effectiveDateTime") or r["effectivePeriod"]["start"]), r) for r in R
                     if r["resourceType"] == "MedicationAdministration" and coding(r)["code"] == c0), key=lambda x: x[0])

    request = {
        "drug": drug, "product": product, "rxnorm": c0, "request_date": t0.isoformat(),
        "dose": found(dmg, [ref(req, coding(req)["display"], t0)], unit=dunit),
        "interval_weeks": found(interval_weeks(req), [ref(req)]) if interval_weeks(req) else missing(),
        "administration_setting": "clinic" if admins else "self / pharmacy (home doses not recorded)",
        "requester_npi": npi,
        "prescriber_specialty": (found(spec_codes, [{"resource": requester}],
                                       display=[NUCC.get(c, c) for c in spec_codes])
                                 if spec_codes else missing("practitioner file not found or no specialty")),
        "payer": found(payer, [payer_ev]) if payer else missing(),
    }

    # ---- shared facts -------------------------------------------------------------------------
    facts = {}
    facts["age_years"] = found(age, [ref(pat, "Patient.birthDate")], birth_date=pat["birthDate"])
    facts["sex"] = found(pat.get("gender"), [ref(pat, "Patient.gender")])
    conds = []
    for r in R:
        if r["resourceType"] != "Condition":
            continue
        onset = d(r["onsetDateTime"]) if r.get("onsetDateTime") else None
        if onset and onset > t0:
            continue
        cs = r["code"]["coding"]
        conds.append({"snomed": next((c["code"] for c in cs if "snomed" in c["system"]), None),
                      "icd10": [c["code"] for c in cs if "icd-10" in c["system"]],
                      "display": cs[0]["display"],
                      "onset": onset.isoformat() if onset else None,
                      "active_at_request": not (r.get("abatementDateTime") and d(r["abatementDateTime"]) <= t0),
                      "evidence": ref(r)})
    active = [c for c in conds if c["active_at_request"]]
    facts["diagnoses"] = found(active, [c["evidence"] for c in active]) if active else missing()
    facts["diagnosis_icd10"] = (found(sorted({i for c in active for i in c["icd10"]}), [c["evidence"] for c in active])
                                if any(c["icd10"] for c in active) else missing())
    facts["weight_kg"] = obs_fact(LOINC["weight"])

    def courses(codes, before=True):
        """Group MedicationRequests by RxNorm into courses (first/last order, max dose, stop reason)."""
        out = {}
        for r in sorted(mrs, key=lambda r: r["authoredOn"]):
            c = coding(r)
            if c["code"] not in codes:
                continue
            t = d(r["authoredOn"])
            if before and t > t0:
                continue
            v, u = dose(r)
            co = out.setdefault(c["code"], {"rxnorm": c["code"], "display": c["display"], "first_order": t,
                                            "last_order": t, "max_dose": v, "unit": u, "active_at_request": False,
                                            "stop_reason": None, "evidence": []})
            co["last_order"] = t
            if v is not None and (co["max_dose"] is None or v > co["max_dose"]):
                co["max_dose"], co["max_dose_first_date"] = v, t
            if r["status"] == "active":
                co["active_at_request"] = True
            sc, sd = stop_reason(r)
            if sd:
                co["stop_reason"] = {"snomed": sc, "display": sd}
            co["evidence"].append(ref(r, None, t))
        for co in out.values():
            co["days_before_request"] = (t0 - co["first_order"]).days
            if co.get("max_dose_first_date"):
                co["days_at_max_dose_before_request"] = (t0 - co["max_dose_first_date"]).days
            for k in ("first_order", "last_order", "max_dose_first_date"):
                if isinstance(co.get(k), date):
                    co[k] = co[k].isoformat()
        return list(out.values())

    def course_fact(codes):
        cs = courses(codes)
        return found(cs, [e for c in cs for e in c["evidence"]]) if cs else found([], note="none in chart")

    others = {k: v for k, v in ALL_BIOLOGICS.items() if v != drug}
    conc = [c for c in courses(others) if c["active_at_request"]]
    facts["concurrent_biologics"] = found([c["display"] for c in conc], [e for c in conc for e in c["evidence"]])
    prior = [c for c in courses(others)]
    facts["prior_biologics"] = found(prior, [e for c in prior for e in c["evidence"]])

    # ---- disease-specific facts ---------------------------------------------------------------
    if disease == "rheumatoid_arthritis":
        facts["cdai_at_request"] = obs_fact(LOINC["cdai"])
        facts["crp_at_request"] = obs_fact(LOINC["crp"])
        facts["esr_at_request"] = obs_fact(LOINC["esr"])
        facts["methotrexate"] = course_fact({METHOTREXATE})
        intol = [r for r in R if r["resourceType"] == "AllergyIntolerance" and "6851" in json.dumps(r["code"])]
        facts["methotrexate_intolerance"] = found(bool(intol), [ref(r) for r in intol])
        facts["other_csdmards"] = found([], note="Synthea RA module only prescribes methotrexate")
        facts["infliximab"] = course_fact(set(INFLIXIMAB))
        facts["nsaid"] = course_fact({NAPROXEN})
        facts["oral_steroid"] = course_fact({PREDNISONE})
    else:
        facts["total_ige"] = obs_fact(LOINC["ige"])
        facts["blood_eosinophils"] = obs_fact(LOINC["eos"])
        sig = [(t, v, u, r) for code in SPECIFIC_IGE for (t, v, u, r) in obs(code)]
        facts["specific_ige_tests"] = (found([{"allergen": SPECIFIC_IGE[r["code"]["coding"][0]["code"]], "value": v,
                                               "unit": u, "date": t.isoformat(), "positive": v >= 0.35} for t, v, u, r in sig],
                                             [ref(r, None, t) for t, v, u, r in sig]) if sig else missing())
        pricks = [r for r in R if r["resourceType"] == "Procedure" and r["code"]["coding"][0]["code"] == PRICK_TEST
                  and d((r.get("performedPeriod") or {}).get("start") or r.get("performedDateTime")) <= t0]
        facts["skin_prick_test"] = (found(True, [ref(r, "Prick test") for r in pricks], note="result value not recorded")
                                    if pricks else missing())
        facts["fev1_pct_predicted"] = obs_fact(LOINC["fev1_pct"])
        facts["fev1_fvc_ratio_pct"] = obs_fact(LOINC["fev1_fvc"])
        pre, post = obs(LOINC["fev1_pre"]), obs(LOINC["fev1_post"])
        if pre and post:
            p0, p1 = pre[-1][1], post[-1][1]
            facts["bronchodilator_response"] = found(
                {"pre_L": p0, "post_L": p1, "change_mL": round((p1 - p0) * 1000), "change_pct": round((p1 - p0) / p0 * 100, 1),
                 "positive": (p1 - p0) >= 0.2 and (p1 - p0) / p0 >= 0.12},
                [ref(pre[-1][3], None, pre[-1][0]), ref(post[-1][3], None, post[-1][0])], date=post[-1][0].isoformat())
        else:
            facts["bronchodilator_response"] = missing()
        facts["act_score_at_request"] = obs_fact(LOINC["act"])
        ics = courses(set(ICS_LABA) | set(ICS_ONLY))
        for c in ics:
            c["dose_level"] = ICS_LABA.get(c["rxnorm"]) or ICS_ONLY.get(c["rxnorm"])
            c["type"] = "ICS + LABA" if c["rxnorm"] in ICS_LABA else "ICS only"
        facts["inhaled_corticosteroid"] = found(ics, [e for c in ics for e in c["evidence"]])
        facts["leukotriene_antagonist"] = course_fact({MONTELUKAST})
        facts["rescue_inhaler"] = course_fact({ALBUTEROL})
        in_year = lambda t: 0 <= (t0 - t).days <= 366
        bursts = [r for r in mrs if coding(r)["code"] == PREDNISONE and in_year(d(r["authoredOn"]))]
        facts["oral_steroid_bursts_12m"] = found(len(bursts), [ref(r, "predniSONE burst", d(r["authoredOn"])) for r in bursts],
                                                 dates=[d(r["authoredOn"]).isoformat() for r in bursts])
        encs = [r for r in R if r["resourceType"] == "Encounter" and in_year(d(r["period"]["start"]))]
        for key, pick in (("ed_visits_12m", lambda r: r["class"]["code"] == "EMER"),
                          ("inpatient_admissions_12m", lambda r: r["class"]["code"] == "IMP"),
                          ("urgent_care_visits_12m", lambda r: any(c.get("code") == URGENT_CARE for t in r.get("type", [])
                                                                   for c in t.get("coding", [])))):
            hits = [r for r in encs if pick(r)]
            facts[key] = found(len(hits), [ref(r, None, d(r["period"]["start"])) for r in hits])
        oc = [c for c in courses({PREDNISONE}) if c["active_at_request"]]
        facts["oral_steroid_maintenance"] = found(bool(oc), [e for c in oc for e in c["evidence"]],
                                                  note="Synthea gives prednisone as short bursts only")

    # facts our synthetic charts never contain (the matcher should report Missing)
    not_generated = {
        "asthma": ["exercise_challenge_test", "bronchial_challenge_test", "worsens_on_steroid_taper",
                   "established_under_uhc_prior_auth", "fev1_fvc_below_lln", "acq_score",
                   "prescriber_attestation_add_on_maintenance"],
        "rheumatoid_arthritis": ["prescriber_attestation_unable_to_self_administer", "rheumatoid_factor",
                                 "anti_ccp", "tuberculosis_screening"],
    }[disease]
    for k in not_generated:
        facts[k] = missing("not generated by our Synthea modules")

    # ---- continuation (renewal) facts ---------------------------------------------------------
    last_followup = max((d(r["effectiveDateTime"]) for r in R if r["resourceType"] == "Observation"
                         and d(r["effectiveDateTime"]) > t0), default=None)
    last_dose = admins[-1][0] if admins else None
    on_until = max([x for x in (last_followup, last_dose) if x], default=t0)
    cont = {"as_of": last_followup.isoformat() if last_followup else None,
            "last_clinic_dose": last_dose.isoformat() if last_dose else None,
            "months_on_drug": round((on_until - t0).days / 30.4, 1),
            "clinic_administrations": found(len(admins), [ref(r, None, t) for t, r in admins],
                                            dates=[t.isoformat() for t, r in admins]),
            "concurrent_biologics": facts["concurrent_biologics"]}
    if disease == "rheumatoid_arthritis":
        b, a = facts["cdai_at_request"], obs_fact(LOINC["cdai"], before=False)
        cont["cdai_latest"] = a
        cont["cdai_improved"] = (found(a["value"] < b["value"], b["evidence"] + a["evidence"], change=round(a["value"] - b["value"], 1))
                                 if b["status"] == a["status"] == "found" else missing())
        cont["methotrexate_still_active"] = found(any(r["status"] == "active" and coding(r)["code"] == METHOTREXATE for r in mrs))
    else:
        b, a = facts["act_score_at_request"], obs_fact(LOINC["act"], before=False)
        cont["act_latest"] = a
        cont["act_improved"] = (found(a["value"] > b["value"], b["evidence"] + a["evidence"], change=a["value"] - b["value"],
                                      controlled=a["value"] >= 20)
                                if b["status"] == a["status"] == "found" else missing())
        fb, fa = facts["fev1_pct_predicted"], obs_fact(LOINC["fev1_pct"], before=False)
        cont["fev1_pct_latest"] = fa
        cont["fev1_improved"] = (found(fa["value"] > fb["value"], fb["evidence"] + fa["evidence"], change=fa["value"] - fb["value"])
                                 if fb["status"] == fa["status"] == "found" else missing())
        cont["ics_still_active"] = found(any(r["status"] == "active" and coding(r)["code"] in ICS_LABA for r in mrs))

    return {
        "schema_version": SCHEMA_VERSION,
        "patient_id": pat["id"],
        "source_file": os.path.basename(path),
        "disease": disease,
        "request": request,
        "facts": facts,
        "continuation": cont,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", help="a patient .json or a folder of them")
    ap.add_argument("--practitioners", help="practitionerInformation*.json (default: same folder)")
    ap.add_argument("--out", default="facts", help="output folder (default: facts)")
    a = ap.parse_args()
    folder = a.path if os.path.isdir(a.path) else os.path.dirname(a.path) or "."
    files = sorted(glob.glob(os.path.join(a.path, "*.json"))) if os.path.isdir(a.path) else [a.path]
    files = [f for f in files if "Information" not in os.path.basename(f)]
    specialties = load_specialties(a.practitioners or folder)
    if not specialties:
        print("warning: no practitionerInformation file found - prescriber_specialty will be missing", file=sys.stderr)
    os.makedirs(a.out, exist_ok=True)
    n = 0
    for f in files:
        out = patient_facts(f, specialties)
        if out is None:
            continue
        name = os.path.splitext(os.path.basename(f))[0] + ".facts.json"
        with open(os.path.join(a.out, name), "w", encoding="utf-8") as fh:
            json.dump(out, fh, indent=2, ensure_ascii=False)
        n += 1
    print(f"wrote {n} facts file(s) to {a.out}/")


if __name__ == "__main__":
    main()
