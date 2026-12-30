"""Week 7 CFB model: implied probability, projections, and expected-value leans.

Method (points from the home team's view; negative spread = home favored):
  1. Market prior: start from DraftKings' posted spread and total (the other books are priced in step 8).
  2. Implied probability: moneylines -> raw probabilities -> bookmaker margin removed with the power method
     (find k with p_home^k + p_away^k = 1). Books load more of their margin onto the longshot, so removing it
     proportionally (simple normalising) overstates underdogs' chances; the power method corrects that.
     With no moneyline posted, win probability comes from the spread (normal, sd 14).
  3. Home/away: lines assume ~2.5 pts home field. Each venue gets its own estimate; half of
     (venue HFA - 2.5) is applied, since the market already prices some of it. Neutral sites ("neutral": true in
     games.json: Army-Navy, CFP quarterfinal/semifinal bowls and the title game) get no home-field adjustment, and the
     ratings projection uses 0 home field.
  4. Injuries: only the part of an absence the line has not already moved for (set in games.json,
     and only from official availability reports or on-record coach/beat-reporter statements).
  5. Trends: season ATS records, shrunk to 0.1 pt per game of net difference, capped at +/-0.75.
  6. Weather (totals): sustained wind >=15 mph -1.5, >=20 -3.0; gusts >=25 another -0.5;
     rain chance >=50% -1.5, >=70% -2.0; kickoff temp <=40F -1.0; altitude +0.5; dome 0.
     Half of that is applied, because public forecasts are already partly in the posted total.
  6b. Team ratings (cfb/ratings.json): SP+ overall, offense and defense; turnovers gained/lost;
     20+ yard plays produced/allowed. A ratings-only projection is built:
        margin = SP+(home) - SP+(away) + venue HFA            (SP+ overall includes special teams)
        points(team) = offense(team) + defense(opponent) - FBS average (26.3)
        total = points(home) + points(away)
        turnovers: expected giveaways(team) = avg(team's giveaways/game, opponent's takeaways/game);
                   margin += 4 pts x 40% x (away expected giveaways - home expected giveaways)
                   (turnover rates are mostly luck, so 60% is regressed away)
        explosive plays: expected 20+ plays(team) = avg(team's 20+ plays/game, opponent's allowed/game);
                   margin += 0.5 pt per extra expected explosive play; total += 0.5 pt per play above average
                   (half weight, since SP+ already measures explosiveness)
        yards per play: expected yds/play(team) = its offense yds/play + opponent's defense yds/play allowed
                   - FBS average, with each team's deviation regressed by games/(games+4);
                   margin += 2.5 pts per 1.0 yd/play edge; total += 2.5 pts per 1.0 yd/play above average for each side
                   (about 5 pts per yd/play over ~66 plays, half weight because SP+ already measures efficiency)
        pace (yards per game = yards/play x plays): expected game plays = sum of each offense's plays/game and the
                   opponent defense's plays faced/game, averaged; total += 0.18 pt per play above the FBS average
                   (about 0.37 pts per play, half weight)
     The market stays the anchor: the final projection moves 15% of the way from the market-based
     projection toward the ratings projection (RATINGS_WEIGHT). Ratings don't see this week's injuries.
  7. Probabilities: a 20,000-game drive-level simulation (sim_game: ~13 possessions a side, TDs with a 97% PAT, field goals,
     game-to-game noise, college overtime) around the projected margin and total; cover/over/push chances are counted at each
     book's own line, so key numbers (3, 7) and pushes come out of the simulation. Situational (rest, travel from sites.json)
     adjusts the power rating (oddsmaker line) before the 15% blend; line movement since the open (line_hist) adds 0.15 pt/pt, cap 1.
     Moneyline win probability = vig-free market probability shifted by the model's margin change.
  8. Picks (what the model expects to happen, not expected value): the spread pick is the side the projected margin
     favors against DraftKings' line, the total pick is Over/Under by the projected total, and the moneyline pick is the
     projected winner. Each pick is shopped across DraftKings, FanDuel, BetMGM and Fanatics for the best number (best
     line first, then best price), and its confidence is the model's probability that it wins at that number.
     Grades by confidence: 60%+ Strong lean, 55%+ Lean, 52.5%+ Slight, otherwise Toss-up. Moneyline picks are shown
     as the projected winner; only spread and total picks are graded as leans.
  9. Line shopping (discrepancies()): books whose line is 1+ point off the median or whose no-vig price is 3+ points of
     win chance off the others ("off-market"), arbitrage (best prices on both sides lock a profit) and middles
     (lines far enough apart that both sides can win).
"""
import json, os, sys, math, zlib
from datetime import date
from statistics import NormalDist
import numpy as np

