"""Weekly YouTube numbers for The Civil Side's Friday batch.

Runs in GitHub Actions (see .github/workflows/yt-stats.yml), standard library only.
Writes stats/<date>.json, stats/latest.json and stats/latest.md:
  1. own_shorts      - every Short of ours with Studio numbers and a HIT/NORMAL/FLOP verdict
  2. baseline        - medians of our last 20 Shorts that are 3+ days old
  3. competitors     - outlier Shorts (3x+ that channel's median) from tools/competitors.txt
  4. keyword_outliers- outlier Shorts for each search term in tools/keywords.txt

Secrets (env): YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import statistics
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"
OUT = ROOT / "stats"

DATA = "https://www.googleapis.com/youtube/v3/"
ANALYTICS = "https://youtubeanalytics.googleapis.com/v2/reports"
TOKEN_URL = "https://oauth2.googleapis.com/token"

SHORT_MAX_S = 180           # Shorts can run up to 3 minutes
REVIEW_AGE_DAYS = 3         # judge a video only after 3 days
BASELINE_N = 20             # median of our last 20 Shorts
OUTLIER_X = 3.0             # 3x a channel's median = outlier
OUTLIER_WINDOW_DAYS = 30    # competitor outliers posted in the last 30 days
KEYWORD_WINDOW_DAYS = 90
MIN_LIKE_RATE = 0.03        # skip re-upload farms (likes/views)

NOW = dt.datetime.now(dt.timezone.utc)
UNITS = {"data": 0, "search": 0}


# ---------- HTTP ----------
class ApiError(RuntimeError):
    def __init__(self, status: int, body: str, url: str):
        super().__init__(f"HTTP {status} from {url.split('?')[0]}: {body[:400]}")
        self.status = status
        self.body = body


def _request(url: str, data: bytes | None = None, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise ApiError(e.code, e.read().decode(errors="replace"), url) from None


def access_token() -> str:
    env = {k: os.environ.get(k, "").strip() for k in ("YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN")}
    missing = [k for k, v in env.items() if not v]
    if missing:
        sys.exit(f"Missing secrets: {', '.join(missing)} (GitHub > Settings > Secrets and variables > Actions)")
    body = urllib.parse.urlencode({
        "client_id": env["YT_CLIENT_ID"],
        "client_secret": env["YT_CLIENT_SECRET"],
        "refresh_token": env["YT_REFRESH_TOKEN"],
        "grant_type": "refresh_token",
    }).encode()
    try:
        return _request(TOKEN_URL, body, {"Content-Type": "application/x-www-form-urlencoded"})["access_token"]
    except ApiError as e:
        if "invalid_grant" in e.body:
            sys.exit("invalid_grant: the refresh token expired or was revoked. If the Google app is still in "
                     "'Testing', publish it (Google Auth Platform > Audience), run tools/yt_auth.py again "
                     "and replace the YT_REFRESH_TOKEN secret.")
        raise


class YT:
    def __init__(self, token: str):
        self.h = {"Authorization": f"Bearer {token}"}

    def data(self, endpoint: str, **params) -> dict:
        UNITS["search" if endpoint == "search" else "data"] += 1
        return _request(DATA + endpoint + "?" + urllib.parse.urlencode(params), headers=self.h)

    def analytics(self, **params) -> dict:
        return _request(ANALYTICS + "?" + urllib.parse.urlencode(params), headers=self.h)


# ---------- helpers ----------
def iso_seconds(d: str) -> int:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d or "")
    if not m:
        return 0
    days, h, mi, s = (int(x or 0) for x in m.groups())
    return days * 86400 + h * 3600 + mi * 60 + s


def parse_time(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def age_days(published: str) -> float:
    return (NOW - parse_time(published)).total_seconds() / 86400


def median(xs: list[float]) -> float | None:
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def chunks(xs: list, n: int = 50):
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def read_list(name: str) -> list[str]:
    p = TOOLS / name
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def video_details(yt: YT, ids: list[str]) -> dict[str, dict]:
    out = {}
    for batch in chunks(ids):
        res = yt.data("videos", part="snippet,contentDetails,statistics", id=",".join(batch), maxResults=50)
        for v in res.get("items", []):
            st = v.get("statistics", {})
            out[v["id"]] = {
                "id": v["id"],
                "title": v["snippet"]["title"],
                "channelId": v["snippet"]["channelId"],
                "channel": v["snippet"]["channelTitle"],
                "published": v["snippet"]["publishedAt"],
                "seconds": iso_seconds(v["contentDetails"].get("duration", "")),
                "views": int(st["viewCount"]) if "viewCount" in st else None,
                "likes": int(st["likeCount"]) if "likeCount" in st else None,
                "comments": int(st["commentCount"]) if "commentCount" in st else None,
                "url": f"https://www.youtube.com/shorts/{v['id']}",
            }
    return out


def recent_uploads(yt: YT, uploads_playlist: str, n: int = 50) -> list[str]:
    ids, token = [], None
    while len(ids) < n:
        params = {"part": "contentDetails", "playlistId": uploads_playlist, "maxResults": 50}
        if token:
            params["pageToken"] = token
        try:
            res = yt.data("playlistItems", **params)
        except ApiError as e:
            if e.status == 404:
                return ids
            raise
        ids += [i["contentDetails"]["videoId"] for i in res.get("items", [])]
        token = res.get("nextPageToken")
        if not token:
            break
    return ids[:n]


# ---------- 1 + 2: our own Shorts ----------
def own_shorts(yt: YT) -> tuple[dict, list[dict], dict]:
    me = yt.data("channels", part="snippet,contentDetails,statistics", mine="true")["items"][0]
    channel = {"id": me["id"], "title": me["snippet"]["title"],
               "subscribers": int(me["statistics"].get("subscriberCount", 0))}
    uploads = me["contentDetails"]["relatedPlaylists"]["uploads"]
    details = video_details(yt, recent_uploads(yt, uploads, 100))

    metrics = "engagedViews,views,averageViewPercentage,averageViewDuration,likes,comments,shares,subscribersGained"
    oldest = min((parse_time(v["published"]) for v in details.values()), default=NOW - dt.timedelta(days=365))
    base = {"ids": "channel==MINE", "startDate": oldest.date().isoformat(), "endDate": NOW.date().isoformat(),
            "metrics": metrics, "dimensions": "video", "sort": "-views", "maxResults": 200}
    shorts_filter_used = True
    try:
        rep = yt.analytics(filters="creatorContentType==SHORTS", **base)
    except ApiError as e:
        if e.status != 400:
            raise
        shorts_filter_used = False       # fall back to telling Shorts apart by length
        rep = yt.analytics(**base)
    cols = [c["name"] for c in rep.get("columnHeaders", [])]
    studio = {row[0]: dict(zip(cols, row)) for row in rep.get("rows", []) or []}

    rows = []
    for vid, d in details.items():
        # With the Shorts filter, Studio lists every Short that had views; a Short with none yet still
        # counts by length. Without the filter, Studio lists everything, so length decides.
        is_short = (vid in studio or d["seconds"] <= SHORT_MAX_S) if shorts_filter_used else d["seconds"] <= SHORT_MAX_S
        if not is_short:
            continue
        s = studio.get(vid, {})
        engaged = s.get("engagedViews")
        shares = s.get("shares")
        rows.append({
            **d,
            "age_days": round(age_days(d["published"]), 1),
            "engagedViews": engaged,
            "studioViews": s.get("views"),
            "avgViewedPct": round(s["averageViewPercentage"], 1) if s.get("averageViewPercentage") is not None else None,
            "avgViewSeconds": s.get("averageViewDuration"),
            "shares": shares,
            "subsGained": s.get("subscribersGained"),
            "sharesPer1k": round(1000 * shares / engaged, 2) if engaged and shares is not None else None,
        })
    rows.sort(key=lambda r: r["published"], reverse=True)

    judged = [r for r in rows if r["age_days"] >= REVIEW_AGE_DAYS and r["engagedViews"] is not None][:BASELINE_N]
    baseline = {
        "shorts_in_baseline": len(judged),
        "median_engagedViews": median([r["engagedViews"] for r in judged]),
        "median_avgViewedPct": median([r["avgViewedPct"] for r in judged]),
        "median_sharesPer1k": median([r["sharesPer1k"] for r in judged]),
        "shorts_filter_used": shorts_filter_used,
        "note": "Studio numbers lag about 2 days; views counted from the first frame since 27 Aug 2026, so judge on engagedViews.",
    }
    for r in rows:
        r["verdict"] = verdict(r, baseline)
    return channel, rows, baseline


def verdict(r: dict, b: dict) -> str:
    if r["age_days"] < REVIEW_AGE_DAYS or r["engagedViews"] is None:
        return "TOO NEW"
    me, mp, ms = b["median_engagedViews"], b["median_avgViewedPct"], b["median_sharesPer1k"]
    if not me:
        return "NO BASELINE"
    tentative = me < 100
    ev, pct, sh = r["engagedViews"], r["avgViewedPct"], r["sharesPer1k"]
    # The shares route needs real reach too: 3 shares on 20 views is noise, not a hit.
    hit = (ev >= 1.5 * me and (mp is None or (pct is not None and pct >= mp))) or \
          (ms and sh is not None and sh >= 2 * ms and ev >= 0.5 * me)
    low_views = ev <= 0.5 * me
    low_watch = mp is not None and pct is not None and pct <= mp - 10
    flop = (low_views and low_watch) if tentative else (low_views or low_watch)
    v = "HIT" if hit else "FLOP" if flop else "NORMAL"
    return v + (" (tentative)" if tentative else "")


# ---------- 3 + 4: outliers ----------
def channel_profiles(yt: YT, channel_ids: list[str]) -> dict[str, dict]:
    """Median views of each channel's Shorts that are 3+ days old, from its last 50 uploads."""
    meta = {}
    for batch in chunks(channel_ids):
        res = yt.data("channels", part="snippet,contentDetails,statistics", id=",".join(batch), maxResults=50)
        for c in res.get("items", []):
            meta[c["id"]] = c
    profiles = {}
    for cid, c in meta.items():
        vids = video_details(yt, recent_uploads(yt, c["contentDetails"]["relatedPlaylists"]["uploads"], 50))
        shorts = [v for v in vids.values() if 0 < v["seconds"] <= SHORT_MAX_S and v["views"] is not None]
        settled = [v["views"] for v in shorts if age_days(v["published"]) >= REVIEW_AGE_DAYS]
        profiles[cid] = {"title": c["snippet"]["title"], "handle": c["snippet"].get("customUrl"),
                         "subscribers": int(c["statistics"].get("subscriberCount", 0)),
                         "median_short_views": median(settled), "shorts": shorts}
    return profiles


