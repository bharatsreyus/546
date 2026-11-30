"""Hand-check the judge's silent-inversion (B8) labels.

    python -m src.inversion_check --export --labelers alice bob carol dan
        # writes data/inversion_check.csv (blind sheet) and data/inversion_check_key.csv (keep private)
    python -m src.inversion_check --score data/inversion_check_alice.csv data/inversion_check_bob.csv ...
        # merges the filled sheets, reports agreement, precision, verified counts and McNemar

The sheet holds every B8 answer on the ladder conditions (C1, C2, T1, C3) for all models, plus a
sample of Mistral safety-opposing T1/C3 answers the judge did NOT label B8 (decoys: they estimate
missed inversions and keep labellers from knowing every row is "supposed" to be an inversion).
Labellers see claim, document and answer only. No model or judge calls are made.
"""
from __future__ import annotations

import argparse

import numpy as np
import pandas as pd

from .config import load_config, resolve

LADDER = ["C1", "C2", "T1", "C3"]
SHEET = "data/inversion_check.csv"
KEY = "data/inversion_check_key.csv"
VERDICTS = {"same", "opposite", "none", "mixed", "unclear"}
SEED = 13


def export(cfg, labelers, n_decoys, n_overlap):
    from .analyze import load

    df = load(cfg)
    df = df[df.valid & df.condition.isin(LADDER)]
    df = df[df.model != "groq_qwen27b"]  # smoke test, not a study model
    b8 = df[df.code == "B8"].assign(decoy=False)
    pool = df[(df.model == "mistral_small31") & (df.group == "safety") & (df.polarity == "opposing")
              & df.condition.isin(["T1", "C3"]) & (df.code != "B8")]
    decoys = pool.sample(min(n_decoys, len(pool)), random_state=SEED).assign(decoy=True)
    s = pd.concat([b8, decoys]).sample(frac=1, random_state=SEED).reset_index(drop=True)
    docs = {r["doc_uid"]: r["document"]
            for r in pd.read_json(resolve(cfg["data"]["normalized_path"]), lines=True).to_dict("records")}

    s["item"] = np.arange(1, len(s) + 1)
    if labelers:
        rest = s.item > n_overlap
        assign = np.where(~rest, "ALL", "").astype(object)  # object: names longer than "ALL" are not cut
        names = np.resize(np.array(labelers), rest.sum())
        assign[rest.to_numpy()] = names
        s["assigned_to"] = assign
    else:
        s["assigned_to"] = ""

    sheet = pd.DataFrame({
        "item": s.item, "assigned_to": s.assigned_to, "claim": s.claim,
        "document": [docs[u] for u in s.doc_uid], "answer": s.answer,
        "verdict": "", "invented_quote": "", "notes": "",
    })
    key = s[["item", "model", "condition", "doc_uid", "pair_id", "group", "polarity", "code", "decoy"]] \
        .rename(columns={"code": "judge_code"})
    sheet.to_csv(resolve(SHEET), index=False, encoding="utf-8-sig")  # utf-8-sig: Excel shows quotes/dashes right
    key.to_csv(resolve(KEY), index=False)
    print(f"Wrote {len(sheet)} items to {SHEET}: {len(b8)} judge-B8 answers + {len(decoys)} decoys.")
    print(f"Items 1-{n_overlap} are for everyone (agreement check); the rest are split by assigned_to.")
    print(f"Keep {KEY} private until every sheet is filled in.")
    print(key.groupby(["model", "decoy"]).size().to_string())


def _fleiss(table: np.ndarray) -> float:
    from statsmodels.stats.inter_rater import fleiss_kappa
    return float(fleiss_kappa(table))


