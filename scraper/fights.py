"""Build events/fights.json, the search index: every fight on every UFC card from last year to next year.

Source is ESPN's public feeds, the same ones the app reads:
- the yearly scoreboard gives each card's fights, winners, round and time, plus a log of what happened in the
  fight (low-blow and eye-poke pauses, doctor checks, knockdowns);
- the fight center feed adds the exact result ("No Contest", "Decision - Unanimous") and how it ended ("Punch");
- the athlete feed adds nicknames, kept in events/nicks.json so each fighter is only looked up once.
Finished cards are fetched once and then reused from the existing file, so a normal run makes only a few requests."""
import json, os, sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import requests

ROOT = os.path.join(os.path.dirname(__file__), "..", "events")
OUT, NICKS = os.path.join(ROOT, "fights.json"), os.path.join(ROOT, "nicks.json")
H = {"User-Agent": "Mozilla/5.0 (compatible; ufc-live-tracker)"}
NICK_LIMIT = int(os.environ.get("NICK_LIMIT", "150"))   # new nickname lookups per run
CARD_LIMIT = int(os.environ.get("CARD_LIMIT", "150"))   # fight center lookups per run
METHOD = {"Unofficial Winner Kotko": "KO/TKO", "Unofficial Winner Submission": "Submission", "Unofficial Winner Decision": "Decision"}
TAGS = {"Pause Reason Low Blow": "lb", "Pause Reason Eye Poke": "ep", "Pause Reason Doctor": "doc", "Knockdown": "kd"}


def get(url):
    r = requests.get(url, headers=H, timeout=60)
    r.raise_for_status()
    return r.json()


