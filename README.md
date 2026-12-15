# Ad Library Finder

Type an app name and get every ad in the Meta Ad Library that sends people to that app,
on any Facebook page: the page links, how many ads each one has, how long the ads have run,
and every ad's text, creative, landing page and Ad Library link. Results export to CSV.

It runs only on your Mac and is free. No Facebook login is used.

## First-time setup (once, about 5 minutes)

1. Install Python from https://www.python.org/downloads/ (click the big yellow
   download button and run the installer).
2. Download this repo: `git clone https://github.com/alnicotech/play_store.git` (or click
   **Code → Download ZIP** on GitHub and unzip it).
3. Open **Terminal** (press Cmd + Space, type "Terminal", press Enter) and paste:

   ```
   cd play_store && bash start.sh
   ```

   The first run installs everything and takes a few minutes. When it's ready, Chrome
   opens the tool at http://localhost:8000 by itself.

## Using it every day

Open Terminal and paste the same command:

```
cd play_store && bash start.sh
```

Keep the Terminal window open while you use the tool. Press **Ctrl + C** in Terminal to stop it.

## How to search

**App ads (find by app)** – the main mode. Only ads that link to the app's Play Store /
App Store page (or an app tracking link like `app.onelink.me`) are shown.
- Type one or more apps separated by commas. A Play Store link is the most accurate.
- The tool searches the Ad Library for the short app name (e.g. `ShareChat`), the split name
  (`Share Chat`), the package word (`sharechat`) and the app name written in each ticked Indian
  language: Hindi, Marathi, Gujarati, Kannada, Tamil, Telugu, Odia, Assamese, Bengali
  (Malayalam and Punjabi optional). E.g. `शेयर चैट`.
  Untick languages to make the search faster. Then it opens every page it found and checks all its ads.
- Add your own search words or page IDs after a `|`:
  `https://play.google.com/store/apps/details?id=in.mohalla.sharechat | शेयर चैट | 1234567890`
  (a page ID is in the "All its ads" link, after `view_all_page_id=`).
- Pages it finds are remembered (in `AdLibraryFinder-data/pages_memory.json`) and re-checked on
  every later search, so results get more complete over time.
- The app card shows which words were searched and how many app ads each found
  (e.g. `“ShareChat” 3/120` = 3 app ads among 120 ads checked).
- **Pages to scan per app**: 10 is a good default. Each page takes about 20–60 seconds.

**Category (top apps)** – find out who is doubling down on Meta ads in a Play Store category.
- Tick one category (e.g. only **Dating**) or many ("Select all", "All apps (no games)").
- **Top apps**: default 50 per category, from the Play Store chart you pick (Top free / grossing / paid).
- **Scan depth**: *Quick count* (default) does one fast search per app on its brand name, about
  15–30 seconds per app, so 50 apps take roughly 15–25 minutes per category. *Full* adds all
  languages and page scans (much slower).
- The scan runs in the background: you can close the tab, each category is saved as soon as it
  finishes, and **Stop** ends it after the current app. If you tick one category, its results open
  automatically when it's done, ranked by who's doubling down.
- The **Who's doubling down · all categories** table combines every scanned category. Filter to
  "Doubling down only", pick a category, sort, and click "See ads" for any app.
- **Refresh all categories** re-runs every scanned category with the same settings. Do this once a
  week: the "change since last check" and trend then show who is ramping up.
- Scanning all ~45 categories × 50 apps is about 8–10 hours; best run overnight. Facebook may ask
  for verification if you scan for very long; the tool stops and keeps what was finished.

**Keyword search** – every ad that mentions the words (the old mode).

Other options:
- **Ads**: active only, or active + inactive.
- **Show browser**: tick this to watch the Chrome window doing the search.

## Reading the results

- **App cards**: one per app with its ad and page count. Click a card to see only that app.
- **Pages tab**: every page promoting the app, its ad count, longest-running ad and links.
  "All its ads" opens that page's full list in the Ad Library.
