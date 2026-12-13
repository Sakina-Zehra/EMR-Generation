#!/usr/bin/env python3
"""Builds the extra-batch Synthea modules as COPIES of the existing ones, in a separate folder.

Nothing under src/ is edited. Synthea only reads the new folder when you pass  -d batch_modules.

Run from the repo root (the folder with src/):   python build_batch_modules.py
Writes:
  batch_modules/ra_batch.json                              copy of rheumatoid_arthritis.json (forced test settings)
  batch_modules/rheumatology/ra_batch_escalation.json      copy of ra_biologic_escalation.json + earlier-drug history
  batch_modules/asthma_batch.json                          copy of asthma.json (late era, always escalates)
  batch_modules/pulmonology/asthma_batch_escalation.json   copy of asthma_biologic_escalation.json + new test cases

RA batch (Cimzia only; Humana Part D rule "two of: adalimumab / Enbrel / Rinvoq"):
  Every patient is made Medicare age (RA starts at 62-68) and gets Cimzia. Before the infliximab step it gets earlier,
  stopped (ineffective) courses of: Humira+Enbrel, Humira+Rinvoq, Enbrel+Rinvoq (two of three), or Humira only / Enbrel only.
  Rinvoq is only used when the date is 2020 or later; otherwise the patient falls back to Humira+Enbrel.
Asthma batch (late era = 2022+, Xolair syringe at UHC/Humana):
  dupixent  an active Dupixent order when the new biologic starts (the existing concurrent_biologic path, Dupixent instead of Nucala)
  no_fev1   every ACT and FEV1 Observation is skipped
  names     a second order for the same Xolair syringe under the generic name (omalizumab), same visit
  pass      nothing changed
Case labels are NOT trusted: select_fresh_batch.py re-reads every generated chart and keeps only those that really match.
"""
import copy, json, os, sys

ROOT = os.getcwd()
MODS = os.path.join(ROOT, "src", "main", "resources", "modules")
OUT = os.path.join(ROOT, "batch_modules")
ACT_FEV1_LOINC = {"82668-5", "20152-5", "19926-5", "20157-4", "20155-8"}


def load(rel):
    return json.load(open(os.path.join(MODS, rel), encoding="utf-8"))


