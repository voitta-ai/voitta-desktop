"""Where a set of recorded sessions' money went, and what expired caches cost by length of pause.

    python gaps.py TRANSCRIPT.jsonl [...]

Prints totals only: no paths, ids or text. "re-written" is what the requests
after a pause of over an hour paid to write what the cache had held, over what
reading it would have cost. It is the most that any cache-lifetime setting could
save on one-hour caches, before paying for its own re-reads.
"""
import sys

from price import HIT, LONG_S, PRICES, threads, usd

REACH_S = 8 * 3300 + LONG_S     # the longest pause that 8 re-reads, 55 minutes apart, bridge (price.py's warm8)
BUCKETS = ((LONG_S, "up to 60 min"), (REACH_S, "1 h to 8.3 h"), (86400, "8.3 h to 24 h"), (float("inf"), "over 24 h"))


def main() -> None:
    table = PRICES.current()
    kinds = {"inp": 0.0, "read": 0.0, "w5": 0.0, "w1": 0.0, "out": 0.0}
    rows = {name: [0, 0, 0, 0, 0.0] for _, name in BUCKETS}
    agents = 0.0
    for path in sys.argv[1:]:
        for t in threads(path):
            requests = [r for r in t["requests"] if usd(r, table) is not None]
            for r in requests:
                for k in kinds:
                    kinds[k] += usd(dict(r, **{o: 0 for o in kinds if o != k}), table)
            if not t["paced"]:
                agents += sum(usd(r, table) for r in requests)
                continue
            for a, b in zip(requests, requests[1:]):
                gap = b["ts"] - a["ts"]
                row = rows[next(name for most, name in BUCKETS if gap <= most)]
                was, cached = a["read"] + a["w1"] + a["w5"], b["read"] + b["w1"] + b["w5"]
                row[0] += 1
                if b["read"] >= HIT * was:
                    row[1] += 1
                elif b["model"] != a["model"] or cached < HIT * was:
                    row[2] += 1
                else:
                    row[3] += 1
                    moved = dict(b, inp=0, out=0, w5=0, read=0, w1=min(was, cached) - b["read"])
                    row[4] += usd(moved, table) - usd(dict(moved, w1=0, read=moved["w1"]), table)
    total = sum(kinds.values()) or 1.0
    print(f"billed ${total:.3f}, of which sub-agents and unattended runs ${agents:.3f}")
    for k, name in (("inp", "uncached input"), ("read", "cache reads"), ("w5", "5-minute writes"),
                    ("w1", "one-hour writes"), ("out", "output")):
        print(f"  {name:16}{kinds[k]:>10.3f}{kinds[k] / total:>8.1%}")
    print(f"{'pause':16}{'count':>7}{'cached':>8}{'changed':>9}{'expired':>9}{'re-written $':>14}{'of bill':>9}")
    for name, (n, hit, changed, lost, cost) in rows.items():
        print(f"{name:16}{n:>7}{hit:>8}{changed:>9}{lost:>9}{cost:>14.3f}{cost / total:>9.1%}")


if __name__ == "__main__":
    main()
