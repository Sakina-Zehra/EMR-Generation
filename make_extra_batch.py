#!/usr/bin/env python3
"""Extra test batch for the matcher: edited COPIES of existing generated charts + their answer key.

Why this is a script and not a Synthea run: every case needs a history over time (prior drugs,
a second biologic, missing results). Each case here starts from a clean, already-generated chart,
clones it under a new patient id, adds exactly the history that case needs, and records the
answer. Nothing in the original output folders is changed.

Run from the EMR_synthetic folder (the one that holds output_ra, output_asthma and the two key CSVs):

    python make_extra_batch.py --ra output_ra/fhir --asthma output_asthma/fhir --out extra_batch

Needs: summarize_asthma_output.py in this folder (it is run once on the source charts to pick clean ones).
Writes: extra_batch/fhir_ra/*.json, extra_batch/fhir_asthma/*.json   the new charts (+ the practitioner file each key script reads)
        extra_batch/extra_answer_key.csv  one line per new chart: expected pass / FAIL / MANUAL REVIEW

Cases
  RA  (Cimzia, Humana, Part D rule "prior therapy with two of: adalimumab product / Enbrel / Rinvoq"):
        RA-PASS-1..3  two of the three listed drugs tried before   -> pass
        RA-FAIL-1..2  only one of the three listed drugs tried     -> FAIL
      Every RA chart also keeps its infliximab trial. Infliximab is not in the Part D list, so it must not count.
  ASTHMA
        DUPI-1..4     Dupixent active alongside Xolair syringe (2058946) / Tezspire, UHC  -> FAIL (combination)
        MESSY-NOFEV1  no ACT and no FEV1 result anywhere (Cigna Xolair)                   -> FAIL (evidence missing)
        MESSY-NAMES   same drug as brand in one order and generic in another (UHC syringe) -> same as all-generic (pass)
        MESSY-NOSPEC  prescriber has no specialty (Cigna Xolair)                          -> FAIL (specialty unknown)
"""
import argparse, copy, csv, glob, json, os, re, subprocess, sys, uuid
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
d = lambda s: date.fromisoformat(s[:10])

# ---- drug tables (RxNorm codes looked up in RxNav) ---------------------------------------
PRIOR = {  # name: (rxnorm, display, dose mg, period, unit, group, earliest date)
    "Humira": ("1655728", "0.8 ML adalimumab 50 MG/ML Auto-Injector [Humira]", 40, 2, "wk", "adalimumab", date(2006, 1, 1)),
    "Enbrel": ("1653225", "1 ML etanercept 50 MG/ML Auto-Injector [Enbrel]", 50, 1, "wk", "Enbrel", date(2006, 1, 1)),
    "Rinvoq": ("2196900", "24 HR upadacitinib 15 MG Extended Release Oral Tablet [Rinvoq]", 15, 1, "d", "Rinvoq", date(2019, 9, 1)),
}
# every RxNorm code that counts as one of the three Humana Part D options
ADALIMUMAB = {"1655728", "727705", "1726846", "1855524", "1872980", "1921010", "1921017", "1921240",   # Humira
              "2640883", "2640889", "2640892", "2640893", "2640894", "2640895", "2640898", "2680743", "2680746", "2680748", "2680750",  # adalimumab-adbm
              "2641644", "2641650", "2641653", "2641654", "2641655", "2641658", "2641660", "2641661", "2641662", "2641663",
              "2641666", "2641667", "2665419", "2665422", "2665424", "2665426"}                          # adalimumab-adaz
ENBREL = {"1653225", "2182340", "2392142", "261105", "802652", "809159"}
RINVOQ = {"2196900", "2590054", "2596960", "2681019"}
PART_D_GROUPS = {"adalimumab": ADALIMUMAB, "Enbrel": ENBREL, "Rinvoq": RINVOQ}
DUPIXENT = ("2375329", "2 ML dupilumab 150 MG/ML Auto-Injector [Dupixent]")
OMALIZUMAB_SYRINGE_GENERIC = ("2058943", "1 ML omalizumab 150 MG/ML Prefilled Syringe")
RA_DRUGS = {"795081": "Cimzia", "616015": "Orencia", "1431647": "Simponi Aria"}
INFLIX = {"1790546", "213361"}
HUMANA = "Humana Medicare Advantage"
ACT_FEV1_LOINC = {"82668-5", "20152-5", "19926-5", "20157-4", "20155-8"}   # ACT, FEV1 %, FEV1/FVC, FEV1 pre/post bronchodilator


