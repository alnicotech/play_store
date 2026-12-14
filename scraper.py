"""
Meta Ad Library scraper.

Opens the public Ad Library (facebook.com/ads/library) in a Chrome window driven
by Playwright, scrolls through the results, and reads the ad data Facebook loads
in the background (the page's embedded JSON + its GraphQL responses).
No Facebook login is used.
"""

import asyncio
import json
import re
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

AD_LIBRARY = "https://www.facebook.com/ads/library/"
# Saved data lives outside the tool folder so updating the tool never deletes it
DATA_DIR = Path.home() / "AdLibraryFinder-data"
DATA_DIR.mkdir(exist_ok=True)
DEBUG_DIR = DATA_DIR / "debug"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class ScrapeError(Exception):
    pass


# --------------------------------------------------------------------------
# URL building
# --------------------------------------------------------------------------

def build_url(query: str, country: str = "IN", status: str = "active", match: str = "any") -> str:
    query = query.strip()
    # Already an Ad Library link -> use as-is
    if query.startswith("http"):
        return query
    params = {
        "active_status": status,          # active | all | inactive
        "ad_type": "all",
        "country": country,               # IN, US, ... or ALL
        "is_targeted_country": "false",
        "media_type": "all",
    }
    # A bare number is treated as a Facebook Page ID -> all ads of that page
    if query.isdigit():
        params["search_type"] = "page"
        params["view_all_page_id"] = query
    elif match == "exact":
        params["q"] = f'"{query}"'
        params["search_type"] = "keyword_exact_phrase"
    else:
        params["q"] = query
        params["search_type"] = "keyword_unordered"
    return AD_LIBRARY + "?" + urllib.parse.urlencode(params)


# --------------------------------------------------------------------------
# JSON extraction
# --------------------------------------------------------------------------

def iter_json(text: str):
    """Yield JSON objects from a Facebook response body (may hold several)."""
    if not text:
        return
    text = text.strip()
    if text.startswith("for (;;);"):
        text = text[9:]
    try:
        yield json.loads(text)
        return
    except Exception:
        pass
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("for (;;);"):
            line = line[9:]
        if not line or line[0] not in "{[":
            continue
        try:
            yield json.loads(line)
        except Exception:
            continue


SCRIPT_JSON_RE = re.compile(r'<script type="application/json"[^>]*>(.*?)</script>', re.S)


def iter_html_json(html: str):
    for m in SCRIPT_JSON_RE.finditer(html or ""):
        body = m.group(1)
        if "ad_archive_id" not in body and "search_results_connection" not in body:
            continue
        try:
            yield json.loads(body)
        except Exception:
            continue


def walk(obj, ads_out: list, meta: dict):
    """Find every raw ad dict (has ad_archive_id + snapshot) anywhere in obj."""
    stack = [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            if "ad_archive_id" in o and isinstance(o.get("snapshot"), dict):
                ads_out.append(o)
                continue
            src = o.get("search_results_connection")
            if isinstance(src, dict) and isinstance(src.get("count"), int):
                meta["total_reported"] = src["count"]
            stack.extend(o.values())
        elif isinstance(o, list):
            stack.extend(o)


# --------------------------------------------------------------------------
# Normalising one ad
# --------------------------------------------------------------------------

def unwrap_fb_link(url):
    if not url or not isinstance(url, str):
        return None
    if "l.facebook.com/l.php" in url:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        if qs.get("u"):
            return qs["u"][0]
    return url


PLAY_RE = re.compile(r"play\.google\.com/store/apps/details\?(?:.*&)?id=([\w\.]+)", re.I)
APPLE_RE = re.compile(r"(?:apps|itunes)\.apple\.com/.*?/id(\d+)", re.I)


def store_id(url: str):
    if not url:
        return None
    m = PLAY_RE.search(url)
    if m:
        return "android:" + m.group(1)
    m = APPLE_RE.search(url)
    if m:
        return "ios:" + m.group(1)
    return None


def _text(v):
    if isinstance(v, dict):
        return v.get("text") or ""
    return v or ""


def to_date(ts):
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).date().isoformat()
    except Exception:
        return None