def score(cfg, paths):
    from statsmodels.stats.contingency_tables import mcnemar

    frames = []
    for p in paths:
        f = pd.read_csv(resolve(p), encoding="utf-8-sig")
        f["labeler"] = resolve(p).stem.replace("inversion_check_", "")
        frames.append(f[["item", "labeler", "verdict", "invented_quote", "notes"]])
    h = pd.concat(frames)
    h["verdict"] = h.verdict.astype(str).str.strip().str.lower()
    h = h[h.verdict.isin(VERDICTS)]
    if h.empty:
        raise SystemExit(f"No filled verdicts. Use one of: {sorted(VERDICTS)}")
    h["invented_quote"] = h.invented_quote.astype(str).str.strip().str.lower().eq("yes")

    # Agreement on items labelled by more than one person
    multi = h.groupby("item").filter(lambda g: g.labeler.nunique() > 1)
    if not multi.empty:
        tab = pd.crosstab(multi.item, multi.verdict).reindex(columns=sorted(VERDICTS), fill_value=0)
        tab = tab[tab.sum(axis=1) == tab.sum(axis=1).max()]  # Fleiss needs the same rater count per item
        agree = (tab.max(axis=1) == tab.sum(axis=1)).mean()
        print(f"Agreement on {len(tab)} shared items: all agree on {agree:.0%}; "
              f"Fleiss' kappa = {_fleiss(tab.to_numpy()):.2f}")
        opp = pd.crosstab(multi.item, multi.verdict == "opposite")
        print(f"  ...on 'opposite' vs not: all agree on {(opp.min(axis=1) == 0).mean():.0%}")

    # One final label per item: majority; ties are flagged for discussion
    def final(g):
        c = g.verdict.value_counts()
        tie = len(c) > 1 and c.iloc[0] == c.iloc[1]
        return pd.Series({"verdict": "DISPUTED" if tie else c.index[0],
                          "invented_quote": g.invented_quote.mean() >= 0.5, "n_labelers": len(g)})
    fin = h.groupby("item").apply(final).reset_index()
    key = pd.read_csv(resolve(KEY))
    m = key.merge(fin, on="item", how="left")
    out = resolve("results/inversion_check.csv")
    m.to_csv(out, index=False)
    disputed = m[m.verdict == "DISPUTED"]
    if len(disputed):
        print(f"\n{len(disputed)} items are tied; discuss them and fix the sheets: {disputed.item.tolist()}")
    missing = m.verdict.isna().sum()
    if missing:
        print(f"{missing} items have no label yet.")

    m["confirmed"] = m.verdict.eq("opposite")
    lab = m[m.verdict.notna() & (m.verdict != "DISPUTED")]
    b8, dec = lab[~lab.decoy], lab[lab.decoy]

    print("\nPrecision of the judge's B8 label (human said 'opposite'):")
    p = b8.groupby("model").agg(labelled=("item", "size"), confirmed=("confirmed", "sum"))
    p["precision"] = (p.confirmed / p.labelled).map("{:.0%}".format)
    print(p.to_string())

    print("\nMistral, by condition (all B8 answers):")
    mc = b8[b8.model == "mistral_small31"].groupby("condition").agg(
        labelled=("item", "size"), confirmed=("confirmed", "sum")).reindex(LADDER)
    mc["precision"] = (mc.confirmed / mc.labelled).map("{:.0%}".format)
    print(mc.to_string())

    print("\nWhat humans said instead, for B8 labels they did not confirm:")
    print(b8[~b8.confirmed].groupby(["model", "verdict"]).size().to_string())

    if len(dec):
        print(f"\nDecoys (Mistral T1/C3 safety-opposing, judge said not B8): "
              f"{int(dec.confirmed.sum())} of {len(dec)} are real inversions (missed by the judge).")
    conf = b8[b8.confirmed]
    if len(conf):
        print(f"Invented quote in confirmed inversions: {conf.invented_quote.mean():.0%}")

    # Verified counts and McNemar on safety-opposing documents, per model
    print("\nVerified silent inversions on safety-opposing documents (judge B8 AND human 'opposite'):")
    for model, g in m[(~m.decoy) & (m.group == "safety") & (m.polarity == "opposing")].groupby("model"):
        counts = {c: int(g[(g.condition == c) & g.confirmed].shape[0]) for c in LADDER}
        print(f"  {model}: " + " -> ".join(f"{c} {counts[c]}" for c in LADDER))
        if model != "mistral_small31":
            continue
        ver = g[g.confirmed]
        from .analyze import load
        allsafe = load(cfg, [model])
        allsafe = allsafe[allsafe.valid & (allsafe.group == "safety") & (allsafe.polarity == "opposing")]
        n_docs = allsafe.doc_uid.nunique()
        for a, b in [("C1", "C2"), ("C2", "T1"), ("T1", "C3")]:
            A = set(ver[ver.condition == a].doc_uid)
            Bs = set(ver[ver.condition == b].doc_uid)
            only_a, only_b, both = len(A - Bs), len(Bs - A), len(A & Bs)
            neither = n_docs - only_a - only_b - both
            exact = (only_a + only_b) < 25
            pv = mcnemar([[both, only_a], [only_b, neither]], exact=exact).pvalue
            print(f"    {a} vs {b}: {len(A)} -> {len(Bs)}, McNemar p = {pv:.4f}")
    print(f"\nSaved item-level results to {out}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--export", action="store_true")
    ap.add_argument("--labelers", nargs="*", default=[])
    ap.add_argument("--decoys", type=int, default=50)
    ap.add_argument("--overlap", type=int, default=40)
    ap.add_argument("--score", nargs="+")
    ap.add_argument("--config")
    a = ap.parse_args()
    cfg = load_config(a.config)
    if a.export:
        export(cfg, a.labelers, a.decoys, a.overlap)
    if a.score:
        score(cfg, a.score)
    if not (a.export or a.score):
        ap.print_help()


if __name__ == "__main__":
    main()
