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


# ----------------------------------------------------------------- analysis (v2)
# Pipeline: previous-day + 7-day results (recency weighted) on top of a one-year baseline
# -> several statistical models (suffix frequency, digit position, digit sum, digit pairs,
# odd/even pattern) -> combined z-score -> 100 diverse tickets.
# Every pick set is also re-played on past draws ("method check") so the app can show
# how the method really performs against chance.
WINDOW_DAYS = 7
RECENCY = 0.75                      # per-day decay inside the 7-day window (yesterday = 1.0)
TIER_TXT = {4: "4th ₹5,000", 5: "5th ₹2,000", 6: "6th ₹1,000", 7: "7th ₹500", 8: "8th ₹200", 9: "9th ₹100"}
SUFFIX_W = {4: 0.40, 3: 0.30, 2: 0.20, 1: 0.10}
COMP_W = {"suffix": 0.35, "pos": 0.20, "sum": 0.15, "pair": 0.15, "pattern": 0.15}

_UNI_SUM = Counter(sum(map(int, f"{i:04d}")) for i in range(10000))   # sum distribution of 4 random digits

def d_date(d):
    return dt.date.fromisoformat(d["date"])

def build_model(draws, as_of, max_age=400):
    """Weighted tables from draws strictly before `as_of` (age 1 = the day before)."""
    cnt = {k: Counter() for k in (1, 2, 3, 4)}
    pos = [Counter() for _ in range(4)]
    sums, pairs, pats = Counter(), Counter(), Counter()
    used, week = 0, 0
    for d in draws:
        age = (as_of - d_date(d)).days
        if age < 1 or age > max_age:
            continue
        used += 1
        week += age <= WINDOW_DAYS
        f = 0.4 + 0.6 * (RECENCY ** (age - 1) if age <= WINDOW_DAYS else 0.0)
        items = []
        for key, amount in (("first", 1e7), ("second", 3e6), ("third", 5e5)):
            if d.get(key):
                items.append((d[key].split()[-1], math.log(amount)))
        for t, nums in d.get("ends", {}).items():
            w = math.log(PRIZES[int(t)])
            items.extend((n, w) for n in nums)
        for n, w in items:
            w *= f
            for k in (1, 2, 3, 4):
                cnt[k][n[-k:]] += w
            e = n[-4:]
            for j, ch in enumerate(e):
                pos[j][ch] += w
            sums[sum(map(int, e))] += w
            for j in range(3):
                pairs[e[j:j + 2]] += w
            pats["".join("E" if int(c) % 2 == 0 else "O" for c in e)] += w
    return {"cnt": cnt, "pos": pos, "sums": sums, "pairs": pairs, "pats": pats, "used": used, "week": week}

def make_scorer(m):
    cnt, pos, sums, pairs, pats = m["cnt"], m["pos"], m["sums"], m["pairs"], m["pats"]
    avg = {k: (sum(cnt[k].values()) or 1) / (10 ** k) for k in cnt}
    ptot = [(sum(p.values()) or 1) for p in pos]
    stot, btot, ttot = (sum(sums.values()) or 1), (sum(pairs.values()) or 1), (sum(pats.values()) or 1)
    def lr(c, e):                       # smoothed log ratio observed/expected
        return math.log((c + 0.5 * e) / (1.5 * e))
    def comps(n):
        e = n[-4:]
        suffix = sum(w * lr(cnt[k].get(n[-k:], 0), avg[k]) for k, w in SUFFIX_W.items())
        p = sum(lr(pos[j].get(ch, 0), ptot[j] / 10) for j, ch in enumerate(e))
        sm = sum(map(int, e))
        s = lr(sums.get(sm, 0), stot * _UNI_SUM[sm] / 10000)
        pr = sum(lr(pairs.get(e[j:j + 2], 0), btot / 100) for j in range(3))
        pt = lr(pats.get("".join("E" if int(c) % 2 == 0 else "O" for c in e), 0), ttot / 16)
        return {"suffix": suffix, "pos": p, "sum": s, "pair": pr, "pattern": pt}
    return comps