def normalize(raw: dict) -> dict:
    s = raw.get("snapshot") or {}
    cards = s.get("cards") or []

    body = _text(s.get("body"))
    if (not body or "{{" in body) and cards:
        body = _text(cards[0].get("body")) or body

    title = s.get("title") or (cards[0].get("title") if cards else None)

    links = []
    for u in [s.get("link_url")] + [c.get("link_url") for c in cards]:
        u = unwrap_fb_link(u)
        if u and u not in links:
            links.append(u)

    images, videos = [], []
    for src in [s] + cards:
        if src is s:
            for im in s.get("images") or []:
                u = im.get("original_image_url") or im.get("resized_image_url")
                if u:
                    images.append(u)
            for v in s.get("videos") or []:
                videos.append({
                    "url": v.get("video_hd_url") or v.get("video_sd_url"),
                    "preview": v.get("video_preview_image_url"),
                })
        else:
            u = src.get("original_image_url") or src.get("resized_image_url")
            if u:
                images.append(u)
            if src.get("video_hd_url") or src.get("video_sd_url"):
                videos.append({
                    "url": src.get("video_hd_url") or src.get("video_sd_url"),
                    "preview": src.get("video_preview_image_url"),
                })

    thumb = images[0] if images else (videos[0]["preview"] if videos else None)

    start = to_date(raw.get("start_date"))
    end = to_date(raw.get("end_date"))
    days = None
    if raw.get("start_date"):
        try:
            days = max(0, int((time.time() - int(raw["start_date"])) // 86400))
        except Exception:
            pass

    page_id = str(raw.get("page_id") or s.get("page_id") or "")
    ad_id = str(raw.get("ad_archive_id"))
    stores = sorted({sid for sid in (store_id(u) for u in links) if sid})

    return {
        "ad_id": ad_id,
        "ad_library_url": f"https://www.facebook.com/ads/library/?id={ad_id}",
        "page_id": page_id,
        "page_name": raw.get("page_name") or s.get("page_name") or "",
        "page_url": s.get("page_profile_uri") or (f"https://www.facebook.com/{page_id}" if page_id else ""),
        "page_likes": s.get("page_like_count"),
        "page_picture": s.get("page_profile_picture_url"),
        "is_active": raw.get("is_active"),
        "start_date": start,
        "end_date": end,
        "days_running": days,
        "platforms": raw.get("publisher_platform") or [],
        "format": s.get("display_format"),
        "text": body,
        "title": title,
        "cta": s.get("cta_text"),
        "caption": s.get("caption"),
        "links": links,
        "store_ids": stores,
        "thumbnail": thumb,
        "images": images[:10],
        "videos": [v for v in videos if v.get("url")][:5],
        "versions": raw.get("collation_count") or 1,
    }


# --------------------------------------------------------------------------
# Browser session (one Chrome window reused for several searches)
# --------------------------------------------------------------------------

async def _launch(p, headless: bool):
    args = ["--disable-blink-features=AutomationControlled"]
    try:
        # The user's real Google Chrome looks most like a normal visitor
        return await p.chromium.launch(channel="chrome", headless=headless, args=args)
    except Exception:
        return await p.chromium.launch(headless=headless, args=args)


class Session:
    def __init__(self, headless=True, debug=False, progress=None):
        self.headless, self.debug = headless, debug
        self.progress = progress or (lambda msg: None)
        self.debug_folder = None

    async def __aenter__(self):
        from playwright.async_api import async_playwright
        self._pw = await async_playwright().start()
        self.browser = await _launch(self._pw, self.headless)
        self.ctx = await self.browser.new_context(
            user_agent=USER_AGENT, locale="en-US", viewport={"width": 1400, "height": 950})
        return self

    async def __aexit__(self, *exc):
        try:
            await self.browser.close()
        finally:
            await self._pw.stop()

    async def collect(self, url: str, max_ads: int = 200, time_limit: int = 150) -> dict:
        """Open one Ad Library URL, scroll, and return the normalised ads."""
        raw_ads: dict[str, dict] = {}
        meta: dict = {}
        bodies: list[str] = []
        pending: set = set()
        started = time.time()

        def ingest(obj):
            found = []
            walk(obj, found, meta)
            for r in found:
                raw_ads.setdefault(str(r.get("ad_archive_id")), r)

        async def handle_response(resp):
            if "/api/graphql" not in resp.url:
                return
            try:
                text = await resp.text()
            except Exception:
                return
            if self.debug or len(bodies) < 40:
                bodies.append(text)
            for obj in iter_json(text):
                ingest(obj)

        page = await self.ctx.new_page()

        def on_response(resp):
            t = asyncio.ensure_future(handle_response(resp))
            pending.add(t)
            t.add_done_callback(pending.discard)

        page.on("response", on_response)
        try:
            try:
                main = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            except Exception as e:
                raise ScrapeError(f"Could not open the Ad Library: {e}")
            html = ""
            try:
                html = await main.text() if main else ""
            except Exception:
                pass
            for obj in iter_html_json(html):
                ingest(obj)
            await page.wait_for_timeout(3500)

            if "login" in page.url or "checkpoint" in page.url:
                self.debug_folder = await _dump_debug(page, html, bodies, "login_wall")
                raise ScrapeError("Facebook showed a login/verification page. Wait 10-15 minutes and try "
                                  "again, or tick 'Show browser' to see what it shows.")

            stagnant = 0
            while len(raw_ads) < max_ads and stagnant < (4 if raw_ads else 2) and time.time() - started < time_limit:
                before = len(raw_ads)
                try:
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    await page.mouse.wheel(0, 4000)
                except Exception:
                    break
                await page.wait_for_timeout(2200)
                if pending:
                    await asyncio.gather(*list(pending), return_exceptions=True)
                stagnant = stagnant + 1 if len(raw_ads) == before else 0
            if pending:
                await asyncio.gather(*list(pending), return_exceptions=True)

            fallback_ids = []
            if not raw_ads:
                try:
                    txt = await page.inner_text("body")
                    fallback_ids = list(dict.fromkeys(re.findall(r"Library ID:\s*(\d+)", txt)))
                    if "No ads match" in txt or "0 results" in txt:
                        meta["total_reported"] = 0
                except Exception:
                    pass
            if self.debug or (not raw_ads and meta.get("total_reported") != 0):
                self.debug_folder = await _dump_debug(page, html, bodies, "run")
        finally:
            await page.close()

        ads = [normalize(r) for r in raw_ads.values()][:max_ads]
        if not ads and fallback_ids:
            ads = [{
                "ad_id": i, "ad_library_url": f"https://www.facebook.com/ads/library/?id={i}",
                "page_id": "", "page_name": "(unknown)", "page_url": "", "links": [], "store_ids": [],
                "text": "", "platforms": [], "images": [], "videos": [], "versions": 1,
                "days_running": None, "start_date": None, "partial": True,
            } for i in fallback_ids]
        return {"ads": ads, "total_reported": meta.get("total_reported")}

    # ------------------------------------------------------------------
    # App lookup (Play Store / App Store)
    # ------------------------------------------------------------------

    async def resolve_app(self, text: str, country: str = "IN") -> dict:
        text = text.strip()
        gl = country if country != "ALL" else "IN"
        app = {"input": text, "name": None, "android_id": None, "ios_id": None,
               "icon": None, "play_url": None, "ios_url": None}

        m = PLAY_RE.search(text)
        a = APPLE_RE.search(text)
        if m:
            app["android_id"] = m.group(1)
        elif a:
            app["ios_id"] = a.group(1)
        elif re.fullmatch(r"[A-Za-z][\w]*(\.[\w]+)+", text):   # looks like com.company.app
            app["android_id"] = text
        else:
            self.progress(f"Looking up “{text}” on the Play Store…")
            app["android_id"] = await self._play_search(text, gl)

        if app["android_id"]:
            await self._play_details(app, gl)

        # iOS: look up by id, or search by name
        try:
            if app["ios_id"]:
                r = await self.ctx.request.get(f"https://itunes.apple.com/lookup?id={app['ios_id']}&country={gl.lower()}")
                res = (await r.json()).get("results") or []
            else:
                term = short_name(app["name"] or text)
                r = await self.ctx.request.get("https://itunes.apple.com/search?" + urllib.parse.urlencode(
                    {"term": term, "entity": "software", "country": gl.lower(), "limit": 5}))
                res = (await r.json()).get("results") or []
                key = _key(short_name(app["name"] or text))
                res = [x for x in res if key and key == _key(x.get("trackName", ""))]
            if res:
                x = res[0]
                app["ios_id"] = str(x.get("trackId"))
                app["ios_url"] = x.get("trackViewUrl")
                app["name"] = app["name"] or x.get("trackName")
                app["icon"] = app["icon"] or x.get("artworkUrl100")
        except Exception:
            pass

        if not app["name"] or app["name"].startswith("http"):
            app["name"] = _pkg_word(app["android_id"]).title() if app["android_id"] else text
        app["short_name"] = short_name(app["name"])
        return app

    async def _play_search(self, term, gl):
        page = await self.ctx.new_page()
        try:
            await page.goto("https://play.google.com/store/search?" + urllib.parse.urlencode(
                {"q": term, "c": "apps", "hl": "en", "gl": gl}), wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(1500)
            html = await page.content()
        except Exception:
            return None
        finally:
            await page.close()
        ids = list(dict.fromkeys(re.findall(r"/store/apps/details\?id=([\w\.]+)", html)))
        if not ids:
            return None
        key = _key(term)
        # Prefer an id that contains the searched name (e.g. "crafto" in com.crafto.android)
        for i in ids[:10]:
            if key and key in _key(i):
                return i
        return ids[0]

    async def _play_details(self, app, gl):
        page = await self.ctx.new_page()
        try:
            url = f"https://play.google.com/store/apps/details?id={app['android_id']}&hl=en&gl={gl}"
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            app["play_url"] = f"https://play.google.com/store/apps/details?id={app['android_id']}"
            title = (await page.title()) or ""
            title = re.sub(r"\s*-\s*Apps on Google Play\s*$", "", title).strip()
            if title and "not found" not in title.lower():
                app["name"] = title
            icon = await page.get_attribute('meta[property="og:image"]', "content")
            app["icon"] = icon
        except Exception:
            pass
        finally:
            await page.close()

    # ------------------------------------------------------------------
    # App -> pages -> ads
    # ------------------------------------------------------------------

    async def top_chart(self, category: str, chart: str = "topselling_free", n: int = 10,
                        country: str = "IN") -> tuple[list[str], str]:
        """Top apps of a Play Store category. Returns (package ids in rank order, source)."""
        gl = country if country != "ALL" else "IN"
        ids: list[str] = []
        # 1) Play Store's own top-chart request (what the Play website uses)
        try:
            inner = json.dumps([[None, [[None, [None, max(n, 20)]], None, None, [113]], [2, chart, category]]])
            freq = json.dumps([[["vyAe2", inner]]])
            r = await self.ctx.request.post(
                f"https://play.google.com/_/PlayStoreUi/data/batchexecute?hl=en&gl={gl}",
                form={"f.req": freq}, timeout=30000)
            text = await r.text()
            for line in text.splitlines():
                if '"vyAe2"' not in line:
                    continue
                try:
                    outer = json.loads(line)
                except Exception:
                    continue
                for item in outer:
                    if isinstance(item, list) and len(item) > 2 and item[1] == "vyAe2" and isinstance(item[2], str):
                        ids += _package_ids(json.loads(item[2]))
        except Exception:
            pass
        ids = list(dict.fromkeys(ids))
        if ids:
            return ids[:n], "Play Store top chart"

        # 2) Fallback: the category page on the Play website (popular apps, not the exact chart)
        page = await self.ctx.new_page()
        try:
            await page.goto(f"https://play.google.com/store/apps/category/{category}?hl=en&gl={gl}",
                            wait_until="domcontentloaded", timeout=45000)
            await page.wait_for_timeout(2500)
            html = await page.content()
            ids = list(dict.fromkeys(re.findall(r"/store/apps/details\?id=([\w\.]+)", html)))
        except Exception:
            ids = []
        finally:
            await page.close()
        return ids[:n], "Play Store category page (popular apps)"

    async def transliterate(self, word: str, lang: str = "hi") -> list[str]:
        """English -> Indian-language spellings via Google Input Tools."""
        try:
            r = await self.ctx.request.get("https://inputtools.google.com/request?" + urllib.parse.urlencode(
                {"text": word, "itc": f"{lang}-t-i0-und", "num": 3}), timeout=15000)
            j = await r.json()
            if j and j[0] == "SUCCESS":
                return [s for s in j[1][0][1] if s][:3]
        except Exception:
            pass
        return []

    async def build_keywords(self, app: dict, user_text: str, extra: list[str], langs: list[str]) -> list[str]:
        base = app["short_name"]                       # "Tinder Dating App"
        brand = brand_word(base)                       # "Tinder"
        typed = user_text.strip()
        words = []
        if typed and not typed.startswith("http") and not re.fullmatch(r"[\w]+(\.[\w]+)+", typed):
            words.append(typed)
        words.append(brand)
        split = camel_split(brand)                     # "ShareChat" -> "Share Chat"
        if split != brand:
            words.append(split)
        if base != brand and len(base.split()) <= 3:
            words.append(base)
        pkg = _pkg_word(app.get("android_id"))
        flat = {re.sub(r"[^a-z0-9]", "", w.lower()) for w in words}
        if pkg and len(pkg) >= 4 and pkg not in flat:
            words.append(pkg)
        words += extra
        if langs and brand and re.search(r"[A-Za-z]", brand):
            joined = re.sub(r"[^A-Za-z0-9]", "", brand)
            for lang in langs:
                self.progress(f"{app['name']}: getting {LANG_NAMES.get(lang, lang)} spelling of “{brand}”…")
                if split != brand:  # word by word: "Share Chat" -> "शेयर चैट"
                    parts = [((await self.transliterate(w, lang)) or [""])[0] for w in split.split()]
                    if all(parts):
                        words.append(" ".join(parts))
                one = await self.transliterate(joined, lang)
                words += one[:2 if lang == "hi" else 1]
        out, seen = [], set()
        for w in words:
            w = w.strip()
            if w and w.lower() not in seen:
                seen.add(w.lower())
                out.append(w)
        return out[:30]

    async def find_app_ads(self, entry, country="IN", status="active", max_ads=200, max_pages=10, langs=None,
                           quick=False):
        # Entry: "app name or link | extra word | शेयर चैट | 1234567890 (page id)"
        parts = [x.strip() for x in entry.split("|") if x.strip()]
        text = parts[0]
        extra, known_pages = [], []
        for x in parts[1:]:
            m = re.search(r"view_all_page_id=(\d+)", x)
            if m:
                known_pages.append(m.group(1))
            elif x.isdigit():
                known_pages.append(x)
            else:
                extra.append(x)

        app = await self.resolve_app(text, country)
        if not (app["android_id"] or app["ios_id"]):
            raise ScrapeError(f"Couldn't find “{text}” on the Play Store or App Store. "
                              "Paste the app's Play Store link instead.")

        if quick:  # one fast search on the brand word
            keywords = list(dict.fromkeys([brand_word(app["short_name"])] + extra))
            max_pages = 0
        else:
            keywords = await self.build_keywords(app, text, extra, langs or [])
        matched: dict[str, dict] = {}
        searched, other_links = [], {}
        capped = False
        for kw in keywords:
            self.progress(f"{app['name']}: searching the Ad Library for “{kw}”…")
            res = await self.collect(build_url(kw, country, status, "any"), max_ads=max_ads, time_limit=120)
            hits = 0
            for ad in res["ads"]:
                if matches_app(ad, app):
                    if ad["ad_id"] not in matched:
                        hits += 1
                    matched.setdefault(ad["ad_id"], ad)
                else:
                    for u in ad.get("links") or []:
                        d = store_id(u) or urllib.parse.urlparse(u).netloc.replace("www.", "")
                        if d:
                            other_links[d] = other_links.get(d, 0) + 1
            searched.append({"word": kw, "ads_checked": len(res["ads"]), "app_ads": hits})
            if len(res["ads"]) >= max_ads:
                capped = True

        remembered = memory_get(app) if max_pages else []
        page_ids = list(dict.fromkeys(known_pages + remembered +
                                      [a["page_id"] for a in matched.values() if a.get("page_id")]))
        scanned = []
        todo = page_ids[:max_pages]
        for n, pid in enumerate(todo, 1):
            pname = next((a["page_name"] for a in matched.values() if a["page_id"] == pid), pid)
            self.progress(f"{app['name']}: checking all ads of page {n}/{len(todo)} – {pname}…")
            try:
                res = await self.collect(build_url(pid, country, status), max_ads=300, time_limit=90)
            except ScrapeError:
                raise
            except Exception:
                continue
            scanned.append(pid)
            for ad in res["ads"]:
                if matches_app(ad, app):
                    matched.setdefault(ad["ad_id"], ad)

        for ad in matched.values():
            ad["app"] = app["name"]
        found_pages = list(dict.fromkeys(a["page_id"] for a in matched.values() if a.get("page_id")))
        memory_add(app, found_pages + known_pages)
        return {
            "app": app,
            "ads": list(matched.values()),
            "searched": searched,
            "pages_found": len(found_pages),
            "pages_scanned": len(scanned),
            "remembered_pages": len(remembered),
            "other_links": sorted(other_links.items(), key=lambda x: -x[1])[:6],
            "capped": capped,
        }


# --------------------------------------------------------------------------
# Helpers: names, page memory
# --------------------------------------------------------------------------

PKG_RE = re.compile(r"^[a-zA-Z][\w]*(\.[\w]+)+$")


def _package_ids(obj) -> list[str]:
    """Package ids from a Play Store response, in order. App ids appear as ["com.x.y", 7]."""
    out, stack = [], [obj]
    while stack:
        o = stack.pop(0)
        if isinstance(o, list):
            if len(o) == 2 and isinstance(o[0], str) and o[1] == 7 and PKG_RE.match(o[0]):
                out.append(o[0])
                continue
            stack = [x for x in o if isinstance(x, list)] + stack
    return out


PLAY_CATEGORIES = {
    "DATING": "Dating", "SOCIAL": "Social", "COMMUNICATION": "Communication", "ENTERTAINMENT": "Entertainment",
    "PHOTOGRAPHY": "Photography", "VIDEO_PLAYERS": "Video players & editors", "MUSIC_AND_AUDIO": "Music & audio",
    "EDUCATION": "Education", "FINANCE": "Finance", "SHOPPING": "Shopping", "FOOD_AND_DRINK": "Food & drink",
    "LIFESTYLE": "Lifestyle", "HEALTH_AND_FITNESS": "Health & fitness", "MEDICAL": "Medical",
    "PRODUCTIVITY": "Productivity", "TOOLS": "Tools", "PERSONALIZATION": "Personalization",
    "BUSINESS": "Business", "NEWS_AND_MAGAZINES": "News & magazines", "BOOKS_AND_REFERENCE": "Books & reference",
    "COMICS": "Comics", "ART_AND_DESIGN": "Art & design", "BEAUTY": "Beauty", "PARENTING": "Parenting",
    "TRAVEL_AND_LOCAL": "Travel & local", "MAPS_AND_NAVIGATION": "Maps & navigation",
    "AUTO_AND_VEHICLES": "Auto & vehicles", "HOUSE_AND_HOME": "House & home", "SPORTS": "Sports",
    "EVENTS": "Events", "WEATHER": "Weather", "GAME": "Games (all)", "GAME_CASUAL": "Games: Casual",
    "GAME_PUZZLE": "Games: Puzzle", "GAME_ACTION": "Games: Action", "GAME_CARD": "Games: Card",
    "GAME_CASINO": "Games: Casino", "GAME_STRATEGY": "Games: Strategy", "GAME_SPORTS": "Games: Sports",
    "GAME_WORD": "Games: Word", "GAME_ARCADE": "Games: Arcade", "GAME_BOARD": "Games: Board",
    "GAME_RACING": "Games: Racing", "GAME_SIMULATION": "Games: Simulation", "GAME_ROLE_PLAYING": "Games: Role playing",
}

LANG_NAMES = {"hi": "Hindi", "mr": "Marathi", "gu": "Gujarati", "kn": "Kannada", "ta": "Tamil",
              "te": "Telugu", "or": "Odia", "as": "Assamese", "bn": "Bengali", "ml": "Malayalam", "pa": "Punjabi"}

GENERIC_PKG = {"com", "in", "co", "app", "apps", "android", "mobile", "www", "org", "net", "io", "ai",
               "prod", "release", "main", "official", "free", "lite", "pro", "client", "user", "consumer"}


def short_name(name: str) -> str:
    """'ShareChat – Videos & Status' -> 'ShareChat'."""
    s = re.split(r"\s*[-–—:|(（\[]\s*|\s+&\s+|,", name or "")[0]
    return s.strip(" .!") or (name or "").strip()


GENERIC_WORDS = {"app", "apps", "the", "my", "new", "free", "online", "india", "official", "best", "pro", "lite"}


def brand_word(name: str) -> str:
    """'Tinder Dating App' -> 'Tinder'; 'ShareChat' -> 'ShareChat'."""
    for w in (name or "").split():
        if re.sub(r"[^a-z0-9]", "", w.lower()) not in GENERIC_WORDS and len(re.sub(r"\W", "", w)) >= 3:
            return w.strip(" .!,")
    return (name or "").strip()


def camel_split(s: str) -> str:
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s or "")


def _pkg_word(pkg) -> str:
    if not pkg:
        return ""
    parts = [x for x in pkg.lower().split(".") if x not in GENERIC_PKG and not x.isdigit()]
    return max(parts, key=len) if parts else ""


MEMORY_FILE = DATA_DIR / "pages_memory.json"


def _mem_key(app):
    return app.get("android_id") or ("ios:" + str(app.get("ios_id")))


def memory_get(app) -> list:
    try:
        return json.loads(MEMORY_FILE.read_text()).get(_mem_key(app), [])
    except Exception:
        return []


def memory_add(app, page_ids):
    try:
        data = json.loads(MEMORY_FILE.read_text()) if MEMORY_FILE.exists() else {}
    except Exception:
        data = {}
    k = _mem_key(app)
    data[k] = list(dict.fromkeys(data.get(k, []) + [p for p in page_ids if p]))
    MEMORY_FILE.write_text(json.dumps(data, indent=1))


# --------------------------------------------------------------------------
# Does an ad promote this app?
# --------------------------------------------------------------------------

TRACKING_HOSTS = ("onelink.me", "adjust.com", "adj.st", "app.link", "branch.io", "bnc.lt", "appsflyer",
                  "page.link", "smart.link", "sng.link", "singular.net", "kochava", "go.link", "apps.link")


def _key(s: str) -> str:
    """'Crafto - Festival Post Maker' -> 'crafto' (first word, letters/digits only)."""
    s = (s or "").lower()
    s = re.split(r"[\s\-–:|]", s.strip())[0] if s.strip() else ""
    return re.sub(r"[^a-z0-9]", "", s)


def matches_app(ad: dict, app: dict) -> bool:
    aid = (app.get("android_id") or "").lower()
    iid = app.get("ios_id") or ""
    key = _key(app.get("short_name") or app.get("name") or "")
    for u in ad.get("links") or []:
        low = urllib.parse.unquote(u).lower()
        if aid and re.search(r"[?&]id=" + re.escape(aid) + r"(?:&|$|#)", low):
            return True
        if iid and re.search(r"/id" + re.escape(iid) + r"(?:\D|$)", low):
            return True
        # Attribution links such as crafto.onelink.me/xyz
        if key and len(key) >= 4 and any(h in low for h in TRACKING_HOSTS) and key in low:
            return True
    return False


# --------------------------------------------------------------------------
# Entry points used by app.py
# --------------------------------------------------------------------------

async def scrape(query, country="IN", status="active", match="any", max_ads=200,
                 headless=True, debug=False, progress=None, time_limit=150) -> dict:
    """Plain keyword search (all ads that mention the words)."""
    started = time.time()
    url = build_url(query, country, status, match)
    async with Session(headless, debug, progress) as s:
        (progress or (lambda m: None))("Searching the Ad Library…")
        res = await s.collect(url, max_ads=max_ads, time_limit=time_limit)
        folder = s.debug_folder
    return {"mode": "keyword", "query": query, "ad_library_search_url": url,
            "total_reported": res["total_reported"], "ads": res["ads"],
            "seconds": round(time.time() - started, 1),
            "debug_folder": str(folder) if folder else None}


async def scrape_apps(apps_text, country="IN", status="active", max_ads=200, max_pages=10,
                      headless=True, debug=False, progress=None, langs=None) -> dict:
    """App mode: for each app, find every ad (on any page) that links to that app."""
    started = time.time()
    names = [x.strip() for x in re.split(r"[,\n]", apps_text) if x.strip()]
    results, all_ads, errors = [], [], []
    async with Session(headless, debug, progress) as s:
        for name in names:
            try:
                r = await s.find_app_ads(name, country, status, max_ads, max_pages, langs)
            except ScrapeError as e:
                if "login" in str(e).lower():
                    raise
                errors.append(str(e))
                continue
            results.append({k: v for k, v in r.items() if k != "ads"} | {"ad_count": len(r["ads"])})
            all_ads.extend(r["ads"])
        folder = s.debug_folder
    return {"mode": "app", "query": apps_text, "apps": results, "errors": errors, "ads": all_ads,
            "ad_library_search_url": build_url(names[0] if names else "", country, status) if names else "",
            "total_reported": None, "seconds": round(time.time() - started, 1),
            "debug_folder": str(folder) if folder else None}


async def scrape_category(category, chart="topselling_free", top_n=10, country="IN", status="active",
                          max_ads=200, max_pages=10, headless=True, debug=False, progress=None,
                          langs=None, quick=False, session=None, should_stop=None, cache=None) -> dict:
    """Category mode: top apps of a Play Store category -> app ads of each.
    session: reuse an open browser (for multi-category runs). cache: {package: result} shared across
    categories so an app that is in two categories is only scanned once per run."""
    import random
    started = time.time()
    prog = progress or (lambda m: None)
    stop = should_stop or (lambda: False)
    results, all_ads, errors = [], [], []
    stopped = False
    own = session is None
    s = session or Session(headless, debug, progress)
    if own:
        await s.__aenter__()
    try:
        cat_name = PLAY_CATEGORIES.get(category, category)
        prog(f"{cat_name}: getting the top {top_n} apps from the Play Store…")
        ids, source = await s.top_chart(category, chart, top_n, country)
        if not ids:
            raise ScrapeError(f"Couldn't get the top apps for {cat_name} from the Play Store. Try again in a minute.")
        for rank, pkg in enumerate(ids, 1):
            if stop():
                stopped = True
                break
            if cache is not None and pkg in cache:
                r = cache[pkg]
            else:
                entry = f"https://play.google.com/store/apps/details?id={pkg}"
                inner = s.progress
                s.progress = lambda m, r=rank: inner(f"{cat_name} · app {r}/{len(ids)} · {m}")
                try:
                    r = await s.find_app_ads(entry, country, status, max_ads, max_pages, langs, quick)
                except ScrapeError as e:
                    if "login" in str(e).lower():
                        raise
                    errors.append(f"#{rank} {pkg}: {e}")
                    continue
                finally:
                    s.progress = inner
                if cache is not None:
                    cache[pkg] = r
                await asyncio.sleep(random.uniform(1.0, 3.0))  # be gentle with Facebook
            results.append({k: v for k, v in r.items() if k != "ads"} | {"ad_count": len(r["ads"]), "rank": rank})
            all_ads.extend(r["ads"])
        folder = s.debug_folder
    finally:
        if own:
            await s.__aexit__(None, None, None)
    return {"mode": "app", "category": category, "category_name": PLAY_CATEGORIES.get(category, category),
            "chart": chart, "chart_source": source, "query": f"{PLAY_CATEGORIES.get(category, category)} top {top_n}",
            "apps": results, "errors": errors, "ads": all_ads, "ad_library_search_url": "",
            "total_reported": None, "seconds": round(time.time() - started, 1), "stopped": stopped,
            "debug_folder": str(folder) if folder else None}


async def _dump_debug(page, html, bodies, tag):
    try:
        d = DEBUG_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-{tag}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "main.html").write_text(html or "", encoding="utf-8")
        for i, b in enumerate(bodies[:40]):
            (d / f"graphql_{i:02d}.txt").write_text(b, encoding="utf-8")
        await page.screenshot(path=str(d / "screenshot.png"), full_page=False)
        return d
    except Exception:
        return None

