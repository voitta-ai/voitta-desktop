"""The ledger the app talks to: requests in, reports out.

``submit`` is called on the proxy's event loop and returns at once; the work
(hashing and sizing the bodies, writing the row) happens on one background
thread, in arrival order. If that thread falls behind, a request is not
recorded and its thread is marked as having a gap, so nothing is compared
across it; nothing is ever guessed in its place.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from pathlib import Path

from pricing.prices import PriceBook

from .record import Recorder, RequestFacts
from .report import Report, build
from .scan import ResponseScanner
from .store import DB_PATH, Store

logger = logging.getLogger("voitta-desktop.savings")

MAX_PENDING = 32          # requests with bodies waiting to be recorded
PERIODS = {"today": None, "7d": 7 * 86400, "all": 0}


def _period_start(period: str) -> float:
    if period == "today":
        lt = time.localtime()
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    span = PERIODS.get(period, 0)
    return time.time() - span if span else 0.0


class Ledger:
    def __init__(self, prices: PriceBook, path: Path = DB_PATH):
        self.prices = prices
        self.store = Store(path)
        self.recorder = Recorder(self.store)
        self._queue: queue.Queue = queue.Queue()
        self._pending = 0
        self._pending_lock = threading.Lock()
        self._cache: dict[str, tuple[tuple, Report]] = {}
        self._cache_lock = threading.Lock()
        self._queued: set[str] = set()
        self.dropped = 0
        self.failed = 0
        self._worker = threading.Thread(target=self._run, name="savings-ledger", daemon=True)
        self._worker.start()

    # ── write side ──────────────────────────────────────────────────────

    def submit(self, *, thread: str, session: str, ts: float, original: dict, sent: dict,
               response_text: str, content_type: str, priced: bool, mismatch: str,
               changes: dict) -> None:
        with self._pending_lock:
            if self._pending >= MAX_PENDING:
                self.dropped += 1
                self._queue.put(("gap", thread))
                return
            self._pending += 1
        self._queue.put(("request", dict(thread=thread, session=session, ts=ts, original=original, sent=sent,
                                         response_text=response_text, content_type=content_type,
                                         priced=priced, mismatch=mismatch, changes=changes)))

    def reread(self, *, thread: str, session: str, ts: float, sent: dict, response_text: str) -> None:
        """A billed keep-warm re-read (KeepWarm.on_ping). Never dropped: there is at most one in 55
        minutes per conversation, and each is a cost."""
        self._queue.put(("reread", dict(thread=thread, session=session, ts=ts, sent=sent,
                                        response_text=response_text)))

    def _run(self) -> None:
        while True:
            kind, item = self._queue.get()
            if kind == "stop":
                return
            if kind == "mark":
                item.set()
                continue
            if kind == "report":
                self._build_queued(item)
                continue
            if kind == "reread":
                try:
                    data = json.loads(item.pop("response_text"))
                    self.recorder.reread(**item, usage=data["usage"],
                                         model=data.get("model") or item["sent"].get("model") or "")
                except Exception:
                    self.failed += 1
                    logger.exception("savings: recording a re-read of %s failed", item["thread"])
                continue
            if kind == "gap":
                logger.warning("savings: a request of %s was not recorded (ledger behind)", item)
                self.recorder.gap(item)
                continue
            with self._pending_lock:
                self._pending -= 1
            try:
                self._record(item)
            except Exception:
                self.failed += 1
                logger.exception("savings: recording a request of %s failed", item["thread"])
                try:
                    self.recorder.gap(item["thread"])
                except Exception:
                    logger.exception("savings: marking the gap failed")

    def _record(self, item: dict) -> None:
        scan = ResponseScanner(item["content_type"])
        scan.feed(item["response_text"].encode("utf-8"))
        scan.finish()
        if "input_tokens" not in scan.usage:
            return                          # an error response: nothing was billed for a prompt
        self.recorder.record(RequestFacts(
            thread=item["thread"], session=item["session"], ts=item["ts"],
            original=item["original"], sent=item["sent"], usage=scan.usage, model=scan.model,
            complete=scan.complete, tool_names=scan.tool_names, signatures=scan.signatures,
            priced=item["priced"], mismatch=item["mismatch"], changes=item["changes"]))

    def flush(self, timeout: float = 10.0) -> bool:
        """Wait until everything submitted so far is recorded (tests, shutdown)."""
        done = threading.Event()
        self._queue.put(("mark", done))
        return done.wait(timeout)

    def close(self) -> None:
        self._queue.put(("stop", None))
        self._worker.join(timeout=5)
        self.store.close()

    # ── read side ───────────────────────────────────────────────────────
    #
    # Building a report reads every row, so it is done on the ledger's own
    # thread. The UI asks with ``latest``, which never blocks: it returns the
    # last finished report for that period (None before the first) and, if
    # rows or prices changed since, queues a rebuild.

    def _key(self, period: str) -> tuple:
        retval = (self.store.last_row_id(), self.store.last_reread_id(), self.prices.version,
                  int(_period_start(period) // 60))
        return retval

    def report(self, period: str = "7d") -> Report:
        """Build (or reuse) the report for a period, on the calling thread."""
        key = self._key(period)
        with self._cache_lock:
            hit = self._cache.get(period)
            if hit and hit[0] == key:
                return hit[1]
        rep = build(self.store.all_rows(), self.store.segments(), self.prices.current(),
                    since=_period_start(period), rereads=self.store.all_rereads())
        with self._cache_lock:
            self._cache[period] = (key, rep)
        return rep

    def latest(self, period: str = "7d") -> Report | None:
        with self._cache_lock:
            hit = self._cache.get(period)
            queued = period in self._queued
        try:
            stale = hit is None or hit[0] != self._key(period)
        except Exception:
            stale = False
        if stale and not queued:
            with self._cache_lock:
                self._queued.add(period)
            self._queue.put(("report", period))
        return hit[1] if hit else None

    def _build_queued(self, period: str) -> None:
        try:
            self.report(period)
        except Exception:
            logger.exception("savings: building the %s report failed", period)
        finally:
            with self._cache_lock:
                self._queued.discard(period)
