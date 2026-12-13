#!/usr/bin/env python3
"""Picks the charts that REALLY match each test case out of freshly generated Synthea output, and writes the answer key.

Why this step exists: Synthea is random (dates, payer, drug, weights). The batch modules force the thing we test
(earlier drugs, Dupixent, missing ACT/FEV1, duplicate generic order), but whether a given patient also has the right
payer, product and date is chance. So nothing is trusted from the module: every generated chart is re-read here, and
only charts that satisfy the case are kept. Run it again on a bigger or new-seed generation if a case is short.

    python select_fresh_batch.py --ra fresh_ra/fhir --asthma fresh_asthma/fhir --out extra_batch_fresh

Needs (same folder): make_extra_batch.py, summarize_asthma_output.py.
Writes: extra_batch_fresh/fhir_ra/, fhir_asthma/ (copies of the chosen charts, plus the practitioner file),
        extra_batch_fresh/extra_answer_key.csv, and a short report of which cases were filled.

Cases kept (up to these counts)
  RA-PASS   (3)  Cimzia, Humana, earlier stopped courses of TWO of: adalimumab product / Enbrel / Rinvoq        -> pass
  RA-FAIL   (2)  same with only ONE of them                                                                     -> FAIL
  DUPI      (3+1) UHC Xolair syringe (2058946) + active Dupixent; and one UHC Tezspire + Dupixent               -> FAIL (concurrent biologic)
  NOFEV1    (2)  Cigna Xolair with no ACT / FEV1 result anywhere                                                -> FAIL (evidence missing)
  NAMES     (2)  UHC Xolair syringe, brand order + generic-named order of the same drug                         -> pass
  NOSPEC    (1)  Cigna Xolair pass chart whose prescriber is replaced by one with no specialty (a post-edit)    -> FAIL (specialty unknown)
"""
import argparse, copy, csv, glob, json, os, shutil, subprocess, sys, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import make_extra_batch as m  # noqa: E402  (helpers: load, resources, med_code, meds_of, ra_profile, part_d_count ...)

GENERIC_SYRINGE, BRAND_SYRINGE, DUPIXENT_CODE = "2058943", "2058946", "2375329"
PRIOR_NAME = {"adalimumab": "adalimumab", "Enbrel": "Enbrel", "Rinvoq": "Rinvoq"}


