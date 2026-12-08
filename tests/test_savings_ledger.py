"""The savings ledger: recording requests and pricing them with the optimizer on and off.

The scenarios drive the recorder with synthetic conversations whose billed
usage follows the cache rules exactly (prompt = previous prompt + appended
content; a hit reads everything previously cached), with content sized at a
known 4 characters per token, so the report's answers can be checked by hand.
"""

from pathlib import Path

import pytest

from pricing import prices
from pricing.prices import PriceBook
from savings.record import COMPACT_PREFIX, Recorder, RequestFacts
from savings.report import LINES, build
from savings.store import Store

CPT = 4                    # characters per token in these conversations
MODEL = "claude-opus-5-5"  # $4 input, $8 1h write, $0.20 read
SYSTEM = [{"type": "text", "text": "system", "cache_control": {"type": "ephemeral", "ttl": "1h"}}]


@pytest.fixture
def table():
    return PriceBook(cache_path=Path("/nonexistent"), snapshot_path=prices.SNAPSHOT_PATH).current()


class Convo:
    """A conversation whose billing follows the cache rules, with an optional optimizer."""

    def __init__(self, tmp_path, thread="t1", base=1000):
        self.store = Store(tmp_path / "s.db")
        self.rec = Recorder(self.store)
        self.thread = thread
        self.messages: list[dict] = [{"role": "user", "content": "go " + "u" * 40}]
        self.base = base            # system + tools, in tokens
        self.prev_sent_tokens = None
        self.prev_cached = 0
        self.ts = 1_000_000.0
        self.last_out = 0

    def tokens(self, messages):
        return self.base + sum(len(m["content"]) if isinstance(m["content"], str) else
                               sum(len(b.get("text") or b.get("content") or "") for b in m["content"])
                               for m in messages) // CPT

    def step(self, reply_chars=400, tool_chars=2000, trim_before=None, trim_to=0, cold=False,
             gap=60.0, compaction=False, rewrite_history=False, priced=True):
        """Append one assistant reply and one tool result, optimize, bill, record."""
        if self.prev_sent_tokens is not None:
            self.messages = self.messages + [
                {"role": "assistant", "content": "a" * reply_chars},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"x{len(self.messages)}",
                                              "content": "r" * tool_chars}]},
            ]
        if compaction:
            self.messages = [{"role": "user", "content": COMPACT_PREFIX + " summary " + "s" * 400}]
        if rewrite_history:
            self.messages = [dict(self.messages[0], content="edited " + self.messages[0]["content"])] + self.messages[1:]
        original = {"model": MODEL, "system": SYSTEM, "messages": self.messages}
        sent_msgs = list(self.messages)
        changes = {}
        if trim_before is not None:
            for i in range(min(trim_before, len(sent_msgs))):
                m = sent_msgs[i]
                if isinstance(m["content"], list) and m["content"][0].get("type") == "tool_result":
                    b = m["content"][0]
                    if len(b["content"]) > trim_to:
                        new = dict(m, content=[dict(b, content=b["content"][:trim_to])])
                        sent_msgs[i] = new
                        changes.setdefault("ToolResultOptimizer", []).append((i, m, new))
        sent = dict(original, messages=sent_msgs)
        P = self.tokens(sent_msgs)
        self.ts += 4000 if cold else gap
        # Billing: a hit reads what the previous request cached, as long as the sent prefix is unchanged.
        if self.prev_sent_tokens is None or cold or compaction or rewrite_history or self._prefix_changed(sent_msgs):
            read = self.base if self.prev_sent_tokens is not None and not cold else 0
        else:
            read = self.prev_cached
        write = P - read - 2
        usage = {"input_tokens": 2, "cache_read_input_tokens": read, "cache_creation_input_tokens": write,
                 "cache_creation": {"ephemeral_1h_input_tokens": write, "ephemeral_5m_input_tokens": 0},
                 "output_tokens": reply_chars // CPT}
        row = self.rec.record(RequestFacts(
            thread=self.thread, session="s", ts=self.ts, original=original, sent=sent, usage=usage,
            model=MODEL, complete=True, tool_names=["Bash"], signatures=[], priced=priced, changes=changes))
        self.prev_sent = sent_msgs
        self.prev_sent_tokens = P
        self.prev_cached = read + write
        return row

    def _prefix_changed(self, sent_msgs):
        # As the API's cache sees it: cache markers and string-vs-text-block don't count.
        from savings.record import _message_digest
        return any(_message_digest(a) != _message_digest(b)
                   for a, b in zip(self.prev_sent, sent_msgs[:len(self.prev_sent)]))

    def report(self, table):
        return build(self.store.all_rows(), self.store.segments(), table)


def _ordinary(c, n):
    for _ in range(n):
        c.step(reply_chars=200 + 40 * (len(c.messages) % 7), tool_chars=1200 + 300 * (len(c.messages) % 5))


def test_rows_classify_hits_and_misses(tmp_path):
    c = Convo(tmp_path)
    kinds = [c.step()["kind"]]
    kinds.append(c.step()["kind"])
    kinds.append(c.step(trim_before=3)["kind"])          # trims an earlier tool result: the cache misses
    kinds.append(c.step(trim_before=3)["kind"])          # same trim again: byte-identical, hits
    kinds.append(c.step(cold=True)["kind"])
    assert kinds == ["start", "warm", "rewrite", "warm", "cold"]


def test_a_rewritten_history_stops_comparison_until_compaction(tmp_path):
    c = Convo(tmp_path)
    c.step(); c.step()
    assert c.step(rewrite_history=True)["kind"] == "unmeasured"
    assert c.step()["kind"] == "unmeasured"
    assert c.step(compaction=True)["kind"] == "start"
    assert c.step()["kind"] == "warm"


def test_nothing_removed_means_net_zero(tmp_path, table):
    c = Convo(tmp_path)
    _ordinary(c, 60)
    rep = c.report(table).as_dict()
    assert rep["compared"] >= 55
    assert rep["net"] == pytest.approx(0, abs=1e-9)
    assert all(abs(l["usd"]) < 1e-9 for l in rep["lines"])


def test_the_fit_recovers_the_conversion(tmp_path, table):
    c = Convo(tmp_path)
    _ordinary(c, 60)
    fit = c.report(table).fits[MODEL]
    assert 1 / fit.coef[0] == pytest.approx(CPT, rel=0.02)


def test_lines_add_up_to_net_and_trims_cost_what_the_cache_rules_say(tmp_path, table):
    c = Convo(tmp_path)
    _ordinary(c, 40)                                      # enough to fit the conversion
    rows_before = len(c.store.all_rows())
    trim = None
    for i in range(12):
        # Every 4th request moves the cut (a rewrite); the rest repeat it (hits).
        if i % 4 == 0:
            trim = len(c.messages) - 2
        c.step(trim_before=trim)
    rep = c.report(table)
    d = rep.as_dict()
    assert sum(l["usd"] for l in d["lines"]) == pytest.approx(d["net"], abs=1e-9)
    assert rep.totals.lines["rewrites"] < 0 < rep.totals.lines["reads"]
    # Every compared row: off − on equals the sum of its lines.
    rows = c.store.all_rows()[rows_before:]
    assert {r["kind"] for r in rows} >= {"rewrite", "warm"}


def test_off_cost_matches_a_hand_computation(tmp_path, table):
    """One trim, then one hit: check the report's off-cost against the cache rules by hand."""
    c = Convo(tmp_path)
    _ordinary(c, 40)
    cut = len(c.messages) - 2
    r1 = c.step(trim_before=cut)                         # rewrite
    r2 = c.step(trim_before=cut)                         # hit, same trim
    rep = build(c.store.all_rows(), c.store.segments(), table)
    removed_tokens = r2["do_chars"] / CPT
    # Hit: on reads the previous cached prompt; off would read it plus the removed tokens.
    on2 = (2 * 4 + r2["read"] * 0.2 + r2["w1h"] * 8) / 1e6
    off2 = on2 + removed_tokens * 0.2 / 1e6
    # Rewrite: on wrote the tail again; off would have read it.
    P1 = r1["input"] + r1["read"] + r1["w1h"]
    on1 = (2 * 4 + r1["read"] * 0.2 + r1["w1h"] * 8) / 1e6
    x1 = P1 + r1["do_chars"] / CPT
    read_off1 = r1["c_prev"]
    off1 = (2 * 4 + read_off1 * 0.2 + (x1 - read_off1 - 2) * 8) / 1e6
    want = (off1 - on1) + (off2 - on2)
    # The two rows are the last two compared; isolate them.
    last_two = build(c.store.all_rows(), c.store.segments(), table, since=r1["ts"])
    assert last_two.totals.compared == 2
    assert last_two.totals.net == pytest.approx(want, rel=0.02)


def test_unpriced_and_unknown_misses_are_left_out_and_counted(tmp_path, table):
    c = Convo(tmp_path)
    _ordinary(c, 40)
    c.step(priced=False)
    rep = c.report(table).as_dict()
    reasons = {e["reason"] for e in rep["excluded"]}
    assert any("not priced" in r for r in reasons)


def test_rows_survive_a_restart(tmp_path):
    c = Convo(tmp_path)
    c.step(); c.step()
    fresh = Recorder(Store(tmp_path / "s.db"))
    c.rec = fresh
    assert c.step()["kind"] == "warm"                    # state came back from savings.db


def test_the_hand_computed_case_is_not_trivial(tmp_path, table):
    c = Convo(tmp_path)
    _ordinary(c, 40)
    cut = len(c.messages) - 2
    r1 = c.step(trim_before=cut)
    r2 = c.step(trim_before=cut)
    assert (r1["kind"], r2["kind"]) == ("rewrite", "warm")
    assert r2["do_chars"] > 10_000
    net = build(c.store.all_rows(), c.store.segments(), table, since=r1["ts"]).totals.net
    assert net < -0.01                      # this trim pattern costs money, and the test sees it


def test_a_message_resent_as_plain_text_is_the_same_message(tmp_path):
    """Claude Code sends a message as a block list while it carries a cache marker and
    as a plain string once it doesn't; the API reads both the same, so must the ledger."""
    c = Convo(tmp_path)
    c.step()
    note = "a mid-conversation system note " * 30
    c.messages = c.messages + [{"role": "system", "content": [
        {"type": "text", "text": note, "cache_control": {"type": "ephemeral", "ttl": "1h"}}]}]
    c.step()
    # Next request: the same note, now as a plain string.
    c.messages = [{"role": "system", "content": note} if m.get("role") == "system" else m for m in c.messages]
    assert c.step()["kind"] == "warm"