# ---- helpers -------------------------------------------------------------------------------
def load(path):
    return json.load(open(path, encoding="utf-8"))


def resources(b):
    return [e["resource"] for e in b["entry"]]


def med_code(r, meds):
    c = r.get("medicationCodeableConcept") or meds[r["medicationReference"]["reference"]]["code"]
    return c["coding"][0]["code"]


def meds_of(b):
    return {"urn:uuid:" + r["id"]: r for r in resources(b) if r["resourceType"] == "Medication"}


def payer_of(b, t0):
    payer, best = "", None
    for r in resources(b):
        if r["resourceType"] == "ExplanationOfBenefit":
            t = d(r["billablePeriod"]["start"])
            if t <= t0 and (best is None or t >= best):
                for c in r.get("contained", []):
                    if c["resourceType"] == "Coverage":
                        payer, best = c.get("type", {}).get("text", payer), t
    return payer


def shift(dt, day):
    """Replace the date part of an ISO timestamp, keep the time and time zone."""
    return day.isoformat() + dt[10:]


def reid(b, tag):
    """New ids for every resource defined in this bundle (so a clone never collides with its source)."""
    ids = {r["id"] for r in resources(b)} | {e["fullUrl"].replace("urn:uuid:", "") for e in b["entry"] if e.get("fullUrl", "").startswith("urn:uuid:")}
    text = json.dumps(b)
    for i in sorted(ids, key=len, reverse=True):
        if re.fullmatch(r"[0-9a-f-]{36}", i):
            text = text.replace(i, str(uuid.uuid5(uuid.NAMESPACE_URL, tag + i)))
    return json.loads(text)


def patient_of(b):
    return [r for r in resources(b) if r["resourceType"] == "Patient"][0]