SD_MARGIN, SD_TOTAL, BASE_HFA = 14.0, 13.0, 2.5
WEATHER_WEIGHT = 0.5  # forecasts are public, so the posted total already reflects part of them
EV_STRONG, EV_LEAN, EV_SLIGHT = 0.05, 0.03, 0.01
RATINGS_WEIGHT = 0.15          # share of the gap between ratings projection and market projection that is applied
TO_PTS, TO_KEEP = 4.0, 0.40    # points per turnover; share of turnover-rate signal kept after regression
X_PTS = 0.5                    # points per expected 20+ yard play (half weight: SP+ already captures explosiveness)
YPP_PTS = 2.5                  # points per 1.0 yard-per-play edge (half weight: SP+ already captures efficiency)
PACE_PTS = 0.18                # points per expected play above average in the game (half weight)
LONGSHOT_PRICE, LONGSHOT_EV = 400, 0.10
N = NormalDist()
# oddsmaker frameworks (same as the NFL page): situational adjustments to the power rating, line movement, simulation
REST_PTS, REST_CAP_DAYS = 0.25, 10   # 0.25 pt per day of rest edge; past 10 days (bowl/CFP layoffs) extra rest counts for nothing
TRAVEL_PTS_1K, TZ_PTS, SIT_CAP = 0.15, 0.2, 1.5   # per 1,000 miles of extra travel and per time zone crossed; each capped at +/-1.5
MOVE_PTS, MOVE_CAP = 0.15, 1.0       # line move since open: 0.15 pt per point, capped at 1 (follows the money the books respected)
SIM_N = 20000
_SITES_F = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sites.json")
SITES = json.load(open(_SITES_F)) if os.path.exists(_SITES_F) else {"teams": {}, "venues": {}}


def miles(a, b):
    r = math.radians
    q = math.sin(r(b[0] - a[0]) / 2) ** 2 + math.cos(r(a[0])) * math.cos(r(b[0])) * math.sin(r(b[1] - a[1]) / 2) ** 2
    return 2 * 3959 * math.asin(math.sqrt(q))


def kick_date(g, as_of):
    import re
    m = re.match(r"^\w+ (\d+)/(\d+)", g.get("kickoff", ""))
    if not m:
        return None
    yr, mo = int(as_of[:4]), int(as_of[5:7])
    if int(m.group(1)) < mo - 6:
        yr += 1
    return date(yr, int(m.group(1)), int(m.group(2)))


def situational(g, as_of):
    """Rest and travel edges in home-team points, the way an oddsmaker adjusts a neutral-field power rating."""
    cap = lambda v: max(-SIT_CAP, min(SIT_CAP, v))
    T, V = SITES.get("teams", {}), SITES.get("venues", {})
    site = V.get(g["site"]) if g.get("site") else (None if g.get("neutral") else T.get(g["home"]))
    ca, ch = T.get(g["away"]), T.get(g["home"])
    out = {"rest": 0.0, "travel": 0.0, "rest_away": None, "rest_home": None, "miles_away": None, "miles_home": None, "tz_away": None, "tz_home": None}
    if site and ca and ch:
        da, dh = miles(ca, site), miles(ch, site)
        za, zh = abs(ca[2] - site[2]), abs(ch[2] - site[2])
        out.update(travel=round(cap(TRAVEL_PTS_1K * (da - dh) / 1000 + TZ_PTS * (za - zh)), 2),
                   miles_away=round(da), miles_home=round(dh), tz_away=za, tz_home=zh)
    kd = kick_date(g, as_of)
    if kd and g.get("last_game_away") and g.get("last_game_home"):
        ra = (kd - date.fromisoformat(g["last_game_away"])).days
        rh = (kd - date.fromisoformat(g["last_game_home"])).days
        out.update(rest=round(cap(REST_PTS * (min(rh, REST_CAP_DAYS) - min(ra, REST_CAP_DAYS))), 2), rest_away=ra, rest_home=rh)
    out["total"] = round(out["rest"] + out["travel"], 2)
    return out


def line_move(g):
    """Consensus spread move since open (home view: + = moved toward the home team) and steam events (1+ pt, or across 3 or 7)."""
    h = [x for x in (g.get("line_hist") or []) if x.get("s") is not None]
    if not h or h[-1]["s"] != g["spread_home"]:
        h = h + [{"d": "now", "s": g["spread_home"]}]
    mv = h[0]["s"] - g["spread_home"]
    steam = []
    for a, b in zip(h, h[1:]):
        d = a["s"] - b["s"]
        cross = any((abs(a["s"]) < n) != (abs(b["s"]) < n) for n in (3, 7))
        if abs(d) >= 1 or (abs(d) >= 0.5 and cross):
            steam.append(f"{a['d']} {a['s']:+g} -> {b['d']} {b['s']:+g} toward {g['home'] if d > 0 else g['away']}")
    return {"open": h[0]["s"], "open_d": h[0]["d"], "mv": mv, "adj": round(max(-MOVE_CAP, min(MOVE_CAP, MOVE_PTS * mv)), 2), "steam": steam,
            "hist": [(x["d"], x["s"]) for x in h]}