def gen_picks(m, prefix, seed, letters_w, count=100, pool=6000):
    rng = random.Random(int(hashlib.sha256(seed.encode()).hexdigest()[:12], 16))
    comps = make_scorer(m)
    cands = {}
    while len(cands) < pool:
        n = "".join(rng.choice("0123456789") for _ in range(6))
        if len(set(n)) >= 4:
            cands[n] = comps(n)
    names = list(COMP_W)
    stats = {}
    for c in names:
        vals = [v[c] for v in cands.values()]
        mu = sum(vals) / len(vals)
        sd = (sum((x - mu) ** 2 for x in vals) / len(vals)) ** 0.5 or 1.0
        stats[c] = (mu, sd)
    scored = {n: sum(COMP_W[c] * (v[c] - stats[c][0]) / stats[c][1] for c in names) for n, v in cands.items()}
    ranked = sorted(scored.items(), key=lambda kv: (-kv[1], kv[0]))
    letters = list(LETTERS)
    weights = [1 + letters_w.get(L, 0) for L in letters]
    picks, used3, used2, used_s = [], set(), Counter(), Counter()
    for n, _ in ranked:
        if n[-3:] in used3 or used2[n[-2:]] >= 3:
            continue
        for _ in range(20):
            L = rng.choices(letters, weights)[0]
            if used_s[L] < 8:
                break
        used_s[L] += 1; used3.add(n[-3:]); used2[n[-2:]] += 1
        picks.append(f"{prefix}{L} {n}")
        if len(picks) == count:
            break
    return picks

def common_suffix(a, b):
    k = 0
    while k < min(len(a), len(b)) and a[-1 - k] == b[-1 - k]:
        k += 1
    return k

def evaluate(picks, d):
    """Compare a pick set with a real result."""
    amt = d.get("amt", {})
    ends = {int(t): set(v) for t, v in d.get("ends", {}).items()}
    exp = len(picks) * sum(len(v) for v in ends.values()) / 10000
    first_num = d["first"].split()[1] if d.get("first") else None
    hits, best = [], ["", 0, ""]
    for t in picks:
        num = t.split()[1]
        won = []
        for key, lab in (("first", "1st"), ("second", "2nd"), ("third", "3rd")):
            if d.get(key) == t:
                won.append((lab + " " + amt.get(key, "")).strip())
        if first_num and first_num == num and d["first"] != t:
            won.append("Consolation ₹5,000")
        for tier in sorted(ends):
            if num[-4:] in ends[tier]:
                won.append(TIER_TXT[tier])
        if won:
            hits.append([t, " + ".join(won)])
        for key, lab in (("first", "1st prize"), ("second", "2nd prize"), ("third", "3rd prize")):
            if d.get(key):
                k = common_suffix(num, d[key].split()[1])
                if k > best[1]:
                    best = [t, k, lab]
        for tier, S in ends.items():
            for e in S:
                k = common_suffix(num[-4:], e)
                if k > best[1]:
                    best = [t, k, TIER_TXT[tier].split()[0] + " prize"]
    return {"n": len(picks), "nh": len(hits), "hits": hits[:12], "exp": round(exp, 2), "best": best}

def letters_weight(draws):
    c = Counter()
    for d in draws:
        for k in ("first", "second", "third"):
            if d.get(k):
                c[d[k].split()[0][1]] += 1
    return c

def backtest(draws, per_lottery=6):
    """Re-play the method on recent finished draws using only data from before each draw."""
    done = {}
    full = [d for d in draws if d.get("ends", {}).get("9")]
    for code in LOT:
        mine = sorted([d for d in full if d["code"] == code], key=lambda d: d["date"])[-per_lottery:]
        for d in mine:
            before = [x for x in draws if x["date"] < d["date"]]
            if not before:
                continue
            m = build_model(before, d_date(d), max_age=90)
            picks = gen_picks(m, LOT[code]["prefix"], f"bt|{d['id']}", letters_weight(before), pool=3000)
            done[d["id"]] = evaluate(picks, d)
    tot = {"draws": len(done), "picks": sum(v["n"] for v in done.values()), "hits": sum(v["nh"] for v in done.values()),
           "exp": round(sum(v["exp"] for v in done.values()), 1), "best": ["", 0, ""]}
    for v in done.values():
        if v["best"][1] > tot["best"][1]:
            tot["best"] = v["best"]
    return done, tot

