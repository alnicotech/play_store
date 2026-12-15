"""
Play Pulse sync: scan Meta ads for the apps Play Pulse asks about, and hand the counts back.

Reads a target list (packages per country), scans the stalest apps first within a time budget,
saves progress after every app, then writes ads_<CC>.json and (unless --no-upload) uploads it to
the private Cloudflare Workers KV namespace that the Play Pulse page reads (keys ads_IN / ads_US).

    python pulse_sync.py --country IN --packages com.a.b,com.c.d --no-upload     # quick local test
    python pulse_sync.py --country all --budget-min 120                          # nightly run

Targets: --packages, --targets-file, or (default) the Play Store top-free charts per category, which are the
charts Play Pulse ranks, plus an optional private watchlist at ~/AdLibraryFinder-data/pulse/watchlist.json
({"IN": ["com.a.b"], "US": [...]}, scanned first).

Upload uses this Mac's wrangler login (npx wrangler login) and PULSE_KV_NAMESPACE_ID; no keys are stored here.

Exit codes: 0 = finished (including "deferred" and "budget reached"), 1 = error, 2 = invalid arguments.
"""

import argparse
import asyncio
import fcntl
import json
import logging
import os
import random
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from adstats import code, momentum
from scraper import DATA_DIR, ScrapeError, Session

SCHEMA = "play-pulse-meta-ads/1"
TARGETS_SCHEMA = "play-pulse-ad-targets/1"
COUNTRIES = ("IN", "US")
IST = timezone(timedelta(hours=5, minutes=30))

PULSE_DIR = DATA_DIR / "pulse"
LOG_DIR = PULSE_DIR / "logs"
OUT_DIR = PULSE_DIR / "out"
LOCK_FILE = PULSE_DIR / "lock"
WATCHLIST = PULSE_DIR / "watchlist.json"
CHART_TOP_N = {"IN": 15, "US": 5}   # apps per category taken from each country's top-free chart

MAX_ADS = 200                 # per keyword search; n >= MAX_ADS means "capped"
RESCAN_AFTER_DAYS = 6         # an app is not rescanned sooner than this
EXPORT_MAX_AGE_DAYS = 28      # apps not scanned for this long are left out of the export
DC_MIN_DAYS, DC_MAX_DAYS = 4, 14  # previous scan must be this old to compute a change
HISTORY_KEEP = 12
MIN_EXPORT_RATIO = 0.9        # refuse to upload an export much smaller than the last one
UI_URL = "http://127.0.0.1:8000"

log = logging.getLogger("pulse_sync")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(IST).isoformat(timespec="seconds")


def parse_iso(s):
    try:
        return datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None


def days_since(s) -> float:
    d = parse_iso(s)
    return (datetime.now(IST) - d).total_seconds() / 86400 if d else float("inf")


def write_json_atomic(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def git_sha() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=Path(__file__).parent,
                              capture_output=True, text=True, timeout=5).stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def ui_scan_running() -> bool:
    """True if the Ad Library Finder web app is mid-search or mid-batch (one browser at a time)."""
    for path in ("/api/batch", "/api/progress"):
        try:
            with urllib.request.urlopen(UI_URL + path, timeout=2) as r:
                if json.load(r).get("running"):
                    return True
        except (OSError, ValueError):
            return False  # web app not running
    return False


# --------------------------------------------------------------------------
# Upload: Cloudflare Workers KV via wrangler (uses this Mac's `wrangler login`)
# --------------------------------------------------------------------------