def sim_game(margin, total, seed, n=SIM_N):
    """Drive-level Monte Carlo of one college game (home view). ~13 possessions a side, touchdowns (6 + 97% PAT) and field
    goals at the rates that reproduce the projected points, game-to-game noise in pace and efficiency, and overtime."""
    rng = np.random.default_rng(seed)
    D, RATIO, TDP = 13, 0.55, 6 + 0.97
    def team(p):
        rate = max(p, 5) / D / (TDP + 3 * RATIO)
        f = np.exp(0.14 * rng.standard_normal(n) - 0.0098)
        d = np.clip(np.round(D + 1.4 * rng.standard_normal(n)), 9, 18)
        u = rng.random((n, 18))
        td = np.minimum(0.75, rate * f)[:, None]
        fg = np.minimum(0.35, rate * RATIO * f)[:, None]
        pts = np.where(u < td, 6 + (rng.random((n, 18)) < 0.97), np.where(u < td + fg, 3, 0))
        pts = np.where(np.arange(18)[None, :] < d[:, None], pts, 0)
        return pts.sum(1)
    H, A = team(total / 2 + margin / 2), team(total / 2 - margin / 2)
    tie = H == A
    if tie.any():
        k = int(tie.sum())
        home = rng.random(k) < min(0.8, max(0.2, 0.5 + 0.02 * margin))
        add = rng.choice([7, 3, 8, 6, 2], size=k, p=[0.45, 0.3, 0.1, 0.1, 0.05])
        H[tie] += np.where(home, add, 0); A[tie] += np.where(home, 0, add)
    return H - A, H + A


def anchored(model, market, px_a, px_b):
    """(win, push) for side A: the book's no-vig chance at its own line plus the change the model's adjustments make
    in the simulation (model-centred minus market-centred run, same seed)."""
    (w1, p1), (w0, p0) = model, market
    if px_a is None or px_b is None:
        q = w0 / max(1e-9, 1 - p0)
    else:
        a, b = american_to_prob(px_a), american_to_prob(px_b)
        q = a / (a + b)
    w = q * (1 - p0) + (w1 - w0)
    return min(max(w, 0.001), 0.999 - p1), p1


def sim_cover(M, line):  # home covers line (home view, negative = home favored): P(win), P(push)
    x = M + line
    return float((x > 0).mean()), float((x == 0).mean())


def sim_over(T, line):
    return float((T > line).mean()), float((T == line).mean())


def devig_power(p_home_raw, p_away_raw):
    """Vig-free home probability: k such that p_home^k + p_away^k = 1 (k >= 1 when the book has a margin)."""
    if p_home_raw + p_away_raw <= 1:
        return p_home_raw / (p_home_raw + p_away_raw)
    lo, hi = 1.0, 3.0
    for _ in range(80):
        k = (lo + hi) / 2
        if p_home_raw ** k + p_away_raw ** k > 1:
            lo = k
        else:
            hi = k
    return p_home_raw ** k / (p_home_raw ** k + p_away_raw ** k)


def longshot_capped(price, ev_):
    return price is not None and price > LONGSHOT_PRICE and ev_ < LONGSHOT_EV


def american_to_prob(ml):
    return 100 / (ml + 100) if ml > 0 else -ml / (-ml + 100)


def profit_per_dollar(price):
    return price / 100 if price > 0 else 100 / -price


def prob_to_american(p):
    if p <= 0 or p >= 1:
        return None
    return round(-100 * p / (1 - p)) if p >= 0.5 else round(100 * (1 - p) / p)


def grade(ev):
    return "Strong lean" if ev >= EV_STRONG else "Lean" if ev >= EV_LEAN else "Slight" if ev >= EV_SLIGHT else "Pass"


CONF_STRONG, CONF_LEAN, CONF_SLIGHT = 0.60, 0.55, 0.525
OFF_LINE, OFF_PROB = 1.0, 0.03
MID_MIN = 0.05   # list a middle only when both sides win about 5%+ of the time (roughly the combined vig)
CFB_MARGIN_P = {0: 0.005, 1: 0.03, 2: 0.025, 3: 0.06, 4: 0.03, 5: 0.025, 6: 0.03, 7: 0.045, 8: 0.025, 10: 0.035, 14: 0.03}  # rough share of games decided by exactly n   # a book is "off-market" when its line is 1+ pt from the median, or its no-vig price 3+ pts away


def conf_grade(p):
    """Grades by how likely the model thinks the pick is to win (not by price)."""
    return "Strong lean" if p >= CONF_STRONG else "Lean" if p >= CONF_LEAN else "Slight" if p >= CONF_SLIGHT else "Toss-up"


def best_number(cands, line_key):
    """The best number for a pick: best line first (line_key larger = better), then the best price."""
    if not cands:
        return None
    return dict(max(cands, key=lambda c: (line_key(c), profit_per_dollar(c["price"]))))


def novig_pair(pa, pb):
    a, b = american_to_prob(pa), american_to_prob(pb)
    return a / (a + b)


def book_novig(x, cands):
    """The picked book's own no-vig probability for the pick side (its two prices with the margin removed)."""
    for c in cands:
        if c["book"] != x["book"] or c["side"] == x["side"]:
            continue
        if x["side"] in ("Over", "Under"):
            if c["line"] != x["line"]:
                continue
        elif "line" in x and c["line"] != -x["line"]:
            continue
        return novig_pair(x["price"], c["price"])
    return None


def _median(v):
    v = sorted(v)
    n = len(v)
    return None if not n else v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


def _fmt_line(x):
    if x == 0:
        return "PK"
    t = f"{x:+.1f}"
    return t[:-2] if t.endswith(".0") else t


def _fmt_px(x):
    return f"+{x}" if x > 0 else str(x)


