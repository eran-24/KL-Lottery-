#!/usr/bin/env python3
"""KL Lottery data pipeline.

1. Downloads Kerala lottery results (Onmanorama result pages, following the
   "result yesterday" links backwards) into data/results.json.
2. Analyses the history and writes data/app.json (what the app downloads):
   last-30-day results, next draws, and 100 ranked tickets per lottery.

Run:  python scripts/update.py            (fetch + analyse)
      python scripts/update.py --offline  (analyse only)
Env:  BACKFILL_DAYS  how far back to crawl (default 14; use 365 for a year)
"""
import argparse, datetime as dt, hashlib, json, math, os, random, re, sys, time
from collections import Counter
from pathlib import Path
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
RESULTS = DATA / "results.json"
APP = DATA / "app.json"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

LOT = {
    "BT": dict(name="Bhagyathara",    wd=0, prefix="B", anchor=(84,  "2026-12-14")),
    "SS": dict(name="Sthree Sakthi",  wd=1, prefix="S", anchor=(550, "2026-12-15")),
    "DL": dict(name="Dhanalekshmi",   wd=2, prefix="D", anchor=(82,  "2026-12-16")),
    "KN": dict(name="Karunya Plus",   wd=3, prefix="P", anchor=(654, "2026-12-17")),
    "SK": dict(name="Suvarna Keralam",wd=4, prefix="R", anchor=(82,  "2026-12-18")),
    "KR": dict(name="Karunya",        wd=5, prefix="K", anchor=(780, "2026-12-19")),
    "SM": dict(name="Samrudhi",       wd=6, prefix="M", anchor=(85,  "2026-12-13")),
}
PRIZES = {4: 5000, 5: 2000, 6: 1000, 7: 500, 8: 200, 9: 100}
LETTERS = "ABCDEFGHJKLMNOPRSTUVWXYZ"          # I and Q are not used
TOPIC = "https://www.onmanorama.com/topic/general-topics/78/kerala-lottery-results.html"
BASE = "https://www.onmanorama.com"
RESULT_HREF = re.compile(r"/20\d\d/\d\d/\d\d/[a-z0-9\-]*lottery-results-kerala[a-z0-9\-]*\.html")
UA = {"User-Agent": "KLLotteryApp/2.0 (personal hobby project)"}


# ----------------------------------------------------------------- storage
def load_db():
    if RESULTS.exists():
        return json.loads(RESULTS.read_text(encoding="utf-8"))
    return {"draws": []}

