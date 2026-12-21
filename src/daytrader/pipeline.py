"""The thin path: scanner, then technical analysis, then proposal, then risk decision.

Each step is a task in the store. A step reads the records its task points to,
does its work in code (or, for the thesis only, one strategist call) and
writes one typed record through the store. The driver (`Pipeline.run`) creates
the next task from each finished one, with an idempotency key, so a crash or a
repeated run never makes a second task. Steps never call each other.

    scan -> signals          (S1 trend filter, ranking)
    technical -> analysis    (S2 levels, S3 to S6 setup, S8 target)
    propose -> proposals     (S7 size, strategist thesis)
    risk -> risk_decisions   (risk.evaluate, with hashes)

Agents propose, code enforces: the strategist writes the thesis text only. The
numbers come from code, and `risk.evaluate` decides. This slice never imports
the broker or the gate, so no order is placed (that is slice 6).

Failure behaviour, stated plainly:
- A task whose step raises is marked failed. Failed is terminal: the
  idempotency key still exists, so the same task cannot be created again.
- `run()` does not call `store.resume()`. After a crash the caller must call it
  first, to return claimed tasks to pending.
- A proposal whose size is zero under the limits marks its propose task
  blocked (a human decision) and writes no record.
- A rejected risk decision is a normal result, saved as a record.
- Earnings are not checked yet; each analysis lists `skipped_checks: ["earnings"]`.

Replay: bars come from an injectable source and the strategist from an
injectable callable, and nothing else varies, so the same bars and the same
stored strategist outputs give the same record payloads. Record ids
and timestamps differ between runs; payloads carry them only under "refs".
"""
import hashlib
import json
from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal

from daytrader.market_data import MarketDataError, NEW_YORK, parse_bars, previous_session_bars
from daytrader.risk import evaluate
from daytrader.store import TaskState
from daytrader.strategy import (
    StrategyParams, build_levels, check_trend, completed, find_setup, money, parse_as_of,
    overlaps_regular_hours, position_size, rank_candidates, regular_hours,
)

# One place for the id this pipeline claims tasks with. It is also passed to
# complete_task, fail_task and block_task, which fence by worker id (#26).
WORKER_ID = "pipeline"

SCAN, TECHNICAL, PROPOSE, RISK = "scan", "technical", "propose", "risk"
SIGNALS, ANALYSIS, PROPOSALS, RISK_DECISIONS = "signals", "analysis", "proposals", "risk_decisions"

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
FIFTEEN = timedelta(minutes=15)
FIVE = timedelta(minutes=5)


class Blocked(Exception):
    """A step cannot go on without a human; the task is marked blocked."""


# Bar sources. Anything with `feed` and get_bars(symbol, timeframe, start, end)
# works, including market_data.AlpacaBarsClient.

class SyntheticBars:
    """Serves bars from a file in Alpaca payload shape: {"feed": "sip", "bars": {SYM: {tf: [rows]}}}.

    The only such file in this repo is made-up data (`_synthetic: true`). This
    slice does not record real vendor bars, so replay is proven on synthetic
    data only.
    """

    def __init__(self, data):
        self.feed = data["feed"]
        self._rows = data["bars"]

    @classmethod
    def from_file(cls, path):
        with open(path) as f:
            return cls(json.load(f, parse_float=Decimal))

    def get_bars(self, symbol, timeframe, start=None, end=None):
        rows = self._rows.get(symbol, {}).get(timeframe)
        return parse_bars({"bars": {symbol: rows or []}}, symbol)


# Strategist: one call per proposal, thesis text only.