def outlier_row(v: dict, med: float | None) -> dict | None:
    if not med or v["views"] is None or v["views"] < OUTLIER_X * med:
        return None
    if v["likes"] is not None and v["views"] and v["likes"] / v["views"] < MIN_LIKE_RATE:
        return None
    return {"channel": v["channel"], "title": v["title"], "url": v["url"], "views": v["views"],
            "breakout": round(v["views"] / med, 1), "published": v["published"][:10], "seconds": v["seconds"]}


def resolve_competitors(yt: YT, entries: list[str]) -> tuple[list[str], list[str]]:
    ids, unresolved = [], []
    for e in entries:
        if e.startswith("UC") and len(e) == 24:
            ids.append(e)
            continue
        handle = e if e.startswith("@") else "@" + e
        res = yt.data("channels", part="id", forHandle=handle)
        if res.get("items"):
            ids.append(res["items"][0]["id"])
        else:
            unresolved.append(e)
    return ids, unresolved


def competitor_outliers(yt: YT) -> dict:
    entries = read_list("competitors.txt")
    if not entries:
        return {"channels": [], "outliers": [], "note": "tools/competitors.txt is empty"}
    ids, unresolved = resolve_competitors(yt, entries)
    profiles = channel_profiles(yt, ids)
    outliers, channels = [], []
    for cid, p in profiles.items():
        channels.append({"id": cid, "title": p["title"], "handle": p["handle"], "subscribers": p["subscribers"],
                         "median_short_views": p["median_short_views"], "shorts_seen": len(p["shorts"])})
        for v in p["shorts"]:
            a = age_days(v["published"])
            if 2 <= a <= OUTLIER_WINDOW_DAYS:
                row = outlier_row(v, p["median_short_views"])
                if row:
                    outliers.append(row)
    outliers.sort(key=lambda r: r["breakout"], reverse=True)
    return {"channels": channels, "outliers": outliers, "unresolved": unresolved}


