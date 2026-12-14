"""
Local web app: http://localhost:8000
App mode: type app name(s) -> every ad, on any Facebook page, that links to that app.
Keyword mode: every ad that mentions the words.
"""

import asyncio
import hashlib
import json
import logging
import threading
import time
import webbrowser
from pathlib import Path

import uvicorn
import csv
import io
import re
import tempfile
import zipfile
from urllib.parse import urlparse

import certifi
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse

from scraper import DATA_DIR, PLAY_CATEGORIES, ScrapeError, scrape, scrape_apps, scrape_category

HERE = Path(__file__).parent
log = logging.getLogger("adlib")
PORT = 8000

app = FastAPI(title="Ad Library Finder")
search_lock = asyncio.Lock()  # one search at a time keeps Facebook happy
PROGRESS = {"msg": ""}
HISTORY = DATA_DIR / "saved_searches"
HISTORY.mkdir(exist_ok=True)


def search_key(params: dict) -> str:
    keep = ["mode", "q", "category", "chart", "top_n", "country", "status", "match", "langs", "max_pages", "depth"]
    norm = {k: str(params.get(k, "")).strip().lower() for k in keep}
    if norm["mode"] != "category":
        norm.update(category="", chart="", top_n="", depth="")
    if norm.get("depth") == "quick":
        norm.update(langs="", max_pages="")
    if norm["mode"] == "keyword":
        norm.update(langs="", max_pages="")
    return hashlib.sha1(json.dumps(norm, sort_keys=True).encode()).hexdigest()[:12]


def title_for(params: dict, result: dict) -> str:
    if params["mode"] == "category":
        return f"{result.get('category_name', params['category'])} · top {params['top_n']}"
    if params["mode"] == "app":
        names = [a["app"]["name"] for a in result.get("apps", [])]
        return ", ".join(names) or params["q"]
    return f"“{params['q']}” (keyword)"


def save_result(params: dict, result: dict) -> dict:
    """Save a search; mark ads that are new since the last run and ads that stopped."""
    key = search_key(params)
    f = HISTORY / f"{key}.json"
    old = None
    if f.exists():
        try:
            old = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            old = None
    now = time.time()
    new_ids = {a["ad_id"] for a in result["ads"]}
    if old:
        old_ads = {a["ad_id"]: a for a in old["result"]["ads"]}
        for a in result["ads"]:
            a["is_new"] = a["ad_id"] not in old_ads
        result["stopped"] = [a for i, a in old_ads.items() if i not in new_ids]
        result["previous_check"] = old.get("saved_at")
    else:
        for a in result["ads"]:
            a["is_new"] = False
        result["stopped"] = []
        result["previous_check"] = None
    app_counts = {a["app"]["name"]: a["ad_count"] for a in result.get("apps", [])}
    runs = (old or {}).get("runs", []) + [{"at": now, "ads": len(result["ads"]), "apps": app_counts}]
    result["saved_at"] = now
    result["search_id"] = key
    data = {"id": key, "params": params, "title": title_for(params, result), "saved_at": now,
            "runs": runs[-50:], "result": result}
    f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    result["runs"] = data["runs"]
    result["params"] = params
    result["title"] = data["title"]
    return result


def _safe(s, n=40):
    s = re.sub(r"[^\w\- ]+", "", str(s or "")).strip().replace(" ", "_")
    return s[:n] or "unknown"


def _ext(url, default):
    path = urlparse(url).path.lower()
    for e in (".mp4", ".jpg", ".jpeg", ".png", ".webp", ".gif"):
        if path.endswith(e):
            return e
    return default


def _allowed(url):
    host = (urlparse(url).hostname or "").lower()
    return host.endswith(".fbcdn.net") or host.endswith(".facebook.com") or host.endswith(".cdninstagram.com")


DOWNLOADS = {"busy": False}


