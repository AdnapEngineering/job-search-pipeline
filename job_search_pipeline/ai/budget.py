"""What the AI review may spend (llm_review.budget), what it has spent (the ledger in data/llm_spend.json) and the prices."""
import threading
from datetime import datetime, timedelta

from job_search_pipeline.ai.cli import PROVIDER, whole_number
from job_search_pipeline.core.config import (
    CFG,
    atomic_write_json,
    get_path,
    load_state,
)

_LLM_CFG = CFG["llm_review"]

_BUDGET_CFG = _LLM_CFG.get("budget") or {}
_PRICING_CFG = _LLM_CFG.get("pricing") or {}
SPEND_PATH = get_path("llm_spend")
SPEND_KEEP_DAYS = 90
# Output tokens assumed for a review before any has finished, when checking it against a cap
EST_OUTPUT_TOKENS = 600
CHARS_PER_TOKEN = 4


def _rates(provider=None, model=None):
    """The pricing block for one call, most specific first: llm_review.pricing.<model> (so the Pass-1 triage
    model and the Pass-2 review model can carry their own rates), then llm_review.pricing.<provider>, then
    flat rates in llm_review.pricing itself (applied to whichever provider is configured)."""
    provider = provider or PROVIDER
    for key in (model, provider):
        nested = _PRICING_CFG.get(key) if key else None
        if isinstance(nested, dict):
            return nested
    return _PRICING_CFG


def priced_usd(usage, provider=None, model=None):
    """Cost of `usage` at the configured rates (USD per million tokens), or None when unpriced."""
    rates = _rates(provider, model)
    rate_in = rates.get("input_per_mtok")
    rate_out = rates.get("output_per_mtok")
    if rate_in is None or rate_out is None:
        return None
    rate_cached = rates.get("cached_input_per_mtok", rate_in)
    return (usage["input"] * float(rate_in) + usage["cached"] * float(rate_cached)
            + usage["output"] * float(rate_out)) / 1_000_000


def _cap(name, cast=float):
    """One llm_review.budget cap (0 = no cap). Raises ValueError for a value that isn't a number: reading "$5" as 0
    would turn the spending cap off."""
    value = _BUDGET_CFG.get(name) or 0
    try:
        return max(0, cast(value))
    except (TypeError, ValueError):
        raise ValueError(f"llm_review.budget.{name} must be a number (0 = no cap), not {value!r}") from None


def load_spend():
    """The spend ledger. A damaged one raises DamagedStateFile: read as empty, it would reset the daily caps."""
    entries = load_state(SPEND_PATH, [])
    return entries if isinstance(entries, list) else []


def spent_on(day, entries):
    """(usd, tokens) the AI review used on `day` (YYYY-MM-DD, local time), from the spend ledger."""
    todays = [e for e in entries if isinstance(e, dict) and e.get("date") == day]
    return (sum(float(e.get("usd") or 0) for e in todays),
            sum(whole_number(e.get("input_tokens")) + whole_number(e.get("cached_tokens")) + whole_number(e.get("output_tokens"))
                for e in todays))


PASS_TRIAGE, PASS_REVIEW = "triage", "review"


def _new_tally(model):
    return {"model": model or "", "calls": 0, "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0,
            "usd": 0.0, "usd_estimated": False, "usd_unknown": False}


def _tally_tokens(t):
    return t["input_tokens"] + t["cached_tokens"] + t["output_tokens"]