def kv_put(key: str, src: Path) -> None:
    ns = os.environ.get("PULSE_KV_NAMESPACE_ID")
    if not ns:
        raise RuntimeError("PULSE_KV_NAMESPACE_ID is not set")
    r = subprocess.run(["npx", "--yes", "wrangler@4", "kv", "key", "put", key, "--path", str(src),
                        "--namespace-id", ns, "--remote"], capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        raise RuntimeError(f"KV upload of {key} failed: {(r.stderr or r.stdout).strip()[-300:]}")


# --------------------------------------------------------------------------
# Targets and state
# --------------------------------------------------------------------------

async def chart_targets(countries) -> dict:
    """Top-free chart apps per Play category (cached per country per day) plus the private watchlist."""
    from scraper import PLAY_CATEGORIES
    today = f"{datetime.now(IST):%Y-%m-%d}"
    out = {}
    session = None
    try:
        for cc in countries:
            cache = PULSE_DIR / f"targets_{cc}_{today}.json"
            cached = read_json(cache, None)
            if cached is None:
                if session is None:
                    session = await Session(headless=True).__aenter__()
                best = {}
                for cat in PLAY_CATEGORIES:
                    ids, _ = await session.top_chart(cat, "topselling_free", CHART_TOP_N[cc], cc)
                    for rank, pkg in enumerate(ids, 1):
                        best[pkg] = min(best.get(pkg, 999), rank)
                cached = [{"p": p, "pri": 2 if r <= 5 else 3 if r <= 10 else 4, "why": f"chart#{r}"}
                          for p, r in best.items()]
                if cached:
                    write_json_atomic(cache, cached)
                log.info("%s: %d chart targets from %d categories", cc, len(cached), len(PLAY_CATEGORIES))
            watch = read_json(WATCHLIST, {}).get(cc) or []
            out[cc] = [{"p": p, "pri": 1, "why": "watchlist"} for p in watch] + cached
    finally:
        if session is not None:
            await session.__aexit__(None, None, None)
    return out


async def load_targets(args, countries) -> dict:
    """{country: [{"p": package, "pri": 1..4, ...}]}"""
    if args.packages:
        pkgs = [p.strip() for p in args.packages.split(",") if p.strip()]
        return {cc: [{"p": p, "pri": 1, "why": "manual"} for p in pkgs] for cc in COUNTRIES}
    if args.targets_file:
        data = read_json(Path(args.targets_file), None)
        if not data or data.get("schema") != TARGETS_SCHEMA:
            raise RuntimeError(f"{args.targets_file} is not a valid targets file")
        return {cc: data.get(cc) or [] for cc in COUNTRIES}
    targets = await chart_targets(countries)
    if not any(targets.values()):
        raise RuntimeError("Could not get any target apps from the Play Store charts")
    return {cc: targets.get(cc, []) for cc in COUNTRIES}


def state_path(cc: str) -> Path:
    return PULSE_DIR / f"state_{cc}.json"


def load_state(cc: str) -> dict:
    st = read_json(state_path(cc), {})
    st.setdefault("apps", {})
    st.setdefault("last_upload_count", 0)
    return st


def build_queue(targets: list, state: dict, force: bool) -> list:
    seen, queue = set(), []
    for t in targets:
        p = t.get("p")
        if not p or p in seen:
            continue
        seen.add(p)
        last = state["apps"].get(p, {}).get("s")
        if not force and days_since(last) < RESCAN_AFTER_DAYS:
            continue
        queue.append((int(t.get("pri", 4)), parse_iso(last) or datetime.min.replace(tzinfo=IST), p))
    queue.sort()
    return [p for _, _, p in queue]


# --------------------------------------------------------------------------
# Scanning one app
# --------------------------------------------------------------------------

def summarise(result: dict, previous: dict) -> dict:
    """Turn find_app_ads() output into one compact record (see the data contract in README)."""
    ads = result["ads"]
    n = len(ads)
    l7 = sum(1 for a in ads if a.get("days_running") is not None and a["days_running"] <= 7)
    l30 = sum(1 for a in ads if a.get("days_running") is not None and a["days_running"] <= 30)
    scanned_at = now_iso()
    prev_n = previous.get("n")
    gap = days_since(previous.get("s"))
    dc = n - prev_n if prev_n is not None and DC_MIN_DAYS <= gap <= DC_MAX_DAYS else None
    label = momentum(n, l7, l30, prev_n if dc is not None else None)
    searched = result.get("searched") or []
    history = (previous.get("h") or []) + [[scanned_at[:10], n]]
    return {
        "n": n, "l7": l7, "l30": l30,
        "cp": bool(result.get("capped")),
        "pg": result.get("pages_found") or 0,
        "vid": sum(1 for a in ads if a.get("videos")),
        "s": scanned_at,
        "m": code(label),
        "dc": dc,
        "h": history[-HISTORY_KEEP:],
        "q": searched[0]["word"] if searched else "",
        "err": None, "ea": None,
    }


async def scan_country(cc: str, queue: list, state: dict, deadline: float, max_apps: int) -> dict:
    run = {"started_at": now_iso(), "status": "complete", "scanned": 0, "errors": 0}
    todo = queue[:max_apps] if max_apps else queue
    if not todo:
        run["finished_at"] = now_iso()
        return run
    log.info("%s: %d apps to scan", cc, len(todo))
    async with Session(headless=True, debug=False, progress=lambda m: log.debug("   %s", m)) as s:
        for i, pkg in enumerate(todo, 1):
            if time.time() >= deadline:
                run["status"] = "budget"
                log.info("%s: time budget reached after %d apps", cc, run["scanned"])
                break
            previous = state["apps"].get(pkg, {})
            log.info("%s %d/%d %s", cc, i, len(todo), pkg)
            try:
                res = await s.find_app_ads(f"https://play.google.com/store/apps/details?id={pkg}",
                                           cc, "active", MAX_ADS, 0, None, quick=True)
                rec = summarise(res, previous)
                run["scanned"] += 1
                log.info("   %d Meta ads (%d new in 7d) · %s · searched “%s”", rec["n"], rec["l7"], rec["m"], rec["q"])
            except ScrapeError as e:
                if "login" in str(e).lower():
                    run["status"] = "login_wall"
                    log.warning("%s: Facebook asked for login/verification; stopping, progress kept", cc)
                    break
                rec = {**previous, "err": str(e)[:200], "ea": now_iso()}
                run["errors"] += 1
                log.warning("   failed: %s", e)
            except Exception as e:  # one bad app must not end the night
                rec = {**previous, "err": f"{type(e).__name__}: {e}"[:200], "ea": now_iso()}
                run["errors"] += 1
                log.warning("   failed: %s: %s", type(e).__name__, e)
            state["apps"][pkg] = rec
            write_json_atomic(state_path(cc), state)
            await asyncio.sleep(random.uniform(1.0, 3.0))  # be gentle with Facebook
    run["finished_at"] = now_iso()
    return run


# --------------------------------------------------------------------------
# Export and upload
# --------------------------------------------------------------------------

def export(cc: str, state: dict, run: dict, targets_generated_at) -> dict:
    apps = {p: r for p, r in state["apps"].items()
            if r.get("s") and days_since(r["s"]) <= EXPORT_MAX_AGE_DAYS}
    return {
        "schema": SCHEMA, "country": cc, "generated_at": now_iso(),
        "run": {**run, "targets_generated_at": targets_generated_at},
        "scanner": {"mode": "quick", "ad_status": "active", "max_ads": MAX_ADS, "git_sha": git_sha()},
        "apps": apps,
    }


def validate(doc: dict, last_count: int) -> str:
    if doc.get("schema") != SCHEMA or doc.get("country") not in COUNTRIES:
        return "schema or country is wrong"
    for p, r in doc["apps"].items():
        if not isinstance(r.get("n"), int) or not r.get("s"):
            return f"record for {p} is incomplete"
    if last_count and len(doc["apps"]) < MIN_EXPORT_RATIO * last_count:
        return f"only {len(doc['apps'])} apps vs {last_count} last time"
    return ""


def publish(cc: str, doc: dict, state: dict, upload: bool) -> None:
    out = OUT_DIR / f"ads_{cc}.json"
    write_json_atomic(out, doc)
    problem = validate(doc, state["last_upload_count"])
    if problem:
        log.error("%s: not uploading (%s); the last good data stays live. Local copy: %s", cc, problem, out)
        return
    if not upload:
        log.info("%s: %d apps written to %s (upload skipped)", cc, len(doc["apps"]), out)
        return
    kv_put(f"ads_{cc}", out)
    state["last_upload_count"] = len(doc["apps"])
    write_json_atomic(state_path(cc), state)
    log.info("%s: uploaded %d apps", cc, len(doc["apps"]))


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def parse_args(argv):
    ap = argparse.ArgumentParser(description="Scan Meta ads for Play Pulse target apps.")
    ap.add_argument("--country", default="all", choices=["IN", "US", "all"])
    ap.add_argument("--budget-min", type=float, default=120, help="stop starting new apps after this many minutes")
    ap.add_argument("--max-apps", type=int, default=0, help="scan at most this many apps per country (0 = no limit)")
    ap.add_argument("--packages", help="comma-separated package ids to scan instead of the targets list")
    ap.add_argument("--targets-file", help="read targets from this local file instead of the Play charts")
    ap.add_argument("--force", action="store_true", help="rescan even apps scanned in the last 6 days")
    ap.add_argument("--dry-run", action="store_true", help="show what would be scanned, scan nothing")
    ap.add_argument("--no-upload", action="store_true", help="write files locally only; do not upload to KV")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)
    if args.budget_min <= 0 or args.max_apps < 0:
        ap.error("--budget-min must be > 0 and --max-apps >= 0")
    return args