def _arb(pa, pb):
    """Stakes on each side for a $100 total that return the same either way, and the locked profit (None if no arb)."""
    da, db = 1 + profit_per_dollar(pa), 1 + profit_per_dollar(pb)
    inv = 1 / da + 1 / db
    if inv >= 1:
        return None
    sa = 100 / da / inv
    return round(sa, 2), round(100 - sa, 2), round(100 / inv - 100, 2)


def discrepancies(g, quotes):
    """Cross-book discrepancies for one game: off-market books, arbitrage, and middles."""
    off, arbs, mids = [], [], []
    H, A = g["home"], g["away"]
    sp = {b: q for b, q in quotes.items() if q.get("spread_home") is not None}
    tt = {b: q for b, q in quotes.items() if q.get("total") is not None}
    mlq = {b: q for b, q in quotes.items() if q.get("ml_home") is not None and q.get("ml_away") is not None}
    if len(sp) >= 2:
        med = _median([q["spread_home"] for q in sp.values()])
        for b, q in sp.items():
            if abs(q["spread_home"] - med) >= OFF_LINE:
                better = H if q["spread_home"] > med else A
                bl = q["spread_home"] if better == H else -q["spread_home"]
                px = q["px_spread_home"] if better == H else q["px_spread_away"]
                off.append(f"{b} has {better} {_fmt_line(bl)} ({_fmt_px(px)}) vs a market of {better} {_fmt_line(med if better == H else -med)}: the extra points are on {better}")
        hb = max(sp.items(), key=lambda kv: (kv[1]["spread_home"], profit_per_dollar(kv[1]["px_spread_home"])))
        ab = max(sp.items(), key=lambda kv: (-kv[1]["spread_home"], profit_per_dollar(kv[1]["px_spread_away"])))
        hl, al = hb[1]["spread_home"], -ab[1]["spread_home"]
        ks = [k for k in range(int(-al) - 2, int(hl) + 3) if -al < k < hl]  # integer margins (away minus home) where both win
        p_mid = sum(CFB_MARGIN_P.get(abs(k), 0.012) for k in ks)
        if hl + al > 0 and ks and p_mid >= MID_MIN:
            if min(ks) > 0:
                when = f"{A} wins by {ks[0]}" + (f" to {ks[-1]}" if len(ks) > 1 else "")
            elif max(ks) < 0:
                when = f"{H} wins by {-ks[-1]}" + (f" to {-ks[0]}" if len(ks) > 1 else "")
            else:
                when = "the margin lands within " + ", ".join(f"{A} by {k}" if k > 0 else f"{H} by {-k}" if k < 0 else "a tie" for k in ks)
            mids.append(f"Spread middle: {H} {_fmt_line(hl)} ({_fmt_px(hb[1]['px_spread_home'])}, {hb[0]}) and {A} {_fmt_line(al)} ({_fmt_px(ab[1]['px_spread_away'])}, {ab[0]}) both win if {when} (~{p_mid:.0%} chance); otherwise one wins and one loses")
        elif hl + al == 0:
            r = _arb(hb[1]["px_spread_home"], ab[1]["px_spread_away"])
            if r:
                arbs.append(f"Spread arbitrage: {H} {_fmt_line(hl)} {_fmt_px(hb[1]['px_spread_home'])} at {hb[0]} (${r[0]}) + {A} {_fmt_line(al)} {_fmt_px(ab[1]['px_spread_away'])} at {ab[0]} (${r[1]}) locks +${r[2]} per $100")
        # same-line price outliers
        for b, q in sp.items():
            peers = [novig_pair(o["px_spread_home"], o["px_spread_away"]) for c, o in sp.items() if c != b and o["spread_home"] == q["spread_home"]]
            if peers:
                mine = novig_pair(q["px_spread_home"], q["px_spread_away"])
                d = mine - _median(peers)
                if abs(d) >= OFF_PROB:
                    t = A if d > 0 else H
                    px = q["px_spread_away"] if t == A else q["px_spread_home"]
                    off.append(f"{b} prices {t} {_fmt_line(-q['spread_home'] if t == A else q['spread_home'])} at {_fmt_px(px)}, {abs(d) * 100:.0f} pts of win chance cheaper than the other books at that line")
    if len(tt) >= 2:
        med = _median([q["total"] for q in tt.values()])
        for b, q in tt.items():
            if abs(q["total"] - med) >= OFF_LINE:
                side = "Under" if q["total"] > med else "Over"
                off.append(f"{b} total {q['total']:g} vs a market of {med:g}: {side} {q['total']:g} ({_fmt_px(q['px_under'] if side == 'Under' else q['px_over'])}) is the better number there")
        ob = max(tt.items(), key=lambda kv: (-kv[1]["total"], profit_per_dollar(kv[1]["px_over"])))
        ub = max(tt.items(), key=lambda kv: (kv[1]["total"], profit_per_dollar(kv[1]["px_under"])))
        lo, hi = ob[1]["total"], ub[1]["total"]
        ts = [t for t in range(int(lo), int(hi) + 2) if lo < t < hi]
        if hi > lo and ts and 0.02 * len(ts) >= MID_MIN:
            mids.append(f"Total middle: Over {lo:g} ({_fmt_px(ob[1]['px_over'])}, {ob[0]}) and Under {hi:g} ({_fmt_px(ub[1]['px_under'])}, {ub[0]}) both win on a final total of {ts[0]}" + (f" to {ts[-1]}" if len(ts) > 1 else "") + f" (~{0.02 * len(ts):.0%} chance); otherwise one wins and one loses")
        elif hi == lo:
            r = _arb(ob[1]["px_over"], ub[1]["px_under"])
            if r:
                arbs.append(f"Total arbitrage: Over {lo:g} {_fmt_px(ob[1]['px_over'])} at {ob[0]} (${r[0]}) + Under {hi:g} {_fmt_px(ub[1]['px_under'])} at {ub[0]} (${r[1]}) locks +${r[2]} per $100")
    if len(mlq) >= 2:
        fair = {b: devig_power(american_to_prob(q["ml_home"]), american_to_prob(q["ml_away"])) for b, q in mlq.items()}
        med = _median(list(fair.values()))
        for b, q in mlq.items():
            d = fair[b] - med
            if abs(d) >= OFF_PROB:
                t = A if d > 0 else H
                off.append(f"{b} moneyline {t} {_fmt_px(q['ml_away'] if t == A else q['ml_home'])}: {abs(d) * 100:.0f} pts of win chance longer than the other books")
        hb = max(mlq.items(), key=lambda kv: profit_per_dollar(kv[1]["ml_home"]))
        ab = max(mlq.items(), key=lambda kv: profit_per_dollar(kv[1]["ml_away"]))
        r = _arb(hb[1]["ml_home"], ab[1]["ml_away"])
        if r:
            arbs.append(f"Moneyline arbitrage: {H} {_fmt_px(hb[1]['ml_home'])} at {hb[0]} (${r[0]}) + {A} {_fmt_px(ab[1]['ml_away'])} at {ab[0]} (${r[1]}) locks +${r[2]} per $100")
    return {"offmarket": off, "arbs": arbs, "middles": mids}