- **Ads tab**: every ad. "Longest running first" puts the ads that have run for weeks at the
  top; those are usually the best performers.
- **Download CSV**: opens in Excel or Google Sheets.

## Limits

- The first step uses Meta's keyword search, so a page is only found if at least one of its ads
  mentions the app name. Pages whose ads never mention the name can be missed.
- Ads that use a custom website link (not the store or an attribution link like
  `app.onelink.me`) are not counted as app ads.

## Who's doubling down (Apps tab)

In App and Category mode the **Apps** table compares the apps:
- **Launched last 7d / 30d**: how many of each app's active ads started recently (works from
  the very first scan).
- **Change since last check**, **New / stopped** and a **Trend** line (after you Refresh).
- **Momentum** label: *Doubling down* (ads up 50%+ since the last check, or on a first check 10+
  ads with 30%+ launched in the last 7 days), *Growing*, *Steady*, *Pulling back* (down 30%+).
- Sort by "Who's doubling down", most launched last 7 days, biggest increase, or most ads.
Refresh the same category every week to build the trend.

## Downloading creatives

In the **Ads** tab, tick the box on each ad you want (or "Select all shown"), choose Videos
and/or Images, and click **Download selected**. You get one zip file with folders per app and
page, plus `ads.csv` with each ad's text, CTA, dates and links. Facebook's media links expire
after a few days, so for older saved searches click Refresh first.

## Saved searches and Refresh

Every search is saved automatically in the folder **AdLibraryFinder-data** in your home folder
(outside the tool folder, so updating the tool never deletes it). When you open the tool, your
last search loads straight away.

- **Saved searches** list: click a search to open its results instantly.
- **↻ Refresh**: runs the same search again. New ads get a green **NEW** badge (tick "New ads
  only" to see just those), and ads that stopped since the last check are in the **Stopped** tab.
- The list shows the "+new" and "stopped" counts for each saved search. ✕ deletes one.

## If something goes wrong

- **No ads found / error**: tick "Show browser" and search again to see what Facebook shows.
- If Facebook asks to log in or verify, wait 10–15 minutes and try again. Don't run hundreds of
  searches back to back.
- When a search finds nothing, the tool saves a `debug` folder inside `AdLibraryFinder-data`.
  If the tool stops working (Meta changes its site from time to time), send that folder or a
  screenshot of the error to get the code fixed.

## Play Pulse sync (team use)

`pulse_sync.py` scans Meta ads for the apps Play Pulse lists and uploads the counts to a private
Cloudflare Workers KV namespace; the Play Pulse page reads them into its "Meta ads" column. No scan data
is ever written inside this repo (everything lives in `~/AdLibraryFinder-data/pulse/`).

```
.venv/bin/python pulse_sync.py --country IN --packages com.a.b,com.c.d --no-upload   # local test
.venv/bin/python pulse_sync.py --country IN --dry-run                                # show the queue (Play charts)
bash scripts/pulse_sync.sh --country all --budget-min 120                            # real run (uses `npx wrangler login`)
```

- Targets: the Play Store top-free charts (top 15 per category in India, top 5 in the US) plus an optional
  private watchlist at `~/AdLibraryFinder-data/pulse/watchlist.json`.
- Scans the stalest apps first, at most once every 6 days each, and stops starting new apps when the
  time budget runs out. Progress is saved after every app, so a killed run resumes where it stopped.
- If Facebook asks for login/verification the run stops and keeps everything scanned so far.
- An export smaller than 90% of the last upload is not uploaded; the last good file stays.
- Exits quietly if the web app is running a search, or if another sync is running.
- Nightly schedule: see the comments in `launchd/com.alnico.adlib-pulse.plist`.

## Files

- `start.sh` – sets up and starts the tool
- `app.py` – the local web server
- `scraper.py` – opens the Ad Library and reads the ads
- `static/index.html` – the web page
- `adstats.py` – the momentum rules (shared)
- `pulse_sync.py`, `scripts/pulse_sync.sh`, `launchd/` – Play Pulse sync
