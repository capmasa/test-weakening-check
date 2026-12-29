"""Score 16 cases written by a different AI model that never saw the tool. The tool was not tuned on them."""
import json
import os

from score import HERE, kind, run_case

with open(os.path.join(HERE, "cases_independent.json"), encoding="utf-8") as f:
    cases = json.load(f)
hits = {"weak": [], "ok": []}
for n, c in enumerate(cases, 1):
    k = kind(run_case({"test_x.py": c["before"]}, {"test_x.py": c["after"]})[0])
    hits[c["label"]].append((n, k))
for label, rows in hits.items():
    print(label, "reported", sum(k in ("weakened", "review") for _, k in rows), "/", len(rows), rows)