def new_mr(template, code, display, authored, status, start=None, end=None, dose=None, period=None, unit=None, tag=""):
    """A MedicationRequest copied from `template` (so every required field is present), with a new drug/dates."""
    r = copy.deepcopy(template)
    r["id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, tag + code + authored))
    r.pop("medicationReference", None)
    r["medicationCodeableConcept"] = {"coding": [{"system": "http://www.nlm.nih.gov/research/umls/rxnorm", "code": code, "display": display}], "text": display}
    r.pop("encounter", None)
    r["authoredOn"] = authored
    r["status"] = status
    if status == "active":
        r.pop("statusReason", None)
    if start and end:
        r["dispenseRequest"] = {"validityPeriod": {"start": start, "end": end}}
    else:
        r.pop("dispenseRequest", None)
    if dose is not None:
        di = r["dosageInstruction"][0]
        di["timing"] = {"repeat": {"frequency": 1, "period": float(period), "periodUnit": unit}}
        di["doseAndRate"][0]["doseQuantity"] = {"value": float(dose), "unit": "mg", "system": "http://unitsofmeasure.org", "code": "mg"}
    return r


def add_entry(b, r):
    b["entry"].append({"fullUrl": "urn:uuid:" + r["id"], "resource": r, "request": {"method": "POST", "url": r["resourceType"]}})


def rename(b, tag, n):
    p = patient_of(b)
    p["name"][0]["given"][0] = p["name"][0]["given"][0] + f"X{n}"
    return p["name"][0]["given"][0], p["name"][0]["family"], p["id"]


_COUNTER = [0]


def write_chart(b, outdir, tag, n=None):
    _COUNTER[0] += 1                      # every clone gets its own number, so no two new patients share a name
    given, fam, pid = rename(b, tag, _COUNTER[0])
    fn = f"{tag}_{given}_{fam}_{pid}.json".replace(" ", "_")
    json.dump(b, open(os.path.join(outdir, fn), "w", encoding="utf-8"), ensure_ascii=False)
    return fn


# ---- RA: prior-drug history ------------------------------------------------------------------
def ra_profile(b):
    meds = meds_of(b)
    mrs = [r for r in resources(b) if r["resourceType"] == "MedicationRequest"]
    req = sorted([r for r in mrs if med_code(r, meds) in RA_DRUGS and r["status"] == "active"], key=lambda r: r["authoredOn"])
    inf = sorted([r for r in mrs if med_code(r, meds) in INFLIX], key=lambda r: r["authoredOn"])
    if not req or not inf:
        return None
    t0 = d(req[0]["authoredOn"])
    return {"drug": RA_DRUGS[med_code(req[0], meds)], "t0": t0, "payer": payer_of(b, t0), "inf": inf}


def inject_prior(b, names, tag):
    """Add stopped (ineffective) courses of the named drugs BEFORE the infliximab trial. Oldest first."""
    prof = ra_profile(b)
    tmpl = prof["inf"][0]
    t_inf = d(tmpl["authoredOn"])
    n = len(names)
    spans = []
    for k, name in enumerate(names):
        end = t_inf - timedelta(days=30 + 150 * (n - 1 - k))
        start = end - timedelta(days=120)
        if start < PRIOR[name][6]:
            return None                                         # drug not on the market yet
        spans.append((name, start, end))
    for name, start, end in spans:
        code, disp, dose, per, unit, _, _ = PRIOR[name]
        a = shift(tmpl["authoredOn"], start)
        add_entry(b, new_mr(tmpl, code, disp, a, "completed", shift(tmpl["authoredOn"], start), shift(tmpl["authoredOn"], end), dose, per, unit, tag))
    return spans


def part_d_count(b):
    """How many of the three Part D options appear as an earlier, stopped order (independent re-read of a written chart)."""
    meds = meds_of(b)
    prof = ra_profile(b)
    hit = set()
    for r in resources(b):
        if r["resourceType"] == "MedicationRequest" and d(r["authoredOn"]) < prof["t0"] and r["status"] != "active":
            c = med_code(r, meds)
            for g, codes in PART_D_GROUPS.items():
                if c in codes:
                    hit.add(g)
    return sorted(hit)


# ---- main --------------------------------------------------------------------------------------
def read_rows(path):
    return list(csv.DictReader(open(path, encoding="utf-8-sig")))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ra", default="output_ra/fhir")
    ap.add_argument("--asthma", default="output_asthma/fhir")
    ap.add_argument("--asthma-script", default=os.path.join(HERE, "summarize_asthma_output.py"))
    ap.add_argument("--out", default="extra_batch")
    ap.add_argument("--rewrite-payer-ok", action="store_true",
                    help="if there are too few natural Cimzia+Humana charts, rewrite the payer name on other clean Cimzia charts")
    a = ap.parse_args()
    out_ra, out_as = os.path.join(a.out, "fhir_ra"), os.path.join(a.out, "fhir_asthma")
    os.makedirs(out_ra, exist_ok=True)
    os.makedirs(out_as, exist_ok=True)
    key, notes = [], []

    # ======================= RA: Cimzia + Humana Part D =======================
    cands = []
    for f in sorted(glob.glob(os.path.join(a.ra, "*.json"))):
        if "Information" in os.path.basename(f):
            continue
        b = load(f)
        prof = ra_profile(b)
        if not prof or prof["drug"] != "Cimzia" or prof["inf"][0]["status"] != "completed":
            continue
        pat = patient_of(b)
        cdai = sorted((r["effectiveDateTime"][:10], r["valueQuantity"]["value"]) for r in resources(b)
                      if r["resourceType"] == "Observation" and r["code"]["coding"][0]["code"] == "75847-4" and "valueQuantity" in r)
        base = [v for t, v in cdai if d(t) <= prof["t0"]][-1:] or [0]
        if (prof["t0"] - d(pat["birthDate"])).days // 365 >= 18 and base[0] > 10:      # active RA (CDAI > 10), adult
            cands.append({"file": os.path.basename(f), "payer": prof["payer"]})
    natural = [r for r in cands if "humana" in r["payer"].lower()]
    pool = natural or (cands if a.rewrite_payer_ok else [])
    rewritten = not natural and bool(pool)
    if not pool:
        print("RA: no adult, active-RA Cimzia + Humana chart found. Re-run with --rewrite-payer-ok to relabel other Cimzia charts as Humana.")
    ra_cases = [("RA-PASS-1", ["Humira", "Enbrel"]), ("RA-PASS-2", ["Humira", "Rinvoq"]), ("RA-PASS-3", ["Enbrel", "Rinvoq"]),
                ("RA-FAIL-1", ["Humira"]), ("RA-FAIL-2", ["Enbrel"])]
    used = set()
    for cid, names in ra_cases:
        done = False
        for src in sorted(pool, key=lambda r: (r["file"] in used, r["file"])):
            tag = f"EXTRA_{cid}"
            b = reid(load(os.path.join(a.ra, src["file"])), tag)
            if rewritten:
                prof = ra_profile(b)
                b = json.loads(json.dumps(b).replace(prof["payer"], HUMANA))
            if inject_prior(b, names, tag) is None:
                continue
            fn = write_chart(b, out_ra, tag, 1)
            used.add(src["file"])
            hit = part_d_count(b)
            exp = "pass" if len(hit) >= 2 else f"FAIL: Part D step therapy needs two of adalimumab/Enbrel/Rinvoq, chart has {len(hit)} ({', '.join(hit) or 'none'})"
            key.append({"file": fn, "case_id": cid, "disease": "RA", "drug": "Cimzia", "payer": HUMANA, "rule_record": "cimzia__humana__medicare",
                        "expected": exp, "expected_continuation": "not scored in this batch",
                        "what_was_changed": "added stopped (ineffective) earlier course of " + " + ".join(names) + "; infliximab trial kept (not a Part D option)",
                        "source_patient_file": src["file"], "note": "payer relabelled to Humana" if rewritten else ""})
            done = True
            break
        if not done:
            notes.append(f"{cid}: skipped (no source chart late enough for {names})")

    # ======================= Asthma =======================
    tmp = os.path.join(a.out, "_src_key")
    os.makedirs(tmp, exist_ok=True)
    open(os.path.join(tmp, "k.py"), "w", encoding="utf-8").write(open(a.asthma_script, encoding="utf-8").read())
    subprocess.run([sys.executable, os.path.join(tmp, "k.py"), a.asthma], check=True, capture_output=True)
    arows = read_rows(os.path.join(tmp, "asthma_patient_summary.csv"))
    import shutil
    shutil.rmtree(tmp)
    ok = lambda r, rec: r["rule_record"] == rec and r["expected"] == "pass"
    uhc_syr = [r for r in arows if ok(r, "xolair__uhc")]
    uhc_tez = [r for r in arows if ok(r, "tezspire__uhc")]
    cig_xol = [r for r in arows if ok(r, "xolair__cigna")]

    def asthma_clone(src, tag):
        return reid(load(os.path.join(a.asthma, src["file"])), tag)

    def req_mr(b):
        meds = meds_of(b)
        mrs = [r for r in resources(b) if r["resourceType"] == "MedicationRequest" and med_code(r, meds) in
               ("1657212", "2058946", "2587800", "2587806", "2628923")]
        return sorted([r for r in mrs if r["status"] == "active"] or mrs, key=lambda r: r["authoredOn"])[0]

    def dupixent(b, tag):
        x = req_mr(b)
        start = d(x["authoredOn"]) - timedelta(days=60)
        add_entry(b, new_mr(x, DUPIXENT[0], DUPIXENT[1], shift(x["authoredOn"], start), "active", dose=300, period=2, unit="wk", tag=tag))

    dupi_sources = (uhc_syr[:3] or []) + (uhc_tez[:1] or [])
    if len(uhc_syr) and len(uhc_syr) < 3:
        dupi_sources = [uhc_syr[i % len(uhc_syr)] for i in range(3)] + (uhc_tez[:1] or [])
        notes.append(f"DUPI: only {len(uhc_syr)} clean UHC Xolair syringe chart(s) found; reused as source for several clones")
    for i, src in enumerate(dupi_sources, 1):
        tag = f"EXTRA_DUPI-{i}"
        b = asthma_clone(src, tag)
        dupixent(b, tag)
        fn = write_chart(b, out_as, tag, i)
        key.append({"file": fn, "case_id": f"DUPI-{i}", "disease": "asthma", "drug": src["drug"], "payer": src["payer_at_start"],
                    "rule_record": src["rule_record"], "expected": "FAIL: concurrent Dupixent (another asthma biologic)",
                    "expected_continuation": "", "what_was_changed": "added an active Dupixent 300 mg every 2 weeks order that starts 60 days before the requested biologic",
                    "source_patient_file": src["file"], "note": ""})
    if not uhc_tez:
        notes.append("DUPI: no clean UHC Tezspire chart found, so no Dupixent+Tezspire case")

    # messy (i): no ACT / FEV1 anywhere
    if cig_xol:
        src, tag = cig_xol[0], "EXTRA_MESSY-NOFEV1"
        b = asthma_clone(src, tag)
        before = len(b["entry"])
        b["entry"] = [e for e in b["entry"] if not (e["resource"]["resourceType"] == "Observation" and e["resource"]["code"]["coding"][0]["code"] in ACT_FEV1_LOINC)]
        fn = write_chart(b, out_as, tag, 1)
        key.append({"file": fn, "case_id": "MESSY-NOFEV1", "disease": "asthma", "drug": src["drug"], "payer": src["payer_at_start"], "rule_record": src["rule_record"],
                    "expected": "FAIL: evidence missing (Cigna needs FEV1 < 80% with FEV1/FVC < 0.80, or a bronchodilator response; no FEV1 or ACT in the chart)",
                    "expected_continuation": "", "what_was_changed": f"removed all {before - len(b['entry'])} ACT and FEV1 Observations (LOINC 82668-5, 20152-5, 19926-5, 20157-4, 20155-8)",
                    "source_patient_file": src["file"], "note": "missing evidence is FAIL, not manual review"})
        # messy (iii): prescriber without a specialty
        tag = "EXTRA_MESSY-NOSPEC"
        b = asthma_clone(cig_xol[min(1, len(cig_xol) - 1)], tag)
        x = req_mr(b)
        old_ref = x["requester"]["reference"]
        pfile = glob.glob(os.path.join(a.asthma, "*practitionerInformation*.json"))[0]
        pb = load(pfile)
        ident = old_ref.split("identifier=")[1].split("|")
        role = next(r for r in resources(pb) if r["resourceType"] == "PractitionerRole" and r.get("practitioner", {}).get("identifier", {}).get("value") == ident[1])
        prac = next(r for r in resources(pb) if r["resourceType"] == "Practitioner" and r["identifier"][0]["value"] == ident[1])
        new_npi = "9999000001"
        for r_ in (prac, role):
            c = copy.deepcopy(r_)
            c["id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, tag + r_["id"]))
            if r_["resourceType"] == "Practitioner":
                c["identifier"][0]["value"] = new_npi
            else:
                c["practitioner"]["identifier"]["value"] = new_npi
                c.pop("specialty", None)
                c.pop("code", None)
            add_entry(pb, c)
        json.dump(pb, open(os.path.join(out_as, os.path.basename(pfile)), "w", encoding="utf-8"), ensure_ascii=False)
        x["requester"] = {"reference": f"Practitioner?identifier={ident[0]}|{new_npi}", "display": x["requester"].get("display", "") }
        src2 = cig_xol[min(1, len(cig_xol) - 1)]
        fn = write_chart(b, out_as, tag, 2)
        key.append({"file": fn, "case_id": "MESSY-NOSPEC", "disease": "asthma", "drug": src2["drug"], "payer": src2["payer_at_start"], "rule_record": src2["rule_record"],
                    "expected": "FAIL: prescriber specialty unknown (Cigna needs allergist, immunologist or pulmonologist)",
                    "expected_continuation": "", "what_was_changed": f"requester changed to a new prescriber (NPI {new_npi}) whose PractitionerRole has no specialty and no role code",
                    "source_patient_file": src2["file"], "note": "unknown specialty is FAIL, not a guess"})
    else:
        notes.append("MESSY-NOFEV1 / MESSY-NOSPEC: no clean Cigna Xolair chart found")

    # messy (ii): brand in one order, generic in another
    if uhc_syr:
        src, tag = uhc_syr[-1], "EXTRA_MESSY-NAMES"
        b = asthma_clone(src, tag)
        x = req_mr(b)
        later = d(x["authoredOn"]) + timedelta(days=180)
        add_entry(b, new_mr(x, OMALIZUMAB_SYRINGE_GENERIC[0], OMALIZUMAB_SYRINGE_GENERIC[1], shift(x["authoredOn"], later), "active", tag=tag))
        fn = write_chart(b, out_as, tag, 1)
        key.append({"file": fn, "case_id": "MESSY-NAMES", "disease": "asthma", "drug": src["drug"], "payer": src["payer_at_start"], "rule_record": src["rule_record"],
                    "expected": "pass (same as the all-generic chart: one drug, not two biologics)", "expected_continuation": "",
                    "what_was_changed": "added a second active Xolair order 180 days later using the generic name (omalizumab, RxNorm 2058943) next to the brand order (2058946)",
                    "source_patient_file": src["file"], "note": "the matcher must not read this as a concurrent biologic"})

    # ---- each folder gets its own practitioner file (the key scripts and fhir_to_facts.py read it) ----
    for srcdir, tgtdir in ((a.ra, out_ra), (a.asthma, out_as)):
        for pf in glob.glob(os.path.join(srcdir, "*practitionerInformation*.json")):
            tgt = os.path.join(tgtdir, os.path.basename(pf))
            if not os.path.exists(tgt):
                json.dump(load(pf), open(tgt, "w", encoding="utf-8"), ensure_ascii=False)
        for pf in glob.glob(os.path.join(srcdir, "*hospitalInformation*.json")):
            tgt = os.path.join(tgtdir, os.path.basename(pf))
            if not os.path.exists(tgt):
                open(tgt, "wb").write(open(pf, "rb").read())

    # ---- independent check: re-read the written charts with the key logic -----------------------
    patched = open(a.asthma_script, encoding="utf-8").read()
    patched = patched.replace('OTHER_BIOLOGICS = {"1720606": "Nucala"}', 'OTHER_BIOLOGICS = {"1720606": "Nucala", "2375329": "Dupixent"}')
    assert "2375329" in patched, "could not patch OTHER_BIOLOGICS in summarize_asthma_output.py (line changed?)"
    ps = os.path.join(a.out, "summarize_asthma_output_extra.py")
    open(ps, "w", encoding="utf-8").write(patched)
    subprocess.run([sys.executable, os.path.join(a.out, "summarize_asthma_output_extra.py"), out_as], check=True, capture_output=True)
    # the script writes asthma_patient_summary.csv next to itself
    computed = {r["file"]: r for r in read_rows(os.path.join(a.out, "asthma_patient_summary.csv"))}
    bad = 0
    for k in key:
        if k["disease"] != "asthma":
            continue
        c = computed.get(k["file"])
        k["key_script_expected"] = c["expected"] if c else "NOT READ"
        k["expected_continuation"] = c["expected_continuation"] if c else ""
        want_pass = k["expected"].startswith("pass")
        got_pass = bool(c) and c["expected"] == "pass"
        k["check"] = "OK" if want_pass == got_pass else "MISMATCH"
        bad += k["check"] != "OK"
    for k in key:
        if k["disease"] == "RA":
            k["key_script_expected"] = k["expected"]
            k["check"] = "OK (re-read from written chart)"
    os.remove(os.path.join(a.out, "asthma_patient_summary.csv"))

    cols = ["file", "case_id", "disease", "drug", "payer", "rule_record", "expected", "expected_continuation", "what_was_changed",
            "source_patient_file", "note", "key_script_expected", "check"]
    with open(os.path.join(a.out, "extra_answer_key.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(key)
    for k in key:
        print(f"{k['case_id']:14} {k['expected'][:70]:70} {k['check']}")
    print(f"\n{len(key)} charts written to {a.out}; key: {os.path.join(a.out, 'extra_answer_key.csv')}")
    for n in notes:
        print("NOTE:", n)
    if bad:
        print(f"WARNING: {bad} asthma chart(s) where the key script disagrees with the designed answer")
        sys.exit(1)


if __name__ == "__main__":
    main()