def brief_hash(brief):
    blob = json.dumps(brief, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def template_strategist(brief):
    """Deterministic stand-in for the SDK call: a thesis written from the facts."""
    return {"thesis": (
        "%(symbol)s is in an uptrend (daily close %(close)s above its 50-day average "
        "%(sma50)s). It pulled back to %(level_name)s at %(level)s and formed a %(pattern)s. "
        "Buy above %(entry)s with a stop at %(stop)s and a target at %(target)s "
        "(%(target_name)s), risking %(risk)s a share for %(reward)s." % brief)}


class ReplayStrategist:
    """Answers from recorded outputs keyed by the hash of the brief. A brief
    with no recording is an error, never a made-up answer."""

    def __init__(self, outputs):
        self._outputs = dict(outputs)

    @classmethod
    def from_records(cls, proposal_records):
        out = {}
        for r in proposal_records:
            s = r["payload"]["strategist"]
            out[s["input_hash"]] = s["output"]
        return cls(out)

    def __call__(self, brief):
        try:
            return self._outputs[brief_hash(brief)]
        except KeyError:
            raise KeyError("no recorded strategist output for this brief") from None


class Pipeline:
    def __init__(self, store, source, strategist, config, killswitch, state_provider,
                 params=None, worker_id=WORKER_ID):
        """state_provider: callable returning the current AccountState."""
        self.store, self.source, self.strategist = store, source, strategist
        self.config, self.killswitch, self.state_provider = config, killswitch, state_provider
        self.params = params or StrategyParams()
        self.worker_id = worker_id

    # store calls, each in one place, all passing the worker id for fencing (#26)

    def _claim(self):
        return self.store.claim_task(self.worker_id)

    def _complete(self, task, kind, payload):
        return self.store.complete_task(task["id"], kind, payload, worker=self.worker_id)

    def _fail(self, task, error):
        self.store.fail_task(task["id"], error, worker=self.worker_id)

    def _block(self, task, reason):
        self.store.block_task(task["id"], reason, worker=self.worker_id)

    # driver

    def enqueue_day(self, as_of):
        """Create the day's scan task. `as_of` is an ISO time with a zone."""
        parse_as_of(as_of)
        return self.store.create_task(SCAN, {"as_of": as_of}, idempotency_key="scan:" + as_of)

    def run(self):
        """Work tasks until none is pending. Returns the number run."""
        count = 0
        while True:
            self._enqueue_children()
            task = self._claim()
            if task is None:
                return count
            count += 1
            handler = {SCAN: self._scan, TECHNICAL: self._technical,
                       PROPOSE: self._propose, RISK: self._risk}.get(task["kind"])
            try:
                if handler is None:
                    raise ValueError("unknown task kind %s" % task["kind"])
                kind, payload = handler(task["payload"])
            except Blocked as e:
                self._block(task, str(e))
            except Exception as e:  # recorded on the task, never silently dropped
                self._fail(task, "%s: %s" % (type(e).__name__, e))
            else:
                self._complete(task, kind, payload)

    def _enqueue_children(self):
        """Create the next task for every finished one. Idempotent, and run
        before each claim, so a crash between finishing and enqueueing is repaired."""
        for t in self.store.list_tasks(TaskState.DONE):
            recs = self.store.records_for_task(t["id"])
            if not recs:
                continue
            rec = recs[0]
            p = rec["payload"]
            if t["kind"] == SCAN:
                for c in p["candidates"]:
                    self._child(TECHNICAL, t, c["symbol"], {
                        "signals_record": rec["id"], "symbol": c["symbol"], "as_of": p["as_of"]})
            elif t["kind"] == TECHNICAL and p["setup"] is not None:
                self._child(PROPOSE, t, p["symbol"], {"analysis_record": rec["id"]})
            elif t["kind"] == PROPOSE:
                self._child(RISK, t, p["proposal"]["symbol"], {"proposal_record": rec["id"]})

    def _child(self, kind, parent, symbol, payload):
        self.store.create_task(kind, payload,
                               idempotency_key="%s:%s:%s" % (kind, parent["id"], symbol))

    # data

    def _bars(self, symbol, timeframe, as_of, days, length):
        start = (as_of - timedelta(days=days)).isoformat()
        raw = self.source.get_bars(symbol, timeframe, start, as_of.isoformat())
        return completed(raw, as_of, length)

    # steps

    def _scan(self, payload):
        as_of = parse_as_of(payload["as_of"])
        trends, rejected = {}, []
        for symbol in self.params.watchlist:
            try:
                daily = self._bars(symbol, "1Day", as_of, 120, DAY)
                hourly = overlaps_regular_hours(
                    self._bars(symbol, "1Hour", as_of, 20, HOUR), HOUR)
            except MarketDataError as e:
                rejected.append({"symbol": symbol, "reasons": ["data: %s" % e]})
                continue
            trends[symbol] = check_trend(daily, hourly, self.params)
        ranked = rank_candidates(trends, self.params)
        kept = {s for s, _ in ranked}
        for symbol, t in sorted(trends.items()):
            if symbol not in kept:
                reasons = t["reasons"] or ["ranked below the top %d" % self.params.max_candidates]
                rejected.append({"symbol": symbol, "reasons": reasons})
        return SIGNALS, {
            "as_of": payload["as_of"], "feed": self.source.feed,
            "params": self.params.to_dict(), "params_hash": self.params.params_hash(),
            "candidates": [{
                "rank": i, "symbol": s, "score": money(round(t["score"], 6)),
                "daily_close": money(t["close"]), "sma50": money(t["sma50"]),
            } for i, (s, t) in enumerate(ranked, 1)],
            "rejected": sorted(rejected, key=lambda r: r["symbol"]),
        }

    def _technical(self, payload):
        symbol = payload["symbol"]
        as_of = parse_as_of(payload["as_of"])
        today = as_of.astimezone(NEW_YORK).date()
        bars5 = self._bars(symbol, "5Min", as_of, 7, FIVE)
        session_date, prev5 = previous_session_bars(bars5, today)
        bars15 = regular_hours(self._bars(symbol, "15Min", as_of, 7, FIFTEEN))
        recent15 = [b for b in bars15 if b.start.astimezone(NEW_YORK).date() >= session_date]
        today15 = [b for b in recent15 if b.start.astimezone(NEW_YORK).date() == today]
        levels = build_levels(prev5, recent15, session_date, symbol, self.source.feed, self.params)
        setup, skips = find_setup(today15, levels, as_of, self.params,
                                  self.config.min_reward_multiple)
        p = levels["profile"]
        sig = self.store.get_record(payload["signals_record"])["payload"]
        cand = next(c for c in sig["candidates"] if c["symbol"] == symbol)
        return ANALYSIS, {
            "symbol": symbol, "as_of": payload["as_of"], "feed": self.source.feed,
            "refs": {"signals": payload["signals_record"]},
            "trend": {"daily_close": cand["daily_close"], "sma50": cand["sma50"]},
            "profile": {
                "period": "regular session %s" % session_date.isoformat(),
                "bin_size": money(levels["bin_size"]), "value_area_pct": money(p.value_area_pct),
                "poc": money(p.poc), "val": money(p.val), "vah": money(p.vah),
                "total_volume": p.total_volume,
            },
            "levels": {
                "prior_day_high": money(levels["prior_high"]),
                "prior_day_low": money(levels["prior_low"]),
                "swing_lows": [money(s) for s in levels["swing_lows"]],
            },
            "skipped_checks": ["earnings"],  # no catalyst data yet: an earnings day is not detected
            "setup": None if setup is None else {
                k: (v if isinstance(v, (str, bool)) else money(v)) for k, v in setup.items()},
            "skip_reasons": skips,
        }

    def _propose(self, payload):
        rid = payload["analysis_record"]
        a = self.store.get_record(rid)["payload"]
        s = a["setup"]
        entry, stop, target = Decimal(s["entry"]), Decimal(s["stop"]), Decimal(s["target"])
        state = self.state_provider()
        size = position_size(entry, stop, state.equity, state.open_exposure, self.config)
        if size == 0:
            raise Blocked("position size is zero under the risk and exposure limits")
        risk = entry - stop
        brief = {
            "symbol": a["symbol"], "close": a["trend"]["daily_close"], "sma50": a["trend"]["sma50"],
            "level_name": s["level_name"], "level": s["level"], "pattern": s["pattern"],
            "entry": s["entry"], "stop": s["stop"], "target": s["target"],
            "target_name": s["target_name"], "risk": money(risk), "reward": money(target - entry),
            "pullback_on_lower_volume": s["pullback_on_lower_volume"],
        }
        out = self.strategist(brief)
        thesis = out.get("thesis") if isinstance(out, dict) else None
        if not isinstance(thesis, str) or not thesis.strip():
            raise ValueError("strategist returned no thesis")
        proposal = {"symbol": a["symbol"], "side": "buy", "size": size, "entry": s["entry"],
                    "stop": s["stop"], "target": s["target"], "thesis": thesis.strip()}
        return PROPOSALS, {
            "proposal": proposal,
            "refs": {"analysis": rid, "signals": a["refs"]["signals"]},
            "strategist": {"input_hash": brief_hash(brief), "input": brief,
                           "output": {"thesis": proposal["thesis"]}},
        }

    def _risk(self, payload):
        rid = payload["proposal_record"]
        rec = self.store.get_record(rid)["payload"]
        # The kill switch is read from its file, whatever the provider says.
        state = replace(self.state_provider(), kill_switch=self.killswitch.is_engaged())
        decision = evaluate(rec["proposal"], state, self.config)
        return RISK_DECISIONS, {
            "decision": decision.to_dict(), "account_state": asdict(state),
            "refs": dict(rec["refs"], proposal=rid),
        }