def setup_logging(verbose: bool) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handlers = [logging.StreamHandler(sys.stdout),
                logging.FileHandler(LOG_DIR / f"{datetime.now(IST):%Y-%m-%d}.log", encoding="utf-8")]
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(message)s", datefmt="%H:%M:%S", handlers=handlers)


async def run(args) -> int:
    deadline = time.time() + args.budget_min * 60
    countries = COUNTRIES if args.country == "all" else (args.country,)
    targets = await load_targets(args, countries)
    targets_meta = read_json(Path(args.targets_file), {}) if args.targets_file else {"generated_at": now_iso()}
    login_wall = False
    for cc in countries:
        state = load_state(cc)
        queue = build_queue(targets[cc], state, args.force or bool(args.packages))
        if args.dry_run:
            shown = queue[:args.max_apps] if args.max_apps else queue
            log.info("%s: would scan %d apps: %s", cc, len(shown), ", ".join(shown[:20]) + (" …" if len(shown) > 20 else ""))
            continue
        if login_wall:
            run_info = {"started_at": now_iso(), "finished_at": now_iso(), "status": "login_wall",
                        "scanned": 0, "errors": 0}
        else:
            run_info = await scan_country(cc, queue, state, deadline, args.max_apps)
            login_wall = run_info["status"] == "login_wall"
        publish(cc, export(cc, state, run_info, targets_meta.get("generated_at")), state, not args.no_upload)
    return 0


def main(argv=None) -> int:
    args = parse_args(argv)
    setup_logging(args.verbose)
    PULSE_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.info("Another pulse_sync run is in progress; exiting.")
            return 0
        if not args.dry_run and ui_scan_running():
            log.info("The Ad Library Finder web app is running a search; deferring to the next run.")
            return 0
        try:
            return asyncio.run(run(args))
        except Exception as e:
            log.error("pulse_sync failed: %s: %s", type(e).__name__, e)
            return 1


if __name__ == "__main__":
    sys.exit(main())