class Budget:
    """Running spend for the AI review, checked against the llm_review.budget caps (0 = no cap).

    Each call reserves its estimated cost before it starts and settles to the real usage after, so
    calls running in parallel cannot jointly pass a cap. The first cap reached stops the run; the
    remaining jobs (lower keyword scores, since reviews run best-first) wait for the next run.
    Usage is tallied per pass (triage, review), each priced at its own model's rates."""

    def __init__(self, today_usd=0.0, today_tokens=0):
        self.max_reviews = _cap("max_reviews_per_run", int)
        self.max_usd_run, self.max_usd_day = _cap("max_usd_per_run"), _cap("max_usd_per_day")
        self.max_tokens_run, self.max_tokens_day = _cap("max_tokens_per_run", int), _cap("max_tokens_per_day", int)
        self.today_usd, self.today_tokens = today_usd, today_tokens
        self.passes = {}  # stage -> tally
        self.started = self.reserved_tokens = 0
        self.reserved_usd = 0.0
        self.stopped_by = ""
        self._lock = threading.Lock()

    def _total(self, field):
        return sum(t[field] for t in self.passes.values())

    @property
    def tokens(self):
        return sum(_tally_tokens(t) for t in self.passes.values())

    def caps(self):
        named = {"reviews/run": self.max_reviews, "USD/run": self.max_usd_run, "USD/day": self.max_usd_day,
                 "tokens/run": self.max_tokens_run, "tokens/day": self.max_tokens_day}
        return {k: v for k, v in named.items() if v}

    def _estimate(self, prompt_chars, stage, model):
        # Average over this pass's replies when it has any: triage replies are far shorter than reviews
        tally = self.passes.get(stage)
        if tally and tally["calls"]:
            calls, output, usd_sum = tally["calls"], tally["output_tokens"], tally["usd"]
        else:
            calls, output, usd_sum = self._total("calls"), self._total("output_tokens"), self._total("usd")
        out = int(output / calls) if calls else EST_OUTPUT_TOKENS
        tokens = prompt_chars // CHARS_PER_TOKEN + out
        usd = priced_usd({"input": tokens - out, "cached": 0, "output": out}, model=model)
        if usd is None:  # no pricing set: assume the average reported cost so far
            usd = usd_sum / calls if calls else 0.0
        return tokens, usd

    def reserve(self, prompt_chars, stage=PASS_REVIEW, model=None):
        """The (tokens, usd) reserved for one `stage` call to `model`, or None once a cap would be passed."""
        with self._lock:
            if self.stopped_by:
                return None
            tokens, usd = self._estimate(prompt_chars, stage, model)
            run_tokens = self.tokens + self.reserved_tokens + tokens
            run_usd = self._total("usd") + self.reserved_usd + usd
            checks = (
                # A triage call is not a review: only Pass-2 calls count against reviews/run
                ("reviews/run", self.max_reviews if stage == PASS_REVIEW else 0, self.started + 1),
                ("tokens/run", self.max_tokens_run, run_tokens),
                ("tokens/day", self.max_tokens_day, self.today_tokens + run_tokens),
                ("USD/run", self.max_usd_run, run_usd),
                ("USD/day", self.max_usd_day, self.today_usd + run_usd),
            )
            for name, cap, value in checks:
                if cap and value > cap:
                    self.stopped_by = name
                    return None
            if stage == PASS_REVIEW:
                self.started += 1
            self.reserved_tokens += tokens
            self.reserved_usd += usd
            return tokens, usd

    def release(self, reservation):
        with self._lock:
            self.reserved_tokens -= reservation[0]
            self.reserved_usd -= reservation[1]

    def record(self, usage, stage=PASS_REVIEW, model=None):
        """Add one completed `stage` reply's usage from `model` (None when the CLI reported none)."""
        with self._lock:
            tally = self.passes.setdefault(stage, _new_tally(model))
            tally["calls"] += 1
            if not usage:
                tally["usd_unknown"] = True
                return
            tally["input_tokens"] += usage["input"]
            tally["cached_tokens"] += usage["cached"]
            tally["output_tokens"] += usage["output"]
            usd = usage.get("usd")
            if usd is None:
                usd = priced_usd(usage, model=model)
                if usd is None:
                    tally["usd_unknown"] = True
                    return
                tally["usd_estimated"] = True
            tally["usd"] += usd

    def recorder(self, stage, model):
        """An on_usage callback that records each reply under `stage` and `model`."""
        return lambda usage: self.record(usage, stage, model)

    def totals(self):
        """This run's usage, spend and caps, plus the day's running totals, as summary fields."""
        usd, tokens = float(self._total("usd")), self.tokens
        return {
            "input_tokens": self._total("input_tokens"), "cached_tokens": self._total("cached_tokens"),
            "output_tokens": self._total("output_tokens"), "tokens": tokens, "usd": round(usd, 4),
            "usd_estimated": any(t["usd_estimated"] for t in self.passes.values()),
            "usd_unknown": any(t["usd_unknown"] for t in self.passes.values()),
            "stopped_by": self.stopped_by, "caps": self.caps(),
            "today_usd": round(self.today_usd + usd, 4), "today_tokens": self.today_tokens + tokens,
            "passes": {stage: dict(t, usd=round(t["usd"], 4), tokens=_tally_tokens(t))
                       for stage, t in self.passes.items()},
        }


def write_spend(stats):
    """Append this pass to the spend ledger, dropping entries older than SPEND_KEEP_DAYS."""
    cutoff = (datetime.now() - timedelta(days=SPEND_KEEP_DAYS)).strftime("%Y-%m-%d")
    entries = [e for e in load_spend() if isinstance(e, dict) and str(e.get("date", "")) >= cutoff]
    entry = {k: stats[k] for k in (
        "time", "date", "provider", "model", "reviewed", "failed", "deferred", "cache_hits", "repost_hits",
        "input_tokens", "cached_tokens", "output_tokens", "usd", "usd_estimated", "usd_unknown")}
    if stats.get("triage_model"):
        entry["triage_model"] = stats["triage_model"]
    if stats.get("passes"):  # per-stage (Pass-1 triage / Pass-2 review) tokens and cost
        entry["passes"] = stats["passes"]
    entries.append(entry)
    atomic_write_json(SPEND_PATH, entries, indent=1)


def spend_line(stats):
    """One-line summary of an AI review pass's spend, for logs and notifications."""
    if not stats:
        return ""
    if stats["usd_unknown"] and not stats["usd"]:
        cost = f"{stats['tokens']:,} tokens"
    else:
        cost = f"{'~' if stats['usd_estimated'] or stats['usd_unknown'] else ''}${stats['usd']:.2f} ({stats['tokens']:,} tokens)"
    text = (f"AI review: {stats['reviewed'] + stats['failed']} call(s), {cost}; "
            f"{stats['cache_hits'] + stats['repost_hits']} reused from cache"
            + (f" ({stats['repost_hits']} reposts)" if stats["repost_hits"] else ""))
    if stats["deferred"]:
        text += f"; {stats['deferred']} deferred by the {stats['stopped_by']} cap"
    return text + "."