def over_probs(threshold, mean, sd):
    """P(X > threshold), P(X == threshold) for a line; whole numbers get a push band."""
    if abs(threshold - round(threshold)) < 1e-9:
        p_push = N.cdf((threshold + 0.5 - mean) / sd) - N.cdf((threshold - 0.5 - mean) / sd)
        p_over = 1 - N.cdf((threshold + 0.5 - mean) / sd)
    else:
        p_push = 0.0
        p_over = 1 - N.cdf((threshold - mean) / sd)
    return p_over, p_push


def ev(p_win, p_push, price):
    return p_win * profit_per_dollar(price) - (1 - p_win - p_push)


def weather_adj(g):
    if g.get("dome"):
        return 0.0, "Dome"
    adj, why = 0.0, []
    w, gust, rain, t = g["wind"], g["gust"], g["rain"], g["temp"]
    if w >= 20:
        adj -= 3.0; why.append(f"wind {w} mph")
    elif w >= 15:
        adj -= 1.5; why.append(f"wind {w} mph")
    if gust >= 25:
        adj -= 0.5; why.append(f"gusts {gust}")
    if rain >= 70:
        adj -= 2.0; why.append(f"rain {rain}%")
    elif rain >= 50:
        adj -= 1.5; why.append(f"rain {rain}%")
    if t is not None and t <= 40:
        adj -= 1.0; why.append(f"{t}F")
    if g.get("altitude"):
        adj += 0.5; why.append("altitude")
    return adj, (", ".join(why) if why else "No impact")


def ats_net(rec):
    if isinstance(rec, str):  # accepts "4-3" or "2-4-1" as well as [4, 3]
        rec = [int(x) for x in rec.split("-")]
    return 0 if not rec else rec[0] - rec[1]


def team_profile(t):
    return {
        "sp": t["sp"], "sp_rk": t["sp_rk"], "off": t["off"], "off_rk": t["off_rk"], "def": t["def"], "def_rk": t["def_rk"],
        **({"take_pg": t["takeaways"] / t["to_games"], "give_pg": t["giveaways"] / t["to_games"],
            "to_margin": t["takeaways"] - t["giveaways"]} if t.get("to_games") else {}),
        **({"x_off_pg": t["x20_off"] / t["x_games"], "x_def_pg": t["x20_def"] / t["x_games"]} if t.get("x_games") else {}),
        **({"y_games": t["y_games"], "ypp_off": t["yds_off"] / t["plays_off"], "ypp_def": t["yds_def"] / t["plays_def"],
            "ypg_off": t["yds_off"] / t["y_games"], "ypg_def": t["yds_def"] / t["y_games"],
            "plays_off_pg": t["plays_off"] / t["y_games"], "plays_def_pg": t["plays_def"] / t["y_games"],
            "ypp_off_rk": t["ypp_off_rk"], "ypp_def_rk": t["ypp_def_rk"], "ypg_off_rk": t["ypg_off_rk"], "ypg_def_rk": t["ypg_def_rk"]}
           if t.get("plays_off") else {}),
    }