@app.post("/api/download")
async def download(request: Request):
    """Fetch the selected ads' videos and images and return them as one zip file."""
    body = await request.json()
    items = body.get("items") or []
    if not items:
        return JSONResponse({"error": "Select at least one ad."}, status_code=400)
    if DOWNLOADS["busy"]:
        return JSONResponse({"error": "A download is already running."}, status_code=429)
    DOWNLOADS["busy"] = True
    want_v, want_i = body.get("videos", True), body.get("images", True)
    jobs = []
    for it in items:
        folder = f"{_safe(it.get('app') or 'ads')}/{_safe(it.get('page_name'))}"
        base = f"{folder}/{_safe(it.get('page_name'), 25)}_{it.get('ad_id')}"
        if want_v:
            for n, v in enumerate(it.get("videos") or [], 1):
                if v and _allowed(v):
                    jobs.append((f"{base}_video{n}{_ext(v, '.mp4')}", v))
        if want_i and (not it.get("videos") or body.get("thumbs_for_videos")):
            for n, im in enumerate(it.get("images") or [], 1):
                if im and _allowed(im):
                    jobs.append((f"{base}_image{n}{_ext(im, '.jpg')}", im))
    for old in DATA_DIR.glob("tmp*.zip"):  # clean up earlier downloads
        try:
            if time.time() - old.stat().st_mtime > 3600:
                old.unlink()
        except Exception:
            pass
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".zip", dir=DATA_DIR)
    tmp.close()
    failed, done = [], 0
    try:
        sem = asyncio.Semaphore(4)
        headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                                 "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                   "Referer": "https://www.facebook.com/"}
        async with httpx.AsyncClient(verify=certifi.where(), timeout=120, follow_redirects=True,
                                     headers=headers) as client:
            with zipfile.ZipFile(tmp.name, "w", zipfile.ZIP_STORED) as zf:
                lock = asyncio.Lock()

                async def fetch(name, url):
                    nonlocal done
                    async with sem:
                        try:
                            r = await client.get(url)
                            r.raise_for_status()
                            data = r.content
                        except Exception as e:
                            failed.append(f"{name}\t{type(e).__name__}: {e}\t{url}")
                            data = None
                    async with lock:
                        if data:
                            zf.writestr(name, data)
                        done += 1
                        set_progress(f"Downloading creatives… {done}/{len(jobs)}")

                await asyncio.gather(*(fetch(n, u) for n, u in jobs))
                # A sheet listing the downloaded ads
                buf = io.StringIO()
                w = csv.writer(buf)
                w.writerow(["App", "Page", "Ad ID", "Ad Library link", "Start date", "Days running", "Title", "Text", "CTA", "Landing page"])
                for it in items:
                    w.writerow([it.get("app", ""), it.get("page_name", ""), it.get("ad_id", ""),
                                f"https://www.facebook.com/ads/library/?id={it.get('ad_id')}", it.get("start_date", ""),
                                it.get("days_running", ""), it.get("title", ""), it.get("text", ""), it.get("cta", ""),
                                (it.get("links") or [""])[0]])
                zf.writestr("ads.csv", "\ufeff" + buf.getvalue())
                if failed:
                    zf.writestr("failed_downloads.txt",
                                "These files could not be downloaded. Facebook's media links expire after a few days; "
                                "click Refresh on the search and download again.\n\n" + "\n".join(failed))
    finally:
        DOWNLOADS["busy"] = False
        set_progress("")
    ok = len(jobs) - len(failed)
    fname = f"ad_creatives_{time.strftime('%Y%m%d_%H%M')}.zip"
    resp = FileResponse(tmp.name, media_type="application/zip", filename=fname)
    resp.headers["X-Downloaded"] = str(ok)
    resp.headers["X-Failed"] = str(len(failed))
    return resp


# --------------------------------------------------------------------------
# Multi-category background scan
# --------------------------------------------------------------------------

JOB = {"running": False, "stop": False, "categories": [], "done": [], "current": None,
       "started": None, "finished": None, "errors": [], "params": None, "saved_ids": []}


async def run_batch(params: dict):
    from scraper import Session
    cats = params["categories"]
    JOB.update(running=True, stop=False, categories=cats, done=[], current=None, started=time.time(),
               finished=None, errors=[], params=params, saved_ids=[])
    langs = [x for x in params.get("langs", "").split(",") if x.strip()]
    quick = params.get("depth", "quick") == "quick"
    cache = {}
    async with search_lock:
        try:
            async with Session(not params.get("show_browser"), False, set_progress) as s:
                for cat in cats:
                    if JOB["stop"]:
                        break
                    JOB["current"] = cat
                    try:
                        res = await scrape_category(
                            cat, chart=params["chart"], top_n=params["top_n"], country=params["country"],
                            status=params["status"], max_ads=params["max_ads"],
                            max_pages=0 if quick else params["max_pages"], progress=set_progress,
                            langs=[] if quick else langs, quick=quick, session=s,
                            should_stop=lambda: JOB["stop"], cache=cache)
                    except ScrapeError as e:
                        JOB["errors"].append(f"{PLAY_CATEGORIES.get(cat, cat)}: {e}")
                        if "login" in str(e).lower():
                            break
                        continue
                    if res.get("stopped"):
                        break  # don't save half-scanned categories (would distort comparisons)
                    sp = {"mode": "category", "q": "", "category": cat, "chart": params["chart"],
                          "top_n": params["top_n"], "country": params["country"], "status": params["status"],
                          "match": "any", "max_ads": params["max_ads"], "max_pages": params["max_pages"],
                          "langs": params.get("langs", ""), "depth": params.get("depth", "quick")}
                    saved = save_result(sp, res)
                    JOB["saved_ids"].append(saved["search_id"])
                    JOB["done"].append(cat)
        except Exception as e:
            JOB["errors"].append(f"{type(e).__name__}: {e}")
        finally:
            JOB.update(running=False, current=None, finished=time.time())
            set_progress("")


