"""Split recorded sessions in two before any tuning: one half to tune on, one for the verifier.

    python split.py OUT_DIR TRANSCRIPT.jsonl [...]

Writes OUT_DIR/tune.txt and OUT_DIR/verify.txt, one path per line. The half a
session falls in depends only on its id, so running it again, or with more
sessions, never moves one across. Whoever tunes must not open verify.txt.
"""
import hashlib
import os
import sys


def half(path: str) -> str:
    session = os.path.basename(path).removesuffix(".jsonl")
    odd = hashlib.sha256(session.encode()).digest()[0] % 2
    retval = "verify" if odd else "tune"
    return retval


def main() -> None:
    out, paths = sys.argv[1], sys.argv[2:]
    os.makedirs(out, exist_ok=True)
    for name in ("tune", "verify"):
        chosen = [os.path.abspath(p) for p in paths if half(p) == name]
        with open(os.path.join(out, name + ".txt"), "w") as f:
            f.write("".join(p + "\n" for p in chosen))
        print(name, len(chosen))


if __name__ == "__main__":
    main()