def ratings_projection(home, away, venue_hfa, R):
    """Ratings-only projected home margin and total, with the turnover and explosive-play pieces."""
    T, L = R["teams"], R["league"]["sp_points_avg"]
    if home not in T or away not in T:
        return None
    h, a = team_profile(T[home]), team_profile(T[away])
    x_avg = R["league"].get("x20_avg_pg")
    pts_h = h["off"] + a["def"] - L
    pts_a = a["off"] + h["def"] - L
    base_margin = h["sp"] - a["sp"] + venue_hfa
    # turnover and explosive-play pieces need both teams' data (teams added from SP+ alone get none: 0 adjustment)
    if "take_pg" in h and "take_pg" in a:
        give_h = (h["give_pg"] + a["take_pg"]) / 2
        give_a = (a["give_pg"] + h["take_pg"]) / 2
    else:
        give_h = give_a = 0.0
    to_adj = TO_PTS * TO_KEEP * (give_a - give_h)
    if "x_off_pg" in h and "x_off_pg" in a:
        xh = (h["x_off_pg"] + a["x_def_pg"]) / 2
        xa = (a["x_off_pg"] + h["x_def_pg"]) / 2
        x_adj = X_PTS * (xh - xa)
        x_tot = X_PTS * ((xh + xa) - 2 * x_avg) if x_avg else 0.0
    else:
        xh = xa = 0.0
        x_adj = x_tot = 0.0
    y_adj = y_tot = pace_tot = 0.0
    yh = ya = plays = None
    lg_ypp, lg_pl = R["league"].get("ypp_avg"), R["league"].get("plays_pg_avg")
    if lg_ypp and "ypp_off" in h and "ypp_off" in a:
        def dev(t, k):
            return (t[k] - lg_ypp) * t["y_games"] / (t["y_games"] + 4)
        yh = lg_ypp + dev(h, "ypp_off") + dev(a, "ypp_def")
        ya = lg_ypp + dev(a, "ypp_off") + dev(h, "ypp_def")
        y_adj = YPP_PTS * (yh - ya)
        y_tot = YPP_PTS * ((yh - lg_ypp) + (ya - lg_ypp))
        plays = (h["plays_off_pg"] + a["plays_def_pg"]) / 2 + (a["plays_off_pg"] + h["plays_def_pg"]) / 2
        pace_tot = PACE_PTS * (plays - 2 * lg_pl)
    return {"home": h, "away": a, "pts_home": pts_h, "pts_away": pts_a,
            "y_adj": y_adj, "y_total_adj": y_tot, "pace_total_adj": pace_tot, "exp_ypp_home": yh, "exp_ypp_away": ya, "exp_plays": plays,
            "base_margin": base_margin, "to_adj": to_adj, "x_adj": x_adj, "x_total_adj": x_tot,
            "exp_give_home": give_h, "exp_give_away": give_a, "exp_x_home": xh, "exp_x_away": xa,
            "margin": base_margin + to_adj + x_adj + y_adj, "total": pts_h + pts_a + x_tot + y_tot + pace_tot}


