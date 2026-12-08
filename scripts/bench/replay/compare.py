"""Run several modes over sessions; print the input-side cost of each in USD at
list prices (pricing/prices.py, the same table the app uses) and the change
against the first mode. Requests of a model the price table lacks are left out
and counted.

    VOITTA_DESKTOP_HOME=<scratch dir> python compare.py off,on,step5 T.jsonl [...]
"""
import json, os, subprocess, sys
modes = sys.argv[1].split(",")
here = os.path.dirname(os.path.abspath(__file__))
from sim import usd
print(f"{'session':9}{'reqs':>5}" + "".join(f"{m:>16}" for m in modes) + "   unpriced")
for p in sys.argv[2:]:
    res = {}
    for m in modes:
        out = subprocess.run([sys.executable, os.path.join(here, "sim.py"), m, p], capture_output=True, text=True, check=True).stdout
        rows = json.loads(out)["rows"]
        costs = [usd(r) for r in rows]
        res[m] = (sum(c for c in costs if c is not None), len(rows), sum(c is None for c in costs))
    base = res[modes[0]][0]
    cells = "".join(f"  ${res[m][0]:>7.2f}{(res[m][0] - base) / base * 100 if base else 0:>+5.0f}%" for m in modes)
    print(f"{os.path.basename(p)[:8]:9}{res[modes[0]][1]:>5}{cells}   {res[modes[0]][2]:>8}")