@app.post("/api/batch")
async def batch_start(request: Request):
    if JOB["running"] or search_lock.locked():
        return JSONResponse({"error": "A scan is already running. Stop it or wait for it to finish."}, status_code=429)
    b = await request.json()
    cats = [c for c in b.get("categories", []) if c in PLAY_CATEGORIES]
    if not cats:
        return JSONResponse({"error": "Pick at least one category."}, status_code=400)
    params = {"categories": cats, "chart": b.get("chart", "topselling_free"),
              "top_n": max(1, min(int(b.get("top_n", 50)), 100)), "country": b.get("country", "IN"),
              "status": b.get("status", "active"), "max_ads": max(10, min(int(b.get("max_ads", 200)), 1000)),
              "max_pages": max(0, min(int(b.get("max_pages", 10)), 50)), "langs": b.get("langs", ""),
              "depth": "full" if b.get("depth") == "full" else "quick", "show_browser": bool(b.get("show_browser"))}
    asyncio.create_task(run_batch(params))
    return {"ok": True, "categories": len(cats)}


@app.post("/api/batch/stop")
async def batch_stop():
    JOB["stop"] = True
    return {"ok": True}


@app.get("/api/batch")
async def batch_status():
    return {k: JOB[k] for k in ("running", "stop", "categories", "done", "current", "started", "finished",
                                "errors", "saved_ids")} | {"msg": PROGRESS["msg"],
                                "params": {k: v for k, v in (JOB["params"] or {}).items()}}


# --------------------------------------------------------------------------
# Cross-category overview: who is doubling down?
# --------------------------------------------------------------------------

def momentum(ad_count, l7, l30, prev):
    if not ad_count:
        return "No ads"
    if prev is not None:
        change = ad_count - prev
        pct = (100 * change / prev) if prev else (100 if ad_count else 0)
        if (pct >= 50 and change >= 5) or (prev == 0 and ad_count >= 5):
            return "Doubling down"
        if pct >= 15 and change >= 2:
            return "Growing"
        if pct <= -30:
            return "Pulling back"
        return "Steady"
    if l7 >= 10 and l7 / ad_count >= 0.3:
        return "Doubling down"
    if l30 >= 5 and l30 / ad_count >= 0.5:
        return "Growing"
    if l30 == 0 and ad_count >= 5:
        return "Old ads only"
    return "Steady"


@app.get("/api/overview")
async def overview():
    rows, cats = [], []
    for f in HISTORY.glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        p = d.get("params", {})
        if p.get("mode") != "category":
            continue
        r = d["result"]
        runs = d.get("runs", [])
        prev = runs[-2] if len(runs) > 1 else None
        cats.append({"id": d["id"], "category": p.get("category"), "name": r.get("category_name"),
                     "chart": p.get("chart"), "country": p.get("country"), "depth": p.get("depth", "full"),
                     "top_n": p.get("top_n"), "saved_at": d["saved_at"], "checks": len(runs), "params": p})
        by_app = {}
        for a in r.get("ads", []):
            by_app.setdefault(a.get("app"), []).append(a)
        for x in r.get("apps", []):
            name = x["app"]["name"]
            own = by_app.get(name, [])
            l7 = sum(1 for a in own if a.get("days_running") is not None and a["days_running"] <= 7)
            l30 = sum(1 for a in own if a.get("days_running") is not None and a["days_running"] <= 30)
            pv = prev.get("apps", {}).get(name) if prev else None
            trend = [run["apps"][name] for run in runs if name in (run.get("apps") or {})]
            rows.append({"search_id": d["id"], "category": p.get("category"), "category_name": r.get("category_name"),
                         "chart": p.get("chart"), "country": p.get("country"), "rank": x.get("rank"),
                         "app": name, "package": x["app"].get("android_id"), "icon": x["app"].get("icon"),
                         "play_url": x["app"].get("play_url"), "ads": x["ad_count"], "capped": x.get("capped", False),
                         "l7": l7, "l30": l30, "prev": pv, "change": None if pv is None else x["ad_count"] - pv,
                         "pages": x.get("pages_found"), "videos": sum(1 for a in own if a.get("videos")),
                         "trend": trend, "momentum": momentum(x["ad_count"], l7, l30, pv)})
    return {"categories": sorted(cats, key=lambda c: c["name"] or ""), "rows": rows}