def run(data, R=None):
    out = []
    for g in data["games"]:
        s, tot = g["spread_home"], g["total"]
        has_ml = g.get("ml_home") is not None and g.get("ml_away") is not None
        if has_ml:
            ph_raw, pa_raw = american_to_prob(g["ml_home"]), american_to_prob(g["ml_away"])
            hold = ph_raw + pa_raw - 1
            mkt_home = devig_power(ph_raw, pa_raw)
        else:
            hold = None
            mkt_home = N.cdf(-s / SD_MARGIN)

        neutral = bool(g.get("neutral"))  # neutral site (Army-Navy, CFP bowls): no home field in the line or the ratings
        hfa_adj = 0.0 if neutral else 0.5 * (g["venue_hfa"] - BASE_HFA)
        inj_adj = g["inj_adj_home"]
        trend_adj = max(-0.75, min(0.75, 0.1 * (ats_net(g.get("ats_home")) - ats_net(g.get("ats_away")))))
        SI = situational(g, data.get("as_of", "2026-12-01"))
        LM = line_move(g)
        w_adj, w_note = weather_adj(g)
        rp = ratings_projection(g["home"], g["away"], 0.0 if neutral else g["venue_hfa"], R) if R else None
        mkt_based_margin = -s + hfa_adj + inj_adj + trend_adj + LM["adj"]
        mkt_based_total = tot + WEATHER_WEIGHT * w_adj + g["inj_total_adj"]
        # oddsmaker line: power rating (SP+-based ratings projection) adjusted for rest and travel, then blended 15% against the market
        power_margin = (rp["margin"] if rp else -s + hfa_adj) + SI["total"]
        r_margin_adj = RATINGS_WEIGHT * (power_margin - (-s + hfa_adj))
        r_total_adj = RATINGS_WEIGHT * (rp["total"] - tot) if rp else 0.0
        proj_margin = mkt_based_margin + r_margin_adj
        proj_spread = -proj_margin
        proj_total = mkt_based_total + r_total_adj

        delta = proj_margin - (-s)
        model_home = N.cdf((N.inv_cdf(min(max(mkt_home, 1e-6), 1 - 1e-6)) * SD_MARGIN + delta) / SD_MARGIN)

        SM, STt = sim_game(proj_margin, proj_total, zlib.crc32(g["id"].encode()))
        # market-centred twin (same seed): anchors probabilities to each book's no-vig price, so only the model's
        # adjustments move them (the raw simulation favours favourites at half-point lines because margins cluster)
        SM0, ST0 = sim_game(-s, tot, zlib.crc32(g["id"].encode()))
        sim = {"p3": round(float((np.abs(SM) == 3).mean()), 4), "p7": round(float((np.abs(SM) == 7).mean()), 4),
               "sd_margin": round(float(SM.std()), 2), "sd_total": round(float(STt.std()), 2), "home_win": round(float((SM > 0).mean()), 4),
               "mean_margin": round(float(SM.mean()), 2), "mean_total": round(float(STt.mean()), 2)}
        quotes = g.get("books") or {}
        if not quotes:
            quotes = {data.get("book", "DraftKings"): {k: g.get(k) for k in (
                "spread_home", "px_spread_home", "px_spread_away", "total", "px_over", "px_under", "ml_home", "ml_away")}}
        sp_c, tt_c, ml_c, book_rows = [], [], [], []
        for b, q in quotes.items():
            row = {"book": b}
            if q.get("spread_home") is not None:
                bs = q["spread_home"]
                p_h, p_ps = anchored(sim_cover(SM, bs), sim_cover(SM0, bs), q.get("px_spread_home"), q.get("px_spread_away"))
                p_a = 1 - p_h - p_ps
                eh, ea = ev(p_h, p_ps, q["px_spread_home"]), ev(p_a, p_ps, q["px_spread_away"])
                m_h, m_ps = anchored(sim_cover(SM0, bs), sim_cover(SM0, bs), q.get("px_spread_home"), q.get("px_spread_away"))
                sp_c.append(dict(side=g["home"], line=bs, price=q["px_spread_home"], p=p_h, ev=eh, push=p_ps, book=b, p_mkt=m_h))
                sp_c.append(dict(side=g["away"], line=-bs, price=q["px_spread_away"], p=p_a, ev=ea, push=p_ps, book=b, p_mkt=1 - m_h - m_ps))
                row.update(spread_home=bs, px_spread_home=q["px_spread_home"], px_spread_away=q["px_spread_away"],
                           ev_spread_home=eh, ev_spread_away=ea)
            if q.get("total") is not None:
                bt = q["total"]
                p_o, p_pt = anchored(sim_over(STt, bt), sim_over(ST0, bt), q.get("px_over"), q.get("px_under"))
                p_u = 1 - p_o - p_pt
                eo, eu = ev(p_o, p_pt, q["px_over"]), ev(p_u, p_pt, q["px_under"])
                m_o, m_pt = anchored(sim_over(ST0, bt), sim_over(ST0, bt), q.get("px_over"), q.get("px_under"))
                tt_c.append(dict(side="Over", line=bt, price=q["px_over"], p=p_o, ev=eo, push=p_pt, book=b, p_mkt=m_o))
                tt_c.append(dict(side="Under", line=bt, price=q["px_under"], p=p_u, ev=eu, push=p_pt, book=b, p_mkt=1 - m_o - m_pt))
                row.update(total=bt, px_over=q["px_over"], px_under=q["px_under"], ev_over=eo, ev_under=eu)
            if has_ml and q.get("ml_home") is not None and q.get("ml_away") is not None:
                emh, ema = ev(model_home, 0, q["ml_home"]), ev(1 - model_home, 0, q["ml_away"])
                ml_c.append(dict(side=g["home"], price=q["ml_home"], p=model_home, ev=emh, book=b))
                ml_c.append(dict(side=g["away"], price=q["ml_away"], p=1 - model_home, ev=ema, book=b))
                row.update(ml_home=q["ml_home"], ml_away=q["ml_away"], ev_ml_home=emh, ev_ml_away=ema)
            book_rows.append(row)
        # OUTCOME PICKS: the side the projection says will happen, at the book with the best number for it
        # sides by the simulation at the consensus number (the simulated total is right-skewed, so its median sits below the mean)
        # sides: the side the model's adjustments move toward (anchored chance above the market's at the same number)
        side_sp = max(sp_c, key=lambda c: c["p"] - c.get("p_mkt", 0.5))["side"] if sp_c else g["home"]
        side_tt = max(tt_c, key=lambda c: c["p"] - c.get("p_mkt", 0.5))["side"] if tt_c else "Over"
        side_ml = g["home"] if model_home >= 0.5 else g["away"]
        sp = best_number([c for c in sp_c if c["side"] == side_sp], lambda c: c["line"])
        tt = best_number([c for c in tt_c if c["side"] == side_tt], lambda c: -c["line"] if side_tt == "Over" else c["line"])
        ml = best_number([c for c in ml_c if c["side"] == side_ml], lambda c: 0) if has_ml else None
        for x, cands, key in ((sp, sp_c, None), (tt, tt_c, None), (ml, ml_c, None)):
            if x:
                same = [c for c in cands if c["side"] == x["side"]]
                worst = min(same, key=lambda c: (c.get("line", 0) * (-1 if x["side"] == "Over" else 1), profit_per_dollar(c["price"])))
                x["worst"] = {k: worst[k] for k in ("line", "price", "book") if k in worst}
                x["mkt"] = book_novig(x, cands)
                x["grade"] = conf_grade(x["p"])
        shop = discrepancies(g, quotes)
        r4 = lambda x: None if x is None else round(x, 4)
        out.append({
            **{k: g[k] for k in ("id", "day", "kickoff", "away", "home")},
            "spread_home": s, "total": tot,
            "px_spread_home": g["px_spread_home"], "px_spread_away": g["px_spread_away"],
            "px_over": g["px_over"], "px_under": g["px_under"],
            "ml_away": g.get("ml_away"), "ml_home": g.get("ml_home"),
            "implied_home": r4(mkt_home), "implied_away": r4(1 - mkt_home),
            "implied_source": "moneyline" if has_ml else "spread", "hold": r4(hold),
            "market_score": [round(tot / 2 + s / 2, 1), round(tot / 2 - s / 2, 1)],
            "adj": {"hfa": round(hfa_adj, 2), "injury": inj_adj, "trend": round(trend_adj, 2),
                     "ratings": round(r_margin_adj, 2), "ratings_total": round(r_total_adj, 2),
                     "weather_total": round(WEATHER_WEIGHT * w_adj, 2), "injury_total": g["inj_total_adj"]},
            "ratings": None if not rp else {
                "home": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in rp["home"].items()},
                "away": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in rp["away"].items()},
                **{k: round(rp[k], 2) for k in ("pts_home", "pts_away", "base_margin", "to_adj", "x_adj", "x_total_adj",
                                                "exp_give_home", "exp_give_away", "exp_x_home", "exp_x_away", "margin", "total",
                                                "y_adj", "y_total_adj", "pace_total_adj")},
                **{k: (None if rp[k] is None else round(rp[k], 2)) for k in ("exp_ypp_home", "exp_ypp_away", "exp_plays")}},
            "weather": {"temp": g["temp"], "wind": g["wind"], "gust": g["gust"], "rain": g["rain"],
                         "dome": g["dome"], "altitude": g["altitude"], "note": w_note},
            "proj_spread_home": round(proj_spread, 1), "proj_total": round(proj_total, 1),
            "proj_score": [round(proj_total / 2 - proj_margin / 2, 1), round(proj_total / 2 + proj_margin / 2, 1)],
            "model_home": r4(model_home), "model_away": r4(1 - model_home),
            "fair_ml_home": prob_to_american(model_home), "fair_ml_away": prob_to_american(1 - model_home),
            "spread": {**{k: (r4(v) if isinstance(v, float) else v) for k, v in sp.items() if k != "ev"}},
            "total_bet": {**{k: (r4(v) if isinstance(v, float) else v) for k, v in tt.items() if k != "ev"}},
            "ml": None if ml is None else {**{k: (r4(v) if isinstance(v, float) else v) for k, v in ml.items() if k != "ev"}},
            "shop": shop, "neutral": bool(g.get("neutral")), "site": g.get("site"),
            "sit": SI, "move": LM, "sim": sim, "power_margin": round(power_margin, 2), "rating_only_margin": round(rp["margin"], 2) if rp else None,
            "quotes": quotes,
            "books": [{k: v for k, v in br.items() if not k.startswith("ev")} for br in book_rows],
            "injuries": g["injuries"], "trend_note": g["trend_note"],
            "ats_away": g.get("ats_away"), "ats_home": g.get("ats_home"), "sources": g["sources"],
        })
    return out