def keyword_outliers(yt: YT, own_channel: str, max_channels: int = 15) -> list[dict]:
    after = (NOW - dt.timedelta(days=KEYWORD_WINDOW_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    results = []
    for kw in read_list("keywords.txt"):
        res = yt.data("search", part="snippet", q=kw, type="video", videoDuration="short", order="viewCount",
                      publishedAfter=after, relevanceLanguage="en", maxResults=25)
        ids = [i["id"]["videoId"] for i in res.get("items", [])]
        vids = [v for v in video_details(yt, ids).values()
                if 0 < v["seconds"] <= SHORT_MAX_S and v["channelId"] != own_channel]
        vids.sort(key=lambda v: v["views"] or 0, reverse=True)
        chans = list(dict.fromkeys(v["channelId"] for v in vids))[:max_channels]
        profiles = channel_profiles(yt, chans)
        rows = []
        for v in vids:
            p = profiles.get(v["channelId"])
            row = outlier_row(v, p["median_short_views"] if p else None)
            if row:
                rows.append(row)
        rows.sort(key=lambda r: r["breakout"], reverse=True)
        results.append({"keyword": kw, "outliers": rows[:10]})
    return results


# ---------- output ----------
def fmt(x, nd=0):
    if x is None:
        return "–"
    return f"{x:,.{nd}f}" if isinstance(x, (int, float)) else str(x)


def write_markdown(out: dict) -> str:
    b = out["baseline"]
    L = [f"# YouTube stats · {out['generated'][:16].replace('T', ' ')} UTC", "",
         f"Channel: {out['channel']['title']} · {out['channel']['subscribers']} subscribers", "",
         "## Baseline (last 20 Shorts, 3+ days old)", "",
         f"- Shorts in baseline: {b['shorts_in_baseline']}",
         f"- Median engaged views: {fmt(b['median_engagedViews'])}",
         f"- Median avg % viewed: {fmt(b['median_avgViewedPct'], 1)}",
         f"- Median shares per 1k engaged views: {fmt(b['median_sharesPer1k'], 2)}", "",
         "## Our Shorts (newest first)", "",
         "| Posted | Title | Engaged views | Avg % viewed | Shares | Subs | Verdict |",
         "|---|---|---|---|---|---|---|"]
    for r in out["own_shorts"][:30]:
        L.append(f"| {r['published'][:10]} | [{r['title']}]({r['url']}) | {fmt(r['engagedViews'])} | "
                 f"{fmt(r['avgViewedPct'], 1)} | {fmt(r['shares'])} | {fmt(r['subsGained'])} | {r['verdict']} |")
    L += ["", "## Competitor outliers (last 30 days, 3x+ channel median)", ""]
    comp = out["competitors"]
    if comp.get("note"):
        L.append(f"_{comp['note']}_")
    if comp.get("unresolved"):
        L.append(f"_Couldn't find: {', '.join(comp['unresolved'])}_")
    L += ["| Breakout | Views | Channel | Title | Posted |", "|---|---|---|---|---|"]
    for r in comp["outliers"][:20]:
        L.append(f"| {r['breakout']}x | {fmt(r['views'])} | {r['channel']} | [{r['title']}]({r['url']}) | {r['published']} |")
    for k in out["keyword_outliers"]:
        L += ["", f"## Keyword outliers: \"{k['keyword']}\" (last 90 days)", "",
              "| Breakout | Views | Channel | Title |", "|---|---|---|---|"]
        for r in k["outliers"]:
            L.append(f"| {r['breakout']}x | {fmt(r['views'])} | {r['channel']} | [{r['title']}]({r['url']}) |")
    L += ["", f"_Quota used: about {out['quota']['data_units']} of 10,000 Data API units "
              f"and {out['quota']['search_calls']} search calls._"]
    return "\n".join(L) + "\n"


def main() -> None:
    yt = YT(access_token())
    channel, rows, baseline = own_shorts(yt)
    comps = competitor_outliers(yt)
    kws = keyword_outliers(yt, channel["id"])
    out = {"generated": NOW.isoformat(timespec="seconds"), "channel": channel, "baseline": baseline,
           "own_shorts": rows, "competitors": comps, "keyword_outliers": kws,
           "quota": {"data_units": UNITS["data"], "search_calls": UNITS["search"]}}
    OUT.mkdir(exist_ok=True)
    js = json.dumps(out, indent=1, ensure_ascii=False)
    (OUT / f"{NOW.date().isoformat()}.json").write_text(js, encoding="utf-8")
    (OUT / "latest.json").write_text(js, encoding="utf-8")
    (OUT / "latest.md").write_text(write_markdown(out), encoding="utf-8")
    print(f"OK: {len(rows)} Shorts, {len(comps['outliers'])} competitor outliers, "
          f"{sum(len(k['outliers']) for k in kws)} keyword outliers; quota {UNITS}")


if __name__ == "__main__":
    main()