def load(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def fight(c):
    cs = sorted(c.get("competitors", []), key=lambda x: x.get("order", 0))
    if len(cs) < 2:
        return None
    red, blue = cs[0], cs[1]
    st = c.get("status") or {}
    state = (st.get("type") or {}).get("state", "pre")
    f = {"id": c["id"], "r": red["athlete"]["displayName"], "b": blue["athlete"]["displayName"],
         "ra": red.get("id", ""), "ba": blue.get("id", ""),
         "wc": (c.get("type") or {}).get("abbreviation", ""), "st": state}
    if ((c.get("format") or {}).get("regulation") or {}).get("periods") == 5:
        f["five"] = 1
    if state == "post":
        f["w"] = "r" if red.get("winner") else "b" if blue.get("winner") else ""
        f["rd"], f["t"] = st.get("period"), st.get("displayClock", "")
        kinds = [(d.get("type") or {}).get("text", "") for d in c.get("details", [])]
        for k in kinds:
            if k in METHOD and f["w"]:
                f["m"] = METHOD[k]
        tags = {}
        for k in kinds:
            if k in TAGS:
                tags[TAGS[k]] = tags.get(TAGS[k], 0) + 1
        if tags:
            f["tags"] = tags
        for h in c.get("highlights") or []:
            if str(h.get("id", "")).isdigit():
                f["hl"] = "https://www.espn.com/video/clip?id=%s" % h["id"]
                break
    return f


def enrich(ev):
    """Exact result, finish detail, scorecards and title fights from the fight center feed. True if it worked."""
    try:
        fc = get("https://site.web.api.espn.com/apis/common/v3/sports/mma/ufc/fightcenter/%s?region=us&lang=en" % ev["id"])
    except Exception as e:
        print("fight center skipped", ev["id"], e, file=sys.stderr)
        return False
    by = {f["id"]: f for f in ev["fights"]}
    for seg in (fc.get("cards") or {}).values():
        for c in seg.get("competitions") or []:
            f = by.get(c.get("id"))
            if not f:
                continue
            kind = " ".join(str(x) for x in [((c.get("types") or [{}])[0] or {}).get("text"), (c.get("type") or {}).get("text"), c.get("note")] if x)
            if "title" in kind.lower():
                f["title"] = 1
            res = (c.get("status") or {}).get("result") or {}
            if f["st"] != "post" or not res:
                continue
            if res.get("displayName"):
                f["m"] = res["displayName"]
            if res.get("displayDescription") and res["displayDescription"] != res.get("displayName"):
                f["d"] = res["displayDescription"]
            if c.get("judgesScores") and ("ecision" in f.get("m", "") or "raw" in f.get("m", "")):
                f["sc"] = ", ".join(x.strip() for x in c["judgesScores"].split("|"))
    return True


def main():
    year = datetime.now(timezone.utc).year
    old = {e["id"]: e for e in load(OUT, {}).get("events", [])}
    nicks = load(NICKS, {})
    events, cards = {}, 0
    for y in (year - 1, year, year + 1):
        try:
            sb = get("https://site.api.espn.com/apis/site/v2/sports/mma/ufc/scoreboard?dates=%d" % y)
        except Exception as e:
            print("skip", y, e, file=sys.stderr)
            continue
        for e in sb.get("events", []):
            v = (e.get("venues") or [{}])[0]
            fights = [f for f in (fight(c) for c in e.get("competitions", [])) if f]
            fights.reverse()                       # ESPN lists the main event last
            ev = {"id": e["id"], "name": e["name"], "date": e["date"], "venue": v.get("fullName", ""),
                  "city": (v.get("address") or {}).get("city", ""), "fights": fights}
            prev = old.get(ev["id"])
            done = bool(fights) and all(f["st"] == "post" for f in fights)
            if prev and prev.get("full") and done and [f["id"] for f in prev["fights"]] == [f["id"] for f in fights]:
                ev = dict(prev, name=ev["name"], date=ev["date"])      # finished card already indexed in full
            elif any(f["st"] == "post" for f in fights) and cards < CARD_LIMIT:
                cards += 1
                if enrich(ev) and done:
                    ev["full"] = 1
            events[ev["id"]] = ev
    evs = sorted(events.values(), key=lambda e: e["date"], reverse=True)
    if len(evs) < 5:
        sys.exit("Too few events returned; keeping the existing search index.")

    # Nicknames: look up fighters not seen before, newest cards first.
    want = []
    for ev in evs:
        for f in ev["fights"]:
            for a in (f.get("ra"), f.get("ba")):
                if a and a not in nicks and a not in want:
                    want.append(a)

    def nick(a):
        try:
            return a, (get("https://sports.core.api.espn.com/v2/sports/mma/athletes/%s?lang=en&region=us" % a).get("nickname") or "")
        except Exception:
            return a, None

    with ThreadPoolExecutor(6) as pool:
        for a, n in pool.map(nick, want[:NICK_LIMIT]):
            if n is not None:
                nicks[a] = n
    for ev in evs:
        for f in ev["fights"]:
            for side in ("r", "b"):
                n = nicks.get(f.get(side + "a"))
                if n:
                    f[side + "n"] = n
                else:
                    f.pop(side + "n", None)

    os.makedirs(ROOT, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = ",\n".join(json.dumps(e, ensure_ascii=False, separators=(",", ":")) for e in evs)
    new = '"events":[\n%s\n]}\n' % body
    prev_text = ""
    try:
        with open(OUT, encoding="utf-8") as fh:
            prev_text = fh.read()
    except Exception:
        pass
    if prev_text.split("\n", 1)[-1] != new:          # leave the file alone when nothing but the timestamp would change
        with open(OUT, "w", encoding="utf-8", newline="\n") as fh:
            fh.write('{"updated":"%s",\n%s' % (stamp, new))
    with open(NICKS, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(dict(sorted(nicks.items())), fh, ensure_ascii=False, indent=0, sort_keys=True)
        fh.write("\n")
    print(len(evs), "events,", sum(len(e["fights"]) for e in evs), "fights,", cards, "cards fetched,",
          min(len(want), NICK_LIMIT), "nickname lookups,", max(0, len(want) - NICK_LIMIT), "left for later runs")


if __name__ == "__main__":
    main()