if __name__ == "__main__":
    src = sys.argv[1] if len(sys.argv) > 1 else "games.json"
    dst = sys.argv[2] if len(sys.argv) > 2 else "model_output.json"
    data = json.load(open(src))
    rpath = sys.argv[3] if len(sys.argv) > 3 else os.path.join(os.path.dirname(os.path.abspath(src)), "ratings.json")
    R = json.load(open(rpath)) if os.path.exists(rpath) else None
    if R and "x20_avg_pg" not in R["league"]:
        ts = [t for t in R["teams"].values() if t.get("x_games")]
        R["league"]["x20_avg_pg"] = sum((t["x20_off"] + t["x20_def"]) / 2 / t["x_games"] for t in ts) / len(ts)
    res = run(data, R)
    json.dump({"as_of": data["as_of"], "book": data.get("book", "DraftKings"), "books": data.get("books", [data.get("book", "DraftKings")]), "games": res,
               "source_index": {**data["source_index"], **({"r_" + k: v for k, v in R["sources"].items()} if R else {})},
               "ratings_as_of": R["as_of"] if R else None}, open(dst, "w"), indent=1)
    for r in res:
        sp, t, m = r["spread"], r["total_bet"], r["ml"]
        print(f"{r['away'][:14]:>14} @ {r['home'][:14]:<14} | {sp['side'][:12]} {sp['line']:+} {sp['price']} {sp['book'][:4]} {sp['p']:.0%} {sp['grade']:<11}"
              f"| {t['side']} {t['line']} {t['price']} {t['book'][:4]} {t['p']:.0%} {t['grade']:<11}"
              + (f"| ML {m['side'][:12]} {m['price']} {m['book'][:4]} {m['p']:.0%}" if m else "| ML n/a")
              + f" | shop: {len(r['shop']['offmarket'])} off, {len(r['shop']['arbs'])} arb, {len(r['shop']['middles'])} mid")