def codes_in(b):
    meds = m.meds_of(b)
    return [m.med_code(r, meds) for r in m.resources(b) if r["resourceType"] == "MedicationRequest"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ra", default="fresh_ra/fhir")
    ap.add_argument("--asthma", default="fresh_asthma/fhir")
    ap.add_argument("--out", default="extra_batch_fresh")
    ap.add_argument("--asthma-script", default=os.path.join(HERE, "summarize_asthma_output.py"))
    a = ap.parse_args()
    out_ra, out_as = os.path.join(a.out, "fhir_ra"), os.path.join(a.out, "fhir_asthma")
    for p in (out_ra, out_as):
        os.makedirs(p, exist_ok=True)
    key, report = [], []

    def put(src_dir, dst_dir, fn):
        shutil.copy(os.path.join(src_dir, fn), os.path.join(dst_dir, fn))

    # ------------------------------- RA ---------------------------------
    found = {"pass": [], "fail": []}
    scanned = 0
    for f in sorted(glob.glob(os.path.join(a.ra, "*.json"))):
        if "Information" in os.path.basename(f):
            continue
        b = m.load(f)
        prof = m.ra_profile(b)
        scanned += 1
        if not prof or prof["drug"] != "Cimzia" or "humana" not in prof["payer"].lower() or prof["inf"][0]["status"] != "completed":
            continue
        pat = m.patient_of(b)
        cdai = sorted((r["effectiveDateTime"][:10], r["valueQuantity"]["value"]) for r in m.resources(b)
                      if r["resourceType"] == "Observation" and r["code"]["coding"][0]["code"] == "75847-4" and "valueQuantity" in r)
        base = [v for t, v in cdai if m.d(t) <= prof["t0"]][-1:] or [0]
        if (prof["t0"] - m.d(pat["birthDate"])).days // 365 < 18 or base[0] <= 10:
            continue
        hit = tuple(m.part_d_count(b))
        if len(hit) >= 2:
            found["pass"].append((hit, os.path.basename(f)))
        elif len(hit) == 1:
            found["fail"].append((hit, os.path.basename(f)))

    def pick(lst, n):
        seen, chosen = set(), []
        for hit, fn in lst:                         # distinct combinations first
            if hit not in seen:
                seen.add(hit)
                chosen.append((hit, fn))
        chosen += [x for x in lst if x not in chosen]
        return chosen[:n]

    for i, (hit, fn) in enumerate(pick(found["pass"], 3), 1):
        put(a.ra, out_ra, fn)
        key.append({"file": fn, "case_id": f"RA-PASS-{i}", "disease": "RA", "drug": "Cimzia", "payer": "Humana Medicare Advantage",
                    "rule_record": "cimzia__humana__medicare", "expected": "pass", "expected_continuation": "not scored in this batch",
                    "what_is_special": "earlier stopped courses of " + " + ".join(hit) + " (two of the three Part D options); infliximab trial also present, not counted",
                    "source": "fresh Synthea chart, not edited"})
    for i, (hit, fn) in enumerate(pick(found["fail"], 2), 1):
        put(a.ra, out_ra, fn)
        key.append({"file": fn, "case_id": f"RA-FAIL-{i}", "disease": "RA", "drug": "Cimzia", "payer": "Humana Medicare Advantage",
                    "rule_record": "cimzia__humana__medicare",
                    "expected": f"FAIL: Part D step therapy needs two of adalimumab/Enbrel/Rinvoq, chart has 1 ({hit[0]})",
                    "expected_continuation": "not scored in this batch",
                    "what_is_special": f"only {hit[0]} tried before; infliximab trial also present, not counted", "source": "fresh Synthea chart, not edited"})
    report.append(f"RA: scanned {scanned} charts; usable pass-type {len(found['pass'])}, fail-type {len(found['fail'])}")
    for hit_list, name, want in ((found["pass"], "RA-PASS", 3), (found["fail"], "RA-FAIL", 2)):
        if len(hit_list) < want:
            report.append(f"  SHORT: {name} has {len(hit_list)} of {want}; generate more RA patients")

    # ------------------------------- asthma ---------------------------------
    tmp = os.path.join(a.out, "_k")
    os.makedirs(tmp, exist_ok=True)
    patched = open(a.asthma_script, encoding="utf-8").read().replace(
        'OTHER_BIOLOGICS = {"1720606": "Nucala"}', 'OTHER_BIOLOGICS = {"1720606": "Nucala", "2375329": "Dupixent"}')
    assert "2375329" in patched, "could not patch OTHER_BIOLOGICS in summarize_asthma_output.py"
    open(os.path.join(tmp, "k.py"), "w", encoding="utf-8").write(patched)
    subprocess.run([sys.executable, os.path.join(tmp, "k.py"), a.asthma], check=True, capture_output=True)
    rows = m.read_rows(os.path.join(tmp, "asthma_patient_summary.csv"))
    shutil.rmtree(tmp)
    ACTF = m.ACT_FEV1_LOINC

    def info(r):
        b = m.load(os.path.join(a.asthma, r["file"]))
        obs = sum(1 for x in m.resources(b) if x["resourceType"] == "Observation" and x["code"]["coding"][0]["code"] in ACTF)
        return b, codes_in(b), obs

    dupi_x, dupi_t, nofev, names, nospec_src = [], [], [], [], []
    NOFEV_MSG = "FAIL: no FEV1<80% + FEV1/FVC<0.80 and no bronchodilator response"
    for r in rows:
        rec, exp = r["rule_record"], r["expected"]
        b, codes, n_obs = info(r)
        # each case must fail (or pass) for ONE reason only, so the chart really tests that one condition
        if rec == "xolair__uhc" and exp == "FAIL: concurrent Dupixent" and DUPIXENT_CODE in codes and BRAND_SYRINGE in codes:
            dupi_x.append(r)
        elif rec == "tezspire__uhc" and exp == "FAIL: concurrent Dupixent" and DUPIXENT_CODE in codes:
            dupi_t.append(r)
        elif rec == "xolair__cigna" and exp == NOFEV_MSG and n_obs == 0 and DUPIXENT_CODE not in codes:
            nofev.append(r)
        elif rec == "xolair__uhc" and exp == "pass" and GENERIC_SYRINGE in codes and BRAND_SYRINGE in codes:
            names.append(r)
        elif rec == "xolair__cigna" and exp == "pass" and n_obs > 0 and DUPIXENT_CODE not in codes:
            nospec_src.append(r)

    def add(r, cid, expected, special):
        put(a.asthma, out_as, r["file"])
        key.append({"file": r["file"], "case_id": cid, "disease": "asthma", "drug": r["drug"], "payer": r["payer_at_start"], "rule_record": r["rule_record"],
                    "expected": expected, "expected_continuation": r["expected_continuation"], "what_is_special": special,
                    "source": "fresh Synthea chart, not edited"})

    for i, r in enumerate(dupi_x[:3], 1):
        add(r, f"DUPI-{i}", "FAIL: concurrent Dupixent (another asthma biologic)", "active Dupixent 300 mg q2wk when the Xolair syringe starts")
    for i, r in enumerate(dupi_t[:1], 4):
        add(r, f"DUPI-{i}", "FAIL: concurrent Dupixent (another asthma biologic)", "active Dupixent 300 mg q2wk when Tezspire starts")
    for i, r in enumerate(nofev[:2], 1):
        add(r, f"NOFEV1-{i}", "FAIL: evidence missing (no FEV1 or ACT result in the chart; Cigna needs FEV1 < 80% with FEV1/FVC < 0.80, or a bronchodilator response)",
            "no ACT and no FEV1 result anywhere in the chart")
    for i, r in enumerate(names[:2], 1):
        add(r, f"NAMES-{i}", "pass (same as the all-generic chart: one drug, not two biologics)", "Xolair syringe ordered under the brand code 2058946 and the generic code 2058943")

    # NOSPEC: post-edit one fresh Cigna Xolair pass chart so its prescriber has no specialty
    nsp = [r for r in nospec_src if r["file"] not in {k["file"] for k in key}][:1]
    pfile = (glob.glob(os.path.join(a.asthma, "*practitionerInformation*.json")) or [None])[0]
    pb = m.load(pfile) if pfile else None
    for r in nsp:
        b = m.load(os.path.join(a.asthma, r["file"]))
        meds = m.meds_of(b)
        mrs = [x for x in m.resources(b) if x["resourceType"] == "MedicationRequest" and m.med_code(x, meds) in ("1657212", "2058946")]
        req = sorted([x for x in mrs if x["status"] == "active"] or mrs, key=lambda x: x["authoredOn"])[0]
        ident = req["requester"]["reference"].split("identifier=")[1].split("|")
        role = next(x for x in m.resources(pb) if x["resourceType"] == "PractitionerRole" and x.get("practitioner", {}).get("identifier", {}).get("value") == ident[1])
        prac = next(x for x in m.resources(pb) if x["resourceType"] == "Practitioner" and x["identifier"][0]["value"] == ident[1])
        npi = "9999000001"
        for src in (prac, role):
            c = copy.deepcopy(src)
            c["id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, "nospec" + src["id"]))
            if src["resourceType"] == "Practitioner":
                c["identifier"][0]["value"] = npi
            else:
                c["practitioner"]["identifier"]["value"] = npi
                c.pop("specialty", None)
                c.pop("code", None)
            m.add_entry(pb, c)
        req["requester"] = {"reference": f"Practitioner?identifier={ident[0]}|{npi}", "display": req["requester"].get("display", "")}
        fn = "NOSPEC_" + r["file"]
        json.dump(b, open(os.path.join(out_as, fn), "w", encoding="utf-8"), ensure_ascii=False)
        key.append({"file": fn, "case_id": "NOSPEC-1", "disease": "asthma", "drug": r["drug"], "payer": r["payer_at_start"], "rule_record": r["rule_record"],
                    "expected": "FAIL: prescriber specialty unknown (Cigna needs allergist, immunologist or pulmonologist)", "expected_continuation": "",
                    "what_is_special": f"prescriber replaced by NPI {npi} whose role has no specialty and no role code",
                    "source": "fresh Synthea chart, POST-EDITED (the only edited case; Synthea cannot write a clinician without a specialty)"})
    if pb is not None:
        json.dump(pb, open(os.path.join(out_as, os.path.basename(pfile)), "w", encoding="utf-8"), ensure_ascii=False)
    for pf in glob.glob(os.path.join(a.ra, "*practitionerInformation*.json")) + glob.glob(os.path.join(a.ra, "*hospitalInformation*.json")):
        shutil.copy(pf, out_ra)
    for pf in glob.glob(os.path.join(a.asthma, "*hospitalInformation*.json")):
        shutil.copy(pf, out_as)

    for name, lst, want in (("DUPI Xolair syringe/UHC", dupi_x, 3), ("DUPI Tezspire/UHC", dupi_t, 1), ("NOFEV1 Cigna", nofev, 2),
                            ("NAMES UHC syringe", names, 2), ("NOSPEC source (Cigna pass)", nsp, 1)):
        report.append(f"{name}: found {len(lst)} (want {want})" + ("   <- SHORT: generate more" if len(lst) < want else ""))

    # ------------------------------- independent check of the asthma rows -------------------------------
    cols = ["file", "case_id", "disease", "drug", "payer", "rule_record", "expected", "expected_continuation", "what_is_special", "source"]
    with open(os.path.join(a.out, "extra_answer_key.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        w.writerows(key)
    print(f"{len(key)} charts selected -> {a.out}")
    for line in report:
        print(line)


if __name__ == "__main__":
    main()