def save(mod, rel):
    p = os.path.join(OUT, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    json.dump(mod, open(p, "w", encoding="utf-8"), indent=2, ensure_ascii=False)
    print("wrote", os.path.relpath(p, ROOT))


def targets(s):
    if "direct_transition" in s:
        yield s["direct_transition"]
    for key in ("distributed_transition", "conditional_transition"):
        for t in s.get(key, []):
            yield t["transition"]
    for t in s.get("complex_transition", []):
        if "transition" in t:
            yield t["transition"]
        for d in t.get("distributions", []):
            yield d["transition"]


def retarget(s, mapping):
    """Rewrite every transition target in state s through mapping (old name -> new name)."""
    if "direct_transition" in s:
        s["direct_transition"] = mapping.get(s["direct_transition"], s["direct_transition"])
    for key in ("distributed_transition", "conditional_transition"):
        for t in s.get(key, []):
            t["transition"] = mapping.get(t["transition"], t["transition"])
    for t in s.get("complex_transition", []):
        if "transition" in t:
            t["transition"] = mapping.get(t["transition"], t["transition"])
        for d in t.get("distributions", []):
            d["transition"] = mapping.get(d["transition"], d["transition"])


attr_is = lambda a, v: {"condition_type": "Attribute", "attribute": a, "operator": "==", "value": v}
year_ge = lambda y: {"condition_type": "Date", "operator": ">=", "year": y}


# =========================================================================== RA
PRIOR = {  # RxNorm codes looked up in RxNav
    "Humira": ("1655728", "0.8 ML adalimumab 50 MG/ML Auto-Injector [Humira]", 40, 2, "weeks"),
    "Enbrel": ("1653225", "1 ML etanercept 50 MG/ML Auto-Injector [Enbrel]", 50, 1, "weeks"),
    "Rinvoq": ("2196900", "24 HR upadacitinib 15 MG Extended Release Oral Tablet [Rinvoq]", 15, 1, "days"),
}


def build_ra():
    base = load("rheumatoid_arthritis.json")
    B = base["states"]
    base["name"] = "RA batch (extra matcher test cases, Cimzia + Humana Part D)"
    base.setdefault("remarks", []).append("--- EXTRA BATCH (copy, run with -d batch_modules -m ra_batch): onset age 62-68 so the patient is Medicare age at the biologic request; "
                                          "scenario forced to pass; calls rheumatology/ra_batch_escalation ---")
    B["Delay_Until_Arthritis"]["range"] = {"low": 62, "high": 68, "unit": "years"}
    B["RA_PA_Scenario_Dice"]["distributed_transition"] = [{"distribution": 1.0, "transition": "Scenario_pass"}]
    B["RA_Biologic_Escalation_Call"]["submodule"] = "rheumatology/ra_batch_escalation"
    save(base, "ra_batch.json")

    esc = load("rheumatology/ra_biologic_escalation.json")
    S = esc["states"]
    esc["name"] = "RA batch escalation (earlier adalimumab / Enbrel / Rinvoq courses, then infliximab, then Cimzia)"
    esc["remarks"].append("--- EXTRA BATCH COPY: adds states Batch_Case_Dice .. Prior_Done; forces Cimzia; Cimzia from 2010 ---")

    # entry: pick the case, then the usual era check
    S["Initial"]["direct_transition"] = "Batch_Case_Dice"
    cases = ["hum_enb", "hum_rin", "enb_rin", "fail_hum", "fail_enb"]
    S["Batch_Case_Dice"] = {"type": "Simple", "remarks": ["Equal split between the five cases. Rinvoq cases fall back to hum_enb before 2020 (Rinvoq approved Aug 2019)."],
                            "distributed_transition": [{"distribution": 0.2, "transition": f"Set_Case_{c}"} for c in cases]}
    for c in cases:
        nxt = "Rinvoq_Date_Gate" if "rin" in c else "Biologic_Era_Check"
        S[f"Set_Case_{c}"] = {"type": "SetAttribute", "attribute": "ra_batch_case", "value": c, "direct_transition": nxt}
    S["Rinvoq_Date_Gate"] = {"type": "Simple", "conditional_transition": [
        {"condition": year_ge(2020), "transition": "Biologic_Era_Check"}, {"transition": "Set_Case_hum_enb"}]}
    # Cimzia exists from 2009; use 2010 so the first courses also fit the era
    S["Biologic_Era_Check"]["conditional_transition"] = [{"condition": year_ge(2010), "transition": "Prior_Slot1_Select"}, {"transition": "Terminal"}]

    def when(*vals):
        return [{"condition": attr_is("ra_batch_case", v), "transition": None} for v in vals]

    S["Prior_Slot1_Select"] = {"type": "Simple", "conditional_transition": [
        *[{"condition": attr_is("ra_batch_case", c), "transition": "Prior_1_Humira_Visit1"} for c in ("hum_enb", "hum_rin", "fail_hum")],
        *[{"condition": attr_is("ra_batch_case", c), "transition": "Prior_1_Enbrel_Visit1"} for c in ("enb_rin", "fail_enb")],
        {"transition": "Prior_Done"}]}
    S["Prior_Slot2_Select"] = {"type": "Simple", "conditional_transition": [
        {"condition": attr_is("ra_batch_case", "hum_enb"), "transition": "Prior_2_Enbrel_Visit1"},
        {"condition": attr_is("ra_batch_case", "hum_rin"), "transition": "Prior_2_Rinvoq_Visit1"},
        {"condition": attr_is("ra_batch_case", "enb_rin"), "transition": "Prior_2_Rinvoq_Visit1"},
        {"transition": "Prior_Done"}]}
    S["Prior_Done"] = {"type": "Simple", "direct_transition": "RA_Biologic_Candidacy_Encounter"}

    for slot in (1, 2):
        after = "Prior_Slot2_Select" if slot == 1 else "Prior_Done"
        for drug, (code, disp, amt, per, unit) in PRIOR.items():
            p = f"Prior_{slot}_{drug}"
            dose_unit_period = {"amount": amt, "frequency": 1, "period": per, "unit": unit, "dose_unit": "mg"}
            S[f"{p}_Visit1"] = {"type": "Encounter", "encounter_class": "ambulatory", "reason": "ra_condition",
                                "codes": [{"system": "SNOMED-CT", "code": "185347001", "display": "Encounter for problem (procedure)"}],
                                "direct_transition": f"{p}_Order",
                                "remarks": [f"Earlier {drug} course (batch case): started at this visit."]}
            S[f"{p}_Order"] = {"type": "MedicationOrder", "reason": "ra_condition",
                               "codes": [{"system": "RxNorm", "code": code, "display": disp}], "chronic": True,
                               "prescription": {"dosage": dose_unit_period, "duration": {"quantity": 16, "unit": "weeks"}},
                               "direct_transition": f"{p}_EndVisit1"}
            S[f"{p}_EndVisit1"] = {"type": "EncounterEnd", "direct_transition": f"{p}_Wait"}
            S[f"{p}_Wait"] = {"type": "Delay", "exact": {"quantity": 16, "unit": "weeks"}, "direct_transition": f"{p}_Visit2"}
            S[f"{p}_Visit2"] = {"type": "Encounter", "encounter_class": "ambulatory", "reason": "ra_condition",
                                "codes": [{"system": "SNOMED-CT", "code": "185389009", "display": "Follow-up visit (procedure)"}],
                                "direct_transition": f"{p}_Stop", "remarks": [f"{drug} not effective: stopped."]}
            S[f"{p}_Stop"] = {"type": "MedicationEnd", "codes": [{"system": "RxNorm", "code": code, "display": disp}],
                              "reason": {"system": "SNOMED-CT", "code": "182841002", "display": "Dr stopped drugs - ineffective"},
                              "direct_transition": f"{p}_EndVisit2"}
            S[f"{p}_EndVisit2"] = {"type": "EncounterEnd", "direct_transition": f"{p}_Gap"}
            S[f"{p}_Gap"] = {"type": "Delay", "exact": {"quantity": 4, "unit": "weeks"}, "direct_transition": after}

    # force Cimzia as the requested drug
    S["Requested_Drug_By_Date"].pop("conditional_transition", None)
    S["Requested_Drug_By_Date"]["direct_transition"] = "Choose_Cimzia"
    save(esc, "rheumatology/ra_batch_escalation.json")


# =========================================================================== asthma
def build_asthma():
    base = load("asthma.json")
    B = base["states"]
    base["name"] = "Asthma batch (extra matcher test cases)"
    base.setdefault("remarks", []).append("--- EXTRA BATCH (copy, run with -d batch_modules -m asthma_batch): late era (2022+), always escalates ---")
    B["PA_Era_Dice"]["distributed_transition"] = [{"distribution": 0.0, "transition": "PA_Era_Early"}, {"distribution": 1.0, "transition": "PA_Era_Late"}]
    B["Escalation_Trigger"]["distributed_transition"] = [{"distribution": 1.0, "transition": "Asthma_Biologic_Escalation"},
                                                         {"distribution": 0.0, "transition": "Potential_Asthma_Attack"}]
    B["Asthma_Biologic_Escalation"]["submodule"] = "pulmonology/asthma_batch_escalation"
    save(base, "asthma_batch.json")

    esc = load("pulmonology/asthma_biologic_escalation.json")
    S = esc["states"]
    esc["name"] = "Asthma batch escalation (Dupixent combination / no ACT-FEV1 / brand+generic names)"
    esc["remarks"].append("--- EXTRA BATCH COPY: Scenario_Dice replaced; Nucala -> Dupixent; new scenarios no_fev1 and names ---")

    # 1. scenario dice
    for name, val in (("no_fev1", "no_fev1"), ("names", "names")):
        S[f"Scenario_{name}"] = {"type": "SetAttribute", "attribute": "asthma_pa_test_scenario", "value": val, "direct_transition": "Drug_Choice"}
    S["Scenario_Dice"]["distributed_transition"] = [
        {"distribution": 0.15, "transition": "Scenario_pass"},
        {"distribution": 0.35, "transition": "Scenario_concurrent_biologic"},
        {"distribution": 0.25, "transition": "Scenario_no_fev1"},
        {"distribution": 0.25, "transition": "Scenario_names"}]

    # 2. Nucala -> Dupixent (same state, same position: it is ordered and never stopped)
    n = S.pop("Start_Nucala")
    n["codes"] = [{"system": "RxNorm", "code": "2375329", "display": "2 ML dupilumab 150 MG/ML Auto-Injector [Dupixent]"}]
    n["prescription"] = {"dosage": {"amount": 300, "frequency": 1, "period": 2, "unit": "weeks", "dose_unit": "mg"},
                         "duration": {"quantity": 2, "unit": "weeks"}}
    n["remarks"] = ["Batch scenario concurrent_biologic: Dupixent 300 mg every 2 weeks still active when the new biologic starts."]
    S["Start_Dupixent"] = n
    for s in S.values():
        retarget(s, {"Start_Nucala": "Start_Dupixent"})

    # 3. no_fev1: skip every ACT / FEV1 Observation
    obs = [k for k, v in S.items() if v["type"] == "Observation" and v["codes"][0]["code"] in ACT_FEV1_LOINC]
    skip = {k: f"Skip_{k}" for k in obs}
    nxt = {k: S[k]["direct_transition"] for k in obs}
    for k, v in list(S.items()):
        retarget(v, skip)
    for k in obs:
        S[skip[k]] = {"type": "Simple", "remarks": ["Batch scenario no_fev1: this ACT/FEV1 result is not recorded."],
                      "conditional_transition": [{"condition": attr_is("asthma_pa_test_scenario", "no_fev1"), "transition": skip.get(nxt[k], nxt[k])},
                                                 {"transition": k}]}

    # 4. names: a second order for the same syringe under the generic name (same visit)
    pfs = [k for k, v in S.items() if v["type"] == "MedicationOrder" and v["codes"][0]["code"] == "2058946"]
    for k in pfs:
        dup = copy.deepcopy(S[k])
        dup["codes"] = [{"system": "RxNorm", "code": "2058943", "display": "1 ML omalizumab 150 MG/ML Prefilled Syringe"}]
        dup["remarks"] = ["Batch scenario names: same drug ordered again under its generic name."]
        dup.pop("assign_to_attribute", None)
        after = S[k]["direct_transition"]
        S[f"Dup_{k}"] = {**dup, "direct_transition": after}
        S[f"Names_Check_{k}"] = {"type": "Simple", "conditional_transition": [
            {"condition": attr_is("asthma_pa_test_scenario", "names"), "transition": f"Dup_{k}"}, {"transition": after}]}
        S[k]["direct_transition"] = f"Names_Check_{k}"
    save(esc, "pulmonology/asthma_batch_escalation.json")


if __name__ == "__main__":
    if not os.path.isdir(MODS):
        sys.exit("Run this from the repo root (the folder that contains src/).")
    build_ra()
    build_asthma()
    print("done. Use:  -d batch_modules -m ra_batch   or   -d batch_modules -m asthma_batch")