def build_lottery(code, draws, model, now, latest_id):
    info = LOT[code]
    allmine = sorted([d for d in draws if d["code"] == code], key=lambda d: d["date"])
    if allmine:
        no = allmine[-1]["no"] + 1
        date = dt.date.fromisoformat(allmine[-1]["date"]) + dt.timedelta(days=7)
    else:
        no, ds = info["anchor"]
        date = dt.date.fromisoformat(ds)
    now_ist = now.astimezone(IST)
    today = now_ist.date()
    # a draw counts as finished 30 minutes after its 3 PM start; then the next week's draw is "next"
    while dt.datetime.combine(date, dt.time(15, 30), IST) < now_ist:
        date += dt.timedelta(days=7)
        no += 1
    picks = gen_picks(model, info["prefix"], f"{code}|{no}|{today}|{latest_id}", letters_weight(allmine))
    amt = {}
    for d in reversed(allmine):
        if d.get("amt"):
            amt = d["amt"]
            break
    last = {"ticket": allmine[-1].get("first", ""), "date": allmine[-1]["date"]} if allmine else None
    cnt = model["cnt"]
    dig = sorted(((k, round(100 * v / (sum(cnt[1].values()) or 1), 1)) for k, v in cnt[1].items()), key=lambda kv: -kv[1])
    dates = sorted(d["date"] for d in draws) or ["-"]
    return {
        "code": code, "name": info["name"], "weekday": info["wd"], "prefix": info["prefix"],
        "next": {"no": no, "date": date.isoformat()},
        "stats": {"draws_used": model["used"], "week_draws": model["week"], "from": dates[0], "to": dates[-1],
                  "hot2": [[k, round(v, 1)] for k, v in cnt[2].most_common(8)],
                  "hot3": [[k, round(v, 1)] for k, v in cnt[3].most_common(8)],
                  "hot_digits": dig[:3], "cold_digits": dig[-3:]},
        "info": {"price": 50, "amt": amt, "last": last},
        "picks": picks,
    }

def build_app(db, now):
    draws = db["draws"]
    latest = max((d_date(d) for d in draws), default=now.astimezone(IST).date())
    latest_id = max(draws, key=lambda d: (d["date"], d["code"]))["id"] if draws else "none"
    model = build_model(draws, latest + dt.timedelta(days=1))
    perf, summary = backtest(draws)
    cutoff = (now.astimezone(IST).date() - dt.timedelta(days=31)).isoformat()
    recent = sorted([d for d in draws if d["date"] >= cutoff], key=lambda d: (d["date"], d["code"]), reverse=True)
    keep = ("id", "code", "no", "date", "first", "second", "third", "amt", "ends", "partial")
    results = []
    for d in recent:
        r = {k: d[k] for k in keep if k in d}
        if d["id"] in perf:
            r["perf"] = perf[d["id"]]
        results.append(r)
    return {
        "updated": now.astimezone(IST).isoformat(timespec="minutes"),
        "latest_result": latest.isoformat(),
        "draws_in_history": len(draws),
        "lotteries": [build_lottery(code, draws, model, now, latest_id) for code in LOT],
        "perf": summary,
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
        # keep roughly 400 days
        keep_from = (now.astimezone(IST).date() - dt.timedelta(days=400)).isoformat()
        db["draws"] = [d for d in db["draws"] if d["date"] >= keep_from]
        save_db(db)
    app = build_app(db, now)
    APP.write_text(json.dumps(app, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    print("Wrote", APP, f"({APP.stat().st_size // 1024} KB) from {len(db['draws'])} draws")


if __name__ == "__main__":
    main()