def save_db(db):
    db["draws"].sort(key=lambda d: (d["date"], d["code"]))
    DATA.mkdir(exist_ok=True)
    RESULTS.write_text(json.dumps(db, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")


# ----------------------------------------------------------------- scraping
def fetch(url, tries=3):
    import requests
    for i in range(tries):
        try:
            r = requests.get(url, headers=UA, timeout=30)
            if r.status_code == 200:
                return r.text
            if r.status_code == 404:
                return None
        except Exception as e:
            print("  fetch error", e, file=sys.stderr)
        time.sleep(2 * (i + 1))
    return None

AMT = r"((?:₹|Rs\.?)\s*[\d.,]+\s*(?:cr(?:ore)?|lakhs?)?)"

def parse_page(html, url):
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    og = soup.find("meta", attrs={"property": "og:title"})
    title = (og.get("content") if og else None) or (soup.title.string if soup.title else "") or ""
    m = re.search(r"\b(BT|SS|DL|KN|SK|KR|SM)\s*-?\s*(\d{1,4})\b", title)
    if not m:
        return None
    code, no = m.group(1), int(m.group(2))
    dm = re.search(r"(\d{2})/(\d{2})/(\d{4})", title)
    if dm:
        date = f"{dm.group(3)}-{dm.group(2)}-{dm.group(1)}"
    else:
        um = re.search(r"/(20\d\d)/(\d\d)/(\d\d)/", url)
        if not um:
            return None
        date = "-".join(um.groups())

    prev = None
    for a in soup.find_all("a", href=True):
        if RESULT_HREF.search(a["href"]) and re.search(r"result\s+\d{1,2}[./]\d{1,2}[./]\d{2,4}", a.get_text(" "), re.I):
            prev = urljoin(BASE, a["href"])
            break

    text = re.sub(r"\s+", " ", soup.get_text(" "))
    rec = {"id": f"{code}-{no}", "code": code, "no": no, "date": date, "url": url, "prev": prev, "ends": {}, "amt": {}}
    for key, label in (("first", "First"), ("second", "Second"), ("third", "Third")):
        mm = re.search(r"(?i:%s)\s+prize\s*:?\s*%s\s*[–—\-]?\s*([A-Z]{2})\s?(\d{6})" % (label, AMT), text)
        if mm:
            rec[key] = f"{mm.group(2)} {mm.group(3)}"
            rec["amt"][key] = mm.group(1).strip()
    for tier, label in ((4, "Fourth"), (5, "Fifth"), (6, "Sixth"), (7, "Seventh"), (8, "Eighth"), (9, "Ninth")):
        mm = re.search(r"(?i:%s)\s+prize\s*:?\s*(?:₹|Rs\.?)?\s*[\d,]+\s*[–—\-]?\s*(\d{4}(?:\s*,\s*\d{4})*)" % label, text)
        if mm:
            rec["ends"][str(tier)] = re.findall(r"\d{4}", mm.group(1))
    rec["partial"] = not ("first" in rec and len(rec["ends"].get("9", [])) >= 40)
    return rec

def crawl(db, starts, min_date):
    by_url = {d.get("url"): d for d in db["draws"] if d.get("url")}
    by_id = {d["id"]: d for d in db["draws"]}
    queue, seen, fetched = list(starts), set(), 0
    while queue:
        url = queue.pop(0)
        if not url or url in seen:
            continue
        seen.add(url)
        rec = by_url.get(url)
        if rec and not rec.get("partial") and rec.get("prev"):
            nxt, date = rec["prev"], rec["date"]
        else:
            html = fetch(url)
            time.sleep(1.2)
            if not html:
                continue
            new = parse_page(html, url)
            if not new:
                print("  could not parse", url, file=sys.stderr)
                continue
            fetched += 1
            old = by_id.get(new["id"])
            if old:
                db["draws"].remove(old)
            db["draws"].append(new)
            by_id[new["id"]] = new
            by_url[url] = new
            nxt, date = new["prev"], new["date"]
            print(f"  + {new['id']} {new['date']} partial={new['partial']}")
        if nxt and date >= min_date:
            queue.append(nxt)
    return fetched

def discover():
    html = fetch(TOPIC)
    if not html:
        return []
    return list(dict.fromkeys(urljoin(BASE, h) for h in re.findall(r'href="([^"]+)"', html) if RESULT_HREF.search(h)))[:30]


# ----------------------------------------------------------------- analysis
def history_counts(draws):
    c = {k: Counter() for k in (1, 2, 3, 4)}
    for d in draws:
        for tier, nums in d.get("ends", {}).items():
            w = math.log(PRIZES[int(tier)])
            for n in nums:
                for k in c:
                    c[k][n[-k:]] += w
        for key, amount in (("first", 1e7), ("second", 3e6), ("third", 5e5)):
            if d.get(key):
                n = d[key].split()[-1]
                for k in c:
                    c[k][n[-k:]] += math.log(amount)
    return c

def build_lottery(code, draws, now):
    info = LOT[code]
    mine = [d for d in draws if d["code"] == code and d.get("ends", {}).get("9")]
    pool = mine if len(mine) >= 8 else [d for d in draws if d.get("ends", {}).get("9")]
    c = history_counts(pool)
    tot = {k: sum(c[k].values()) or 1 for k in c}
    avg = {k: tot[k] / (10 ** k) for k in c}

    def score(n):
        return (0.45 * c[4][n[-4:]] / avg[4] + 0.30 * c[3][n[-3:]] / avg[3] + 0.25 * c[2][n[-2:]] / avg[2])

    # next draw
    allmine = sorted([d for d in draws if d["code"] == code], key=lambda d: d["date"])
    if allmine:
        no = allmine[-1]["no"] + 1
        date = dt.date.fromisoformat(allmine[-1]["date"]) + dt.timedelta(days=7)
    else:
        no, ds = info["anchor"]
        date = dt.date.fromisoformat(ds)
    today = now.astimezone(IST).date()
    while date < today:
        date += dt.timedelta(days=7)
        no += 1

    seed = int(hashlib.sha256(f"{code}|{no}|{today}".encode()).hexdigest()[:12], 16)
    rng = random.Random(seed)

    series_c = Counter()
    for d in allmine:
        for k in ("first", "second", "third"):
            if d.get(k):
                series_c[d[k][1]] += 1
    letters = [L for L in LETTERS]
    weights = [1 + series_c[L] for L in letters]

    cands = {}
    while len(cands) < 6000:
        n = "".join(rng.choice("0123456789") for _ in range(6))
        if len(set(n)) >= 4:
            cands[n] = score(n)
    ranked = sorted(cands.items(), key=lambda kv: (-kv[1], kv[0]))
    picks, used3, used2, used_series = [], set(), Counter(), Counter()
    for n, s in ranked:
        if n[-3:] in used3 or used2[n[-2:]] >= 3:
            continue
        for _ in range(20):
            L = rng.choices(letters, weights)[0]
            if used_series[L] < 8:
                break
        used_series[L] += 1
        used3.add(n[-3:]); used2[n[-2:]] += 1
        picks.append(f"{info['prefix']}{L} {n}")
        if len(picks) == 100:
            break

    digits = Counter()
    for d in pool:
        for nums in d.get("ends", {}).values():
            for n in nums:
                digits.update(n)
    tot_d = sum(digits.values()) or 1
    dig = sorted(((k, round(100 * v / tot_d, 1)) for k, v in digits.items()), key=lambda kv: -kv[1])
    hot2 = [[k, round(v, 1)] for k, v in c[2].most_common(8)]
    hot3 = [[k, round(v, 1)] for k, v in c[3].most_common(8)]
    dates = sorted(d["date"] for d in pool) or ["-"]
    return {
        "code": code, "name": info["name"], "weekday": info["wd"], "prefix": info["prefix"],
        "next": {"no": no, "date": date.isoformat()},
        "stats": {"draws_used": len(pool), "from": dates[0], "to": dates[-1],
                  "pooled": pool is not mine, "hot2": hot2, "hot3": hot3,
                  "hot_digits": dig[:3], "cold_digits": dig[-3:]},
        "picks": picks,
    }


# ----------------------------------------------------------------- Power Ball (USA)
PB_URL = "https://data.ny.gov/resource/d6yy-54nr.json"   # official open data feed
try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:                                          # pragma: no cover
    ET = dt.timezone(dt.timedelta(hours=-5))

def fetch_pb(db, now):
    import requests
    start = (now.date() - dt.timedelta(days=400)).isoformat()
    try:
        r = requests.get(PB_URL, headers=UA, timeout=40, params={
            "$where": f"draw_date>'{start}T00:00:00'", "$order": "draw_date DESC", "$limit": "1000"})
        r.raise_for_status()
        rows = r.json()
    except Exception as e:
        print("  powerball fetch failed:", e, file=sys.stderr)
        return 0
    out = []
    for row in rows:
        nums = re.findall(r"\d+", str(row.get("winning_numbers", "")))
        if len(nums) < 6 or not row.get("draw_date"):
            continue
        out.append({"date": row["draw_date"][:10], "w": sorted(int(x) for x in nums[:5]),
                    "p": int(nums[5]), "m": row.get("multiplier")})
    if out:
        db["pb"] = out
    print(f"  powerball draws: {len(out)}")
    return len(out)

def build_pb(db, now):
    draws = sorted(db.get("pb", []), key=lambda d: d["date"])
    now_et = now.astimezone(ET)
    d = now_et.date()
    while True:
        if d.weekday() in (0, 2, 5):                       # Mon, Wed, Sat
            at = dt.datetime.combine(d, dt.time(22, 59), ET)
            if at + dt.timedelta(minutes=45) > now_et:
                break
        d += dt.timedelta(days=1)
    nxt = {"date": d.isoformat(), "at": at.astimezone(dt.timezone.utc).isoformat(timespec="minutes")}

    cw, cp = Counter(), Counter()
    for dr in draws:
        cw.update(dr["w"]); cp[dr["p"]] += 1
    nd = len(draws)
    avg_w = (5 * nd / 69) or 1
    avg_p = (nd / 26) or 1
    wts = [1 + cw[i] / avg_w for i in range(1, 70)]
    pwts = [1 + cp[i] / avg_p for i in range(1, 27)]
    rng = random.Random(int(hashlib.sha256(f"PB|{d}".encode()).hexdigest()[:12], 16))

    cands = []
    for _ in range(4000):
        nums = set()
        while len(nums) < 5:
            nums.add(rng.choices(range(1, 70), wts)[0])
        w = sorted(nums)
        if not 110 <= sum(w) <= 230 or len({n % 2 for n in w}) < 2:
            continue
        p = rng.choices(range(1, 27), pwts)[0]
        score = sum(cw[n] / avg_w for n in w) + cp[p] / avg_p
        cands.append((score, w, p))
    cands.sort(key=lambda x: (-x[0], x[1], x[2]))
    picks = []
    for _, w, p in cands:
        if all(len(set(w) & set(q["w"])) <= 2 for q in picks):
            picks.append({"w": w, "p": p})
        if len(picks) == 10:
            break

    cutoff = (now_et.date() - dt.timedelta(days=31)).isoformat()
    results = [x for x in sorted(draws, key=lambda x: x["date"], reverse=True) if x["date"] >= cutoff]
    return {
        "next": nxt, "picks": picks, "results": results,
        "stats": {"draws_used": nd, "from": draws[0]["date"] if draws else "-", "to": draws[-1]["date"] if draws else "-",
                  "hot_w": [[n, c] for n, c in cw.most_common(8)],
                  "cold_w": [[n, cw[n]] for n in sorted(range(1, 70), key=lambda i: (cw[i], i))[:8]] if nd else [],
                  "hot_p": [[n, c] for n, c in cp.most_common(5)]},
    }

def build_app(db, now):
    draws = db["draws"]
    cutoff = (now.astimezone(IST).date() - dt.timedelta(days=31)).isoformat()
    recent = sorted([d for d in draws if d["date"] >= cutoff], key=lambda d: (d["date"], d["code"]), reverse=True)
    keep = ("id", "code", "no", "date", "first", "second", "third", "amt", "ends", "partial")
    results = [{k: d[k] for k in keep if k in d} for d in recent]
    return {
        "updated": now.astimezone(IST).isoformat(timespec="minutes"),
        "draws_in_history": len(draws),
        "lotteries": [build_lottery(code, draws, now) for code in LOT],
        "pb": build_pb(db, now),
        "results": results,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args()
    now = dt.datetime.now(dt.timezone.utc)
    db = load_db()
    if not args.offline:
        days = int(os.environ.get("BACKFILL_DAYS", "14") or 14)
        min_date = (now.astimezone(IST).date() - dt.timedelta(days=days)).isoformat()
        starts = discover()
        if not starts:
            # fall back to the newest page we already know
            known = sorted(db["draws"], key=lambda d: d["date"])
            starts = [d["url"] for d in known[-7:] if d.get("url")]
        print(f"Crawling from {len(starts)} start page(s), back to {min_date}")
        n = crawl(db, starts, min_date)
        print(f"Fetched {n} page(s)")
        fetch_pb(db, now)
        # keep roughly 400 days
        keep_from = (now.astimezone(IST).date() - dt.timedelta(days=400)).isoformat()
        db["draws"] = [d for d in db["draws"] if d["date"] >= keep_from]
        save_db(db)
    app = build_app(db, now)
    APP.write_text(json.dumps(app, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    print("Wrote", APP, f"({APP.stat().st_size // 1024} KB) from {len(db['draws'])} draws")


if __name__ == "__main__":
    main()
