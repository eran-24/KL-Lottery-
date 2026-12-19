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
PICKS_LOG = DATA / "picks_log.json"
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

def load_log():
    return json.loads(PICKS_LOG.read_text(encoding="utf-8")) if PICKS_LOG.exists() else {}

def save_log(log):
    keep = sorted(log, key=lambda k: log[k]["date"])[-120:]
    DATA.mkdir(exist_ok=True)
    PICKS_LOG.write_text(json.dumps({k: log[k] for k in keep}, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")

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
        n = rng.choice("123456789") + "".join(rng.choice("0123456789") for _ in range(5))   # tickets run 100000-999999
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

def summarise(perfs):
    tot = {"draws": len(perfs), "picks": sum(v["n"] for v in perfs.values()), "hits": sum(v["nh"] for v in perfs.values()),
           "exp": round(sum(v["exp"] for v in perfs.values()), 1), "best": ["", 0, ""]}
    for v in perfs.values():
        if v["best"][1] > tot["best"][1]:
            tot["best"] = v["best"]
    return tot


# ----------------------------------------------------------------- pattern statistics
def _shape(e):
    return tuple(sorted(Counter(e).values(), reverse=True))

PATTERNS = [
    ("All 4 digits different", "e.g. 7391", lambda e: _shape(e) == (1, 1, 1, 1)),
    ("One pair of equal digits", "e.g. 4552", lambda e: _shape(e) == (2, 1, 1)),
    ("Two pairs", "e.g. 3344", lambda e: _shape(e) == (2, 2)),
    ("Three equal digits", "e.g. 7774", lambda e: _shape(e) == (3, 1)),
    ("All four digits equal", "e.g. 5555", lambda e: _shape(e) == (4,)),
    ("Two equal digits side by side", "e.g. 6613 or 2881", lambda e: any(e[i] == e[i + 1] for i in range(3))),
    ("Run of 3 in a row (up or down)", "e.g. 1234 or 8765",
     lambda e: any((int(e[i + 1]) - int(e[i]) == int(e[i + 2]) - int(e[i + 1]) == 1) or
                   (int(e[i + 1]) - int(e[i]) == int(e[i + 2]) - int(e[i + 1]) == -1) for i in range(2))),
    ("Mirror number", "e.g. 1221", lambda e: e == e[::-1]),
    ("Repeating pair", "e.g. 3737", lambda e: e[:2] == e[2:]),
    ("Ends with 00", "e.g. 4800", lambda e: e.endswith("00")),
    ("All digits odd", "e.g. 1359", lambda e: all(int(c) % 2 for c in e)),
    ("All digits even", "e.g. 2680", lambda e: all(int(c) % 2 == 0 for c in e)),
    ("Mixed odd and even digits", "e.g. 2573", lambda e: 0 < sum(int(c) % 2 for c in e) < 4),
    ("Low digit total (0 to 13)", "e.g. 1230", lambda e: sum(map(int, e)) <= 13),
    ("Middle digit total (14 to 22)", "e.g. 4567", lambda e: 14 <= sum(map(int, e)) <= 22),
    ("High digit total (23 to 36)", "e.g. 9786", lambda e: sum(map(int, e)) >= 23),
    ("Last digit even", "e.g. 1352", lambda e: int(e[-1]) % 2 == 0),
]

def build_patterns(draws):
    """How often each pattern shows up among winning numbers, next to how often pure chance gives it."""
    ALL = [f"{i:04d}" for i in range(10000)]
    winners = []
    for d in draws:
        for key in ("first", "second", "third"):
            if d.get(key):
                winners.append(d[key].split()[1][-4:])
        for nums in d.get("ends", {}).values():
            winners.extend(nums)
    N = len(winners)
    dates = sorted(d["date"] for d in draws if d.get("ends"))
    out = {"numbers": N, "draws": len(dates), "from": dates[0] if dates else "-", "to": dates[-1] if dates else "-",
           "rows": [], "top4": [], "top3": [], "top2": [], "last_digit": [], "repeat": None, "more": [], "less": []}
    if N < 50:
        return out
    for name, example, fn in PATTERNS:
        exp = sum(1 for e in ALL if fn(e)) / 10000
        obs_n = sum(1 for e in winners if fn(e))
        obs = obs_n / N
        sd = math.sqrt(exp * (1 - exp) / N) or 1e-9
        z = (obs - exp) / sd
        out["rows"].append({"name": name, "ex": example, "obs": round(100 * obs, 2), "exp": round(100 * exp, 2),
                            "z": round(z, 1), "v": "more" if z >= 2.5 else "less" if z <= -2.5 else "same", "n": obs_n})
    for k in (4, 3, 2):
        c = Counter(e[-k:] for e in winners)
        out[f"top{k}"] = [[key, n] for key, n in c.most_common(10)]
        out[f"exp{k}"] = round(N / (10 ** k), 1)
    ld = Counter(e[-1] for e in winners)
    out["last_digit"] = [[str(i), round(100 * ld[str(i)] / N, 2)] for i in range(10)]
    seq = sorted([d for d in draws if d.get("ends")], key=lambda d: (d["date"], d["code"]))
    sets = []
    for d in seq:
        st = set()
        for nums in d["ends"].values():
            st.update(nums)
        sets.append(st)
    if len(sets) > 1:
        out["repeat"] = {"pairs": len(sets) - 1, "seen": sum(len(a & b) for a, b in zip(sets, sets[1:])),
                         "chance": round(sum(len(a) * len(b) / 10000 for a, b in zip(sets, sets[1:])), 1)}
    out["more"] = [r["name"] for r in out["rows"] if r["v"] == "more"]
    out["less"] = [r["name"] for r in out["rows"] if r["v"] == "less"]
    return out


# ----------------------------------------------------------------- 1st prize analysis
# Ticket numbers appear to run from 100000 to 999999 (no 1st prize ever starts with 0),
# so "by chance" figures below are computed over those 900,000 numbers.
def _wh_p(chi, df):
    """Upper-tail p-value of a chi-square statistic (Wilson-Hilferty approximation)."""
    if df <= 0:
        return 1.0
    z = ((chi / df) ** (1 / 3) - (1 - 2 / (9 * df))) / math.sqrt(2 / (9 * df))
    return 0.5 * math.erfc(z / math.sqrt(2))

def _chi_uniform(counts, total, keys):
    e = total / len(keys)
    return sum((counts.get(k, 0) - e) ** 2 / e for k in keys)

FIRST_PATTERNS = [
    ("All 6 digits different", "e.g. 408251", lambda n, k, sm: k == 6),
    ("One pair of equal digits", "e.g. 408231", lambda n, k, sm: k == 5),
    ("Four different digits", "e.g. 408211", lambda n, k, sm: k == 4),
    ("Three or fewer different digits", "e.g. 400211", lambda n, k, sm: k <= 3),
    ("Two equal digits side by side", "e.g. 408831", lambda n, k, sm: any(n[i] == n[i + 1] for i in range(5))),
    ("Run of 3 in a row (up or down)", "e.g. 123940 or 987350",
     lambda n, k, sm: any((int(n[i + 1]) - int(n[i]) == int(n[i + 2]) - int(n[i + 1]) == 1) or
                          (int(n[i + 1]) - int(n[i]) == int(n[i + 2]) - int(n[i + 1]) == -1) for i in range(4))),
    ("Mirror number", "e.g. 123321", lambda n, k, sm: n == n[::-1]),
    ("First 3 digits repeat", "e.g. 123123", lambda n, k, sm: n[:3] == n[3:]),
    ("Ends with 00", "e.g. 482100", lambda n, k, sm: n.endswith("00")),
    ("All digits odd", "e.g. 135791", lambda n, k, sm: all(int(c) % 2 for c in n)),
    ("All digits even", "e.g. 482068", lambda n, k, sm: all(int(c) % 2 == 0 for c in n)),
    ("Mixed odd and even digits", "e.g. 482173", lambda n, k, sm: 0 < sum(int(c) % 2 for c in n) < 6),
    ("Low digit total (0 to 22)", "e.g. 100234", lambda n, k, sm: sm <= 22),
    ("Middle digit total (23 to 31)", "e.g. 482573", lambda n, k, sm: 23 <= sm <= 31),
    ("High digit total (32 to 54)", "e.g. 987654", lambda n, k, sm: sm >= 32),
    ("First digit 1 to 3", "e.g. 248105", lambda n, k, sm: n[0] in "123"),
    ("First digit 4 to 6", "e.g. 548105", lambda n, k, sm: n[0] in "456"),
    ("First digit 7 to 9", "e.g. 848105", lambda n, k, sm: n[0] in "789"),
]
_EXP_CACHE = DATA / "first_expected.json"
_FIRST_EXP = None

def _first_expected():
    """Exact shares over all 900,000 possible numbers (100000-999999); cached on disk."""
    global _FIRST_EXP
    if _FIRST_EXP is not None:
        return _FIRST_EXP
    names = [p[0] for p in FIRST_PATTERNS]
    if _EXP_CACHE.exists():
        try:
            c = json.loads(_EXP_CACHE.read_text(encoding="utf-8"))
            if c.get("names") == names:
                _FIRST_EXP = {"pat": c["pat"], "shape": {int(k): v for k, v in c["shape"].items()},
                              "sums": {int(k): v for k, v in c["sums"].items()}, "par": {int(k): v for k, v in c["par"].items()}}
                return _FIRST_EXP
        except Exception:
            pass
    total = 900000
    cnt = [0] * len(FIRST_PATTERNS)
    shape, sums, par = Counter(), Counter(), Counter()
    for i in range(100000, 1000000):
        n = str(i)
        k, sm = len(set(n)), sum(map(int, n))
        shape[k] += 1; sums[sm] += 1; par[sum(int(c) % 2 for c in n)] += 1
        for j, (_, _, fn) in enumerate(FIRST_PATTERNS):
            if fn(n, k, sm):
                cnt[j] += 1
    _FIRST_EXP = {"pat": [c / total for c in cnt], "shape": {k: v / total for k, v in shape.items()},
                  "sums": {k: v / total for k, v in sums.items()}, "par": {k: v / total for k, v in par.items()}}
    try:
        DATA.mkdir(exist_ok=True)
        _EXP_CACHE.write_text(json.dumps({"names": names, "pat": _FIRST_EXP["pat"], "shape": _FIRST_EXP["shape"],
                                          "sums": _FIRST_EXP["sums"], "par": _FIRST_EXP["par"]}), encoding="utf-8")
    except Exception:
        pass
    return _FIRST_EXP

FIRST_EXTRA = DATA / "first_extra.json"        # 1st prizes collected by web search (Onmanorama headlines)
FIRST_HIST = DATA / "first_history.json"       # every 1st prize the crawler has ever seen (kept for good)

def load_first_pool(draws):
    """All known 1st prizes: web-search file + crawler history + current results (latest wins)."""
    pool = {}
    for path in (FIRST_EXTRA, FIRST_HIST):
        if path.exists():
            for d in json.loads(path.read_text(encoding="utf-8")).get("draws", []):
                pool[d["id"]] = (d["date"], d["code"], d.get("no", 0), d["first"])
    for d in draws:
        if d.get("first"):
            pool[d["id"]] = (d["date"], d["code"], d.get("no", 0), d["first"])
    return sorted(pool.values())

def save_first_history(draws):
    cur = {}
    if FIRST_HIST.exists():
        cur = {d["id"]: d for d in json.loads(FIRST_HIST.read_text(encoding="utf-8")).get("draws", [])}
    for d in draws:
        if d.get("first"):
            cur[d["id"]] = {"id": d["id"], "code": d["code"], "no": d["no"], "date": d["date"], "first": d["first"]}
    DATA.mkdir(exist_ok=True)
    FIRST_HIST.write_text(json.dumps({"draws": sorted(cur.values(), key=lambda x: (x["date"], x["code"]))}, separators=(",", ":")), encoding="utf-8")

def build_first(draws, lotteries, now):
    pool = load_first_pool(draws)
    F = [(a, b, d) for a, b, c, d in pool]
    N = len(F)
    out = {"n": N, "from": F[0][0] if F else "-", "to": F[-1][0] if F else "-", "rows": [], "positions": [], "letters": [],
           "tests": [], "latest": [{"date": a, "code": b, "ticket": c} for a, b, c in F[-15:][::-1]],
           "all": [[a, b, c, d] for a, b, c, d in pool[::-1]], "by_code": dict(Counter(b for _, b, _, _ in pool)), "picks": {},
           "odds": {"ticket": 10800000, "digits": 900000}, "dups": None, "zero_start": None}
    if N < 30:
        return out
    nums = [t.split()[1] for _, _, t in F]
    out["unique"] = len(set(nums))
    out["dups"] = {"seen": N - len(set(nums)), "chance": round(N * (N - 1) / 2 / 9e5, 2)}
    out["zero_start"] = sum(1 for n in nums if n[0] == "0")
    E = _first_expected()

    for (name, ex, fn), e in zip(FIRST_PATTERNS, E["pat"]):
        obs_n = sum(1 for n in nums if fn(n, len(set(n)), sum(map(int, n))))
        sd = math.sqrt(e * (1 - e) / N) or 1e-9
        z = (obs_n / N - e) / sd
        verdict = "rare" if N * e < 5 else "more" if z >= 2.5 else "less" if z <= -2.5 else "same"
        out["rows"].append({"name": name, "ex": ex, "obs": round(100 * obs_n / N, 2), "exp": round(100 * e, 2), "z": round(z, 1), "v": verdict, "n": obs_n})

    pos = [Counter(n[j] for n in nums) for j in range(6)]
    for j in range(6):
        keys = "123456789" if j == 0 else "0123456789"
        top = pos[j].most_common(1)[0]
        chi = _chi_uniform(pos[j], N, keys)
        out["positions"].append({"pos": j + 1, "digit": top[0], "pct": round(100 * top[1] / N, 1),
                                 "p": round(_wh_p(chi, len(keys) - 1), 3), "expect": round(100 / len(keys), 1)})
    rest = Counter("".join(n[1:] for n in nums))
    out["tests"].append({"name": "Places 2 to 6 together (digits 0 to 9)", "p": round(_wh_p(_chi_uniform(rest, 5 * N, "0123456789"), 9), 3)})
    sm_obs = [sum(map(int, n)) for n in nums]
    mu = sum(sm_obs) / N
    out["tests"].append({"name": "Average digit total (27.5 is expected)", "value": round(mu, 2),
                         "p": round(math.erfc(abs((mu - 27.5) / (math.sqrt(47.9167) / math.sqrt(N))) / math.sqrt(2)), 3)})
    e26 = 5 * N / 10
    out["digit_freq"] = [[d, round(100 * rest.get(d, 0) / (5 * N), 1), round((rest.get(d, 0) - e26) / math.sqrt(e26 * 0.9), 1)] for d in "0123456789"]
    lt = Counter(t.split()[0][1] for _, _, t in F)
    out["letters"] = [[k, v] for k, v in lt.most_common(8)]
    out["tests"].append({"name": "Series letters", "p": round(_wh_p(_chi_uniform(lt, N, LETTERS), len(LETTERS) - 1), 3)})


    # ---- last 3 digits of every 1st prize: which endings came up, and is that more than chance?
    c3 = Counter(n[-3:] for n in nums)
    seen_on = {}
    for d_, c_, t_ in F:
        seen_on.setdefault(t_.split()[1][-3:], []).append((d_, c_))
    lam_p = 1 / 1000
    exp_distinct = 1000 * (1 - (1 - lam_p) ** N)
    exp_rep = 1000 * (1 - (1 - lam_p) ** N - N * lam_p * (1 - lam_p) ** (N - 1))
    rep_obs = sum(1 for v in c3.values() if v >= 2)
    max_obs = max(c3.values())
    mc = random.Random(20260101)
    sims, ge_max, ge_rep = 1500, 0, 0
    for _ in range(sims):
        cc = Counter(mc.randrange(1000) for _ in range(N))
        ge_max += max(cc.values()) >= max_obs
        ge_rep += sum(1 for v in cc.values() if v >= 2) >= rep_obs
    ranked3 = sorted(c3.items(), key=lambda kv: (-kv[1], -int("".join(max(seen_on[kv[0]])[0].split("-")))))
    top3 = []
    for e3, k3 in ranked3[:12]:
        top3.append({"e": e3, "n": k3, "last": max(seen_on[e3])[0], "draws": [f"{c_} {d_[8:]}/{d_[5:7]}/{d_[2:4]}" for d_, c_ in sorted(seen_on[e3])[-4:]]})
    out["last3"] = {"n": N, "distinct": len(c3), "exp_distinct": round(exp_distinct, 1), "never": 1000 - len(c3),
                    "repeated": rep_obs, "exp_repeated": round(exp_rep, 1), "p_repeated": round(ge_rep / sims, 3),
                    "max": max_obs, "exp_each": round(N / 1000, 2), "p_max": round(ge_max / sims, 3), "top": top3,
                    "tickets_per_ending": 10800}

    # pattern-ranked tickets for each upcoming draw (a ranking, not a probability)
    ptot = [sum(p.values()) for p in pos]
    sums_c, shape_c, par_c = Counter(sm_obs), Counter(len(set(n)) for n in nums), Counter(sum(int(c) % 2 for c in n) for n in nums)
    suf3 = Counter(n[-3:] for n in nums)
    def lr(c, e, tot):
        return math.log((c + 0.5 * tot * e) / (1.5 * tot * e)) if e > 0 else 0.0
    def comps(n):
        k, smv, od = len(set(n)), sum(map(int, n)), sum(int(c) % 2 for c in n)
        return {
            "pos": sum(lr(pos[j].get(ch, 0), (1 / 9 if j == 0 else 0.1), ptot[j]) for j, ch in enumerate(n)),
            "sum": lr(sums_c.get(smv, 0), max(E["sums"].get(smv, 0), 1e-6), N),
            "shape": lr(shape_c.get(k, 0), max(E["shape"].get(k, 0), 1e-6), N),
            "parity": lr(par_c.get(od, 0), max(E["par"].get(od, 0), 1e-6), N),
            "end3": lr(suf3.get(n[-3:], 0), 0.001, N),
        }
    W = {"pos": 0.30, "sum": 0.20, "shape": 0.15, "parity": 0.15, "end3": 0.20}
    latest_id = draws and max(draws, key=lambda d: (d["date"], d["code"]))["id"] or "none"
    for l in lotteries:
        rng = random.Random(int(hashlib.sha256(f"FIRST|{l['code']}|{l['next']['no']}|{latest_id}".encode()).hexdigest()[:12], 16))
        cands = {}
        while len(cands) < 4000:
            n = rng.choice("123456789") + "".join(rng.choice("0123456789") for _ in range(5))
            if len(set(n)) >= 4:
                cands[n] = comps(n)
        stats = {}
        for c in W:
            vals = [v[c] for v in cands.values()]
            m = sum(vals) / len(vals)
            sd = (sum((x - m) ** 2 for x in vals) / len(vals)) ** 0.5 or 1.0
            stats[c] = (m, sd)
        ranked = sorted(cands.items(), key=lambda kv: (-sum(W[c] * (kv[1][c] - stats[c][0]) / stats[c][1] for c in W), kv[0]))
        lw = Counter(t.split()[0][1] for _, c, t in F if c == l["code"])
        picks, used = [], set()
        for n, _ in ranked:
            if n[-3:] in used:
                continue
            used.add(n[-3:])
            L = rng.choices(list(LETTERS), [1 + lw.get(x, 0) for x in LETTERS])[0]
            picks.append(f"{l['prefix']}{L} {n}")
            if len(picks) == 5:
                break
        out["picks"][l["code"]] = picks
        # tickets that end with the most frequent last-3 endings (best-scoring first 3 digits for each)
        def zscore(n):
            cm = comps(n)
            return sum(W[c] * (cm[c] - stats[c][0]) / stats[c][1] for c in W)
        l3 = []
        for item in top3[:5]:
            best = max((rng.choice("123456789") + rng.choice("0123456789") + rng.choice("0123456789") + item["e"] for _ in range(300)), key=zscore)
            L = rng.choices(list(LETTERS), [1 + lw.get(x, 0) for x in LETTERS])[0]
            l3.append(f"{l['prefix']}{L} {best}")
        out.setdefault("last3_picks", {})[l["code"]] = l3
    return out

def build_app(db, now, log=None):
    log = {} if log is None else log
    draws = db["draws"]
    updated = now.astimezone(IST).isoformat(timespec="minutes")
    latest = max((d_date(d) for d in draws), default=now.astimezone(IST).date())
    latest_id = max(draws, key=lambda d: (d["date"], d["code"]))["id"] if draws else "none"
    model = build_model(draws, latest + dt.timedelta(days=1))
    lotteries = [build_lottery(code, draws, model, now, latest_id) for code in LOT]

    # Save exactly what the app shows for each upcoming draw. It keeps being refreshed until the
    # draw has started, then it is frozen and later compared with the real result.
    have_result = {d["id"] for d in draws}
    for l in lotteries:
        pid = f"{l['code']}-{l['next']['no']}"
        if pid not in have_result:
            old = log.get(pid)
            if not old or old.get("picks") != l["picks"]:
                log[pid] = {"date": l["next"]["date"], "generated": updated, "picks": l["picks"]}

    byid = {d["id"]: d for d in draws}
    live = {}
    for pid, e in log.items():
        d = byid.get(pid)
        if d and d.get("ends", {}).get("9"):
            ev = evaluate(e["picks"], d)
            ev["live"] = True
            live[pid] = ev
    backtested, bt_summary = backtest(draws)
    for v in backtested.values():
        v["live"] = False

    cutoff = (now.astimezone(IST).date() - dt.timedelta(days=31)).isoformat()
    recent = sorted([d for d in draws if d["date"] >= cutoff], key=lambda d: (d["date"], d["code"]), reverse=True)
    keep = ("id", "code", "no", "date", "first", "second", "third", "amt", "ends", "partial")
    results = []
    for d in recent:
        r = {k: d[k] for k in keep if k in d}
        pf = live.get(d["id"]) or backtested.get(d["id"])
        if pf:
            r["perf"] = pf
        results.append(r)
    return {
        "updated": updated,
        "latest_result": latest.isoformat(),
        "latest_id": latest_id,
        "draws_in_history": len(draws),
        "lotteries": lotteries,
        "perf": bt_summary,
        "patterns": build_patterns(draws),
        "first": build_first(draws, lotteries, now),
        "live": dict(summarise(live), since=min((log[k]["date"] for k in live), default="")),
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
        save_first_history(db["draws"])
        keep_from = (now.astimezone(IST).date() - dt.timedelta(days=400)).isoformat()
        db["draws"] = [d for d in db["draws"] if d["date"] >= keep_from]
        save_db(db)
    log = load_log()
    app = build_app(db, now, log)
    save_log(log)
    if APP.exists():
        try:
            old = json.loads(APP.read_text(encoding="utf-8"))
            if dict(old, updated="") == dict(json.loads(json.dumps(app)), updated=""):
                print("No new result and no change in the numbers: app.json left as it is.")
                return
        except Exception:
            pass
    APP.write_text(json.dumps(app, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    print("Recalculated and wrote", APP, f"({APP.stat().st_size // 1024} KB) from {len(db['draws'])} draws")


if __name__ == "__main__":
    main()