@app.get("/api/history")
async def history():
    items = []
    for f in HISTORY.glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        r = d["result"]
        items.append({"id": d["id"], "title": d["title"], "mode": d["params"].get("mode"),
                      "country": d["params"].get("country"), "saved_at": d["saved_at"],
                      "ads": len(r.get("ads", [])), "new": sum(1 for a in r.get("ads", []) if a.get("is_new")),
                      "stopped": len(r.get("stopped", [])), "params": d["params"]})
    return sorted(items, key=lambda x: -x["saved_at"])


@app.get("/api/history/{sid}")
async def history_item(sid: str):
    f = HISTORY / f"{sid}.json"
    if not sid.isalnum() or not f.exists():
        return JSONResponse({"error": "Saved search not found."}, status_code=404)
    d = json.loads(f.read_text(encoding="utf-8"))
    r = d["result"]
    r.update(runs=d["runs"], params=d["params"], title=d["title"], search_id=d["id"], saved_at=d["saved_at"])
    return r


@app.delete("/api/history/{sid}")
async def history_delete(sid: str):
    f = HISTORY / f"{sid}.json"
    if sid.isalnum() and f.exists():
        f.unlink()
    return {"ok": True}


def set_progress(msg: str):
    PROGRESS["msg"] = msg
    if msg:
        log.info("   %s", msg)


@app.get("/")
async def index():
    return FileResponse(HERE / "static" / "index.html")


@app.get("/api/categories")
async def categories():
    return PLAY_CATEGORIES


@app.get("/api/progress")
async def progress():
    return {"msg": PROGRESS["msg"], "running": search_lock.locked()}


@app.get("/api/search")
async def search(q: str = "", mode: str = "app", category: str = "DATING", chart: str = "topselling_free",
                 top_n: int = 10, country: str = "IN", status: str = "active",
                 match: str = "any", max_ads: int = 200, max_pages: int = 10,
                 show_browser: bool = False, debug: bool = False, langs: str = "hi,mr,gu,kn,ta,te,or,as,bn"):
    q = q.strip()
    if not q and mode != "category":
        return JSONResponse({"error": "Type an app name first."}, status_code=400)
    max_ads = max(10, min(max_ads, 1000))
    max_pages = max(0, min(max_pages, 50))
    if search_lock.locked():
        return JSONResponse({"error": "Another search is still running. Wait for it to finish."}, status_code=429)
    async with search_lock:
        set_progress("Starting…")
        try:
            if mode == "category":
                result = await scrape_category(category, chart=chart, top_n=max(1, min(top_n, 50)),
                                               country=country, status=status, max_ads=max_ads,
                                               max_pages=max_pages, headless=not show_browser, debug=debug,
                                               progress=set_progress,
                                               langs=[x for x in langs.split(",") if x.strip()])
            elif mode == "app":
                result = await scrape_apps(q, country=country, status=status, max_ads=max_ads,
                                           max_pages=max_pages, headless=not show_browser,
                                           debug=debug, progress=set_progress,
                                           langs=[x for x in langs.split(",") if x.strip()])
            else:
                result = await scrape(q, country=country, status=status, match=match, max_ads=max_ads,
                                      headless=not show_browser, debug=debug, progress=set_progress)
            params = {"mode": mode, "q": q, "category": category, "chart": chart, "top_n": top_n,
                      "country": country, "status": status, "match": match, "max_ads": max_ads,
                      "max_pages": max_pages, "langs": langs}
            if result.get("ads") or result.get("apps"):
                result = save_result(params, result)
        except ScrapeError as e:
            return JSONResponse({"error": str(e)}, status_code=502)
        except Exception as e:  # unexpected -> show it so it can be fixed
            return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)
        finally:
            set_progress("")
    return result


def main():
    url = f"http://localhost:{PORT}"
    threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    log.info("\n  Ad Library Finder is running at %s\n  Press Ctrl+C here to stop it.\n", url)
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")


if __name__ == "__main__":
    main()
