"""Flatten model_output.json into the dashboard's row files: games_rows.json, sources_rows.json."""
import json, sys

src = sys.argv[1] if len(sys.argv) > 1 else "model_output.json"
d = json.load(open(src))


def line(x):
    if x is None:
        return "—"
    if x == 0:
        return "PK"
    s = f"{x:+.1f}"
    return s[:-2] if s.endswith(".0") else s


def price(x):
    return "—" if x is None else (f"+{x}" if x > 0 else str(x))


def num(x):
    return f"{x:g}"


def book_line(g, b):
    """One book's quotes as compact text, e.g. 'Texas -10.5 (-110) · o52.5 -110 / u52.5 -110 · ML +320 / -425'."""
    parts = []
    if b.get("spread_home") is not None:
        s = b["spread_home"]
        fav = (g["home"], s, b["px_spread_home"]) if s <= 0 else (g["away"], -s, b["px_spread_away"])
        dog = (g["away"], -s, b["px_spread_away"]) if s <= 0 else (g["home"], s, b["px_spread_home"])
        parts.append(f"{fav[0]} {line(fav[1])} ({price(fav[2])}) / {dog[0]} {line(dog[1])} ({price(dog[2])})")
    if b.get("total") is not None:
        parts.append(f"O/U {num(b['total'])} ({price(b['px_over'])} / {price(b['px_under'])})")
    if b.get("ml_home") is not None:
        parts.append(f"ML {g['away']} {price(b['ml_away'])} / {g['home']} {price(b['ml_home'])}")
    return " · ".join(parts)


def prob_to_am(p):
    if p is None or p <= 0 or p >= 1:
        return None
    return round(-100 * p / (1 - p)) if p >= 0.5 else round(100 * (1 - p) / p)


def ats(r):
    if isinstance(r, str):
        return r
    return "—" if not r else f"{r[0]}-{r[1]}"


def rk(n):
    return f"#{n}"


def team_line(name, t, avg_x):
    return (f"{name}: SP+ {t['sp']:+.1f} ({rk(t['sp_rk'])}) · offense {t['off']:.1f} ({rk(t['off_rk'])}) · defense {t['def']:.1f} ({rk(t['def_rk'])})")


def to_line(name, t):
    if "to_margin" not in t:
        return f"{name}: turnover data not loaded"
    m = t["to_margin"]
    return f"{name}: {t['take_pg']:.1f} takeaways / {t['give_pg']:.1f} giveaways per game (margin {m:+d})"


def y_line(name, t):
    if "ypp_off" not in t:
        return f"{name}: —"
    return (f"{name}: offense {t['ypp_off']:.2f} yds/play ({rk(t['ypp_off_rk'])}), {t['ypg_off']:.0f} yds/g ({rk(t['ypg_off_rk'])}) · "
            f"defense {t['ypp_def']:.2f} yds/play allowed ({rk(t['ypp_def_rk'])}), {t['ypg_def']:.0f} yds/g allowed ({rk(t['ypg_def_rk'])})")


def x_line(name, t):
    if "x_off_pg" not in t:
        return f"{name}: explosive-play data not loaded"
    return f"{name}: {t['x_off_pg']:.1f} plays of 20+ yds per game, {t['x_def_pg']:.1f} allowed"


rows = []
for g in d["games"]:
    s, ps = g["spread_home"], g["proj_spread_home"]
    sp, tb, ml = g["spread"], g["total_bet"], g["ml"]
    r = g.get("ratings")
    w = g["weather"]
    wx = "Dome" if w["dome"] else "Forecast not loaded yet" if w["temp"] is None else f"{w['temp']}°F, {w['wind']} mph" + (f" (gusts {w['gust']})" if w["gust"] else "") + f", {w['rain']}% rain"
    sp_txt = f"{sp['side']} {line(sp['line'])} ({price(sp['price'])}, {sp['book']})"
    tb_txt = f"{tb['side']} {num(tb['line'])} ({price(tb['price'])}, {tb['book']})"
    ml_txt = f"{ml['side']} ML ({price(ml['price'])}, {ml['book']})" if ml else "No moneyline posted"
    def shop(x, kind):
        w = x.get("worst") or {}
        if not w or (w.get("book") == x["book"]):
            return "same number at every book quoted" if len(g.get("books") or []) > 1 else "one book quoted"
        if kind == "spread":
            return f"best {x['book']} {line(x['line'])} ({price(x['price'])}) · worst {w['book']} {line(w['line'])} ({price(w['price'])})"
        if kind == "total":
            return f"best {x['book']} {num(x['line'])} ({price(x['price'])}) · worst {w['book']} {num(w['line'])} ({price(w['price'])})"
        return f"best {x['book']} {price(x['price'])} · worst {w['book']} {price(w['price'])}"
    cands = [("Spread", sp_txt, sp), ("Total", tb_txt, tb)]
    best = max(cands, key=lambda c: c[2]["p"])
    shp = g.get("shop") or {"offmarket": [], "arbs": [], "middles": []}
    # profit margin (overround): each book's hold by market = implied probabilities of both sides minus 100%
    def imp(x):
        return None if x is None else (100 / (x + 100) if x > 0 else -x / (-x + 100))
    def hold(a, b):
        return None if a is None or b is None else imp(a) + imp(b) - 1
    hrows = []
    for b in g.get("books", []):
        hs, ht, hm = hold(b.get("px_spread_home"), b.get("px_spread_away")), hold(b.get("px_over"), b.get("px_under")), hold(b.get("ml_home"), b.get("ml_away"))
        vals = [v for v in (hs, ht, hm) if v is not None]
        if vals:
            hrows.append((b["book"], hs, ht, hm, sum(vals) / len(vals)))
    hp = lambda v: "–" if v is None else f"{v * 100:.1f}%"
    lowest = min(hrows, key=lambda r: r[4]) if hrows else None
    rows.append({
        "id": g["id"], "day": g["day"], "kickoff": g["kickoff"],
        "matchup": f"{g['away']} @ {g['home']}", "away": g["away"], "home": g["home"],
        "market_line": (f"{g['home']} {line(s)}" if s <= 0 else f"{g['away']} {line(-s)}"),
        "spread_home": s, "total": g["total"],
        "spread_prices": f"{g['away']} {price(g['px_spread_away'])} / {g['home']} {price(g['px_spread_home'])}",
        "total_prices": f"Over {price(g['px_over'])} / Under {price(g['px_under'])}",
        "ml_away": price(g["ml_away"]), "ml_home": price(g["ml_home"]),
        "implied_away": g["implied_away"], "implied_home": g["implied_home"],
        "implied_source": "Moneyline, margin removed" if g["implied_source"] == "moneyline" else "Derived from spread",
        "hold": g["hold"],
        "market_score": f"{g['away']} {g['market_score'][0]:.1f}, {g['home']} {g['market_score'][1]:.1f}",
        "model_line": (f"{g['home']} {line(ps)}" if ps <= 0 else f"{g['away']} {line(-ps)}"),
        "proj_spread_home": ps, "proj_total": g["proj_total"],
        "proj_score": f"{g['away']} {g['proj_score'][0]:.1f}, {g['home']} {g['proj_score'][1]:.1f}",
        "model_away": g["model_away"], "model_home": g["model_home"],
        "fair_ml_away": price(g["fair_ml_away"]), "fair_ml_home": price(g["fair_ml_home"]),
        # picks: what the model expects to happen, at the best number across books
        "spread_pick": sp_txt, "spread_book": sp["book"], "spread_p": sp["p"], "spread_mkt": sp.get("mkt"), "spread_push": sp["push"],
        "spread_grade": sp["grade"], "spread_shop": shop(sp, "spread"),
        "total_pick": tb_txt, "total_book": tb["book"], "total_p": tb["p"], "total_mkt": tb.get("mkt"), "total_push": tb["push"],
        "total_grade": tb["grade"], "total_shop": shop(tb, "total"),
        "ml_pick": ml_txt, "ml_book": ml["book"] if ml else None, "ml_p": ml["p"] if ml else None, "ml_mkt": ml.get("mkt") if ml else None,
        "ml_grade": "Winner" if ml else "—", "ml_shop": shop(ml, "ml") if ml else "—",
        # the game's most confident spread or total pick
        "best_market": best[0], "best_pick": best[1], "best_p": best[2]["p"], "best_grade": best[2]["grade"], "best_book": best[2]["book"],
        "shop_offmarket": " | ".join(shp["offmarket"]) or "—", "shop_arbs": " | ".join(shp["arbs"]) or "—",
        "shop_middles": " | ".join(shp["middles"]) or "—", "shop_count": len(shp["offmarket"]) + len(shp["arbs"]) + len(shp["middles"]),
        "hold_lines": " | ".join(f"{r[0]} {hp(r[1])} / {hp(r[2])} / {hp(r[3])}" for r in hrows),
        "hold_best": f"{lowest[0]} ({hp(lowest[4])} avg)" if lowest else "—",
        "fair_mkt_home": price(prob_to_am(g["implied_home"])), "fair_mkt_away": price(prob_to_am(g["implied_away"])),
        "book_lines": " | ".join(f"{b['book']}: {book_line(g, b)}" for b in g.get("books", [])),
        "books_quoted": len(g.get("books", [])),
        "ratings_line": (("Pick'em" if round(r['margin'], 1) == 0 else f"{g['home']} {line(-round(r['margin'], 1))}" if r['margin'] > 0 else f"{g['away']} {line(round(r['margin'], 1))}") if r else "—"),
        "ratings_total": round(r["total"], 1) if r else None,
        "ratings_score": f"{g['away']} {r['pts_away']:.1f}, {g['home']} {r['pts_home']:.1f}" if r else "—",
        "ratings_teams": (team_line(g['away'], r['away'], 0) + " | " + team_line(g['home'], r['home'], 0)) if r else "—",
        "turnovers": (to_line(g['away'], r['away']) + " | " + to_line(g['home'], r['home'])
                      + f" | Expected giveaways: {g['away']} {r['exp_give_away']:.1f}, {g['home']} {r['exp_give_home']:.1f}") if r else "—",
        "explosives": (x_line(g['away'], r['away']) + " | " + x_line(g['home'], r['home'])
                       + f" | Expected 20+ yd plays: {g['away']} {r['exp_x_away']:.1f}, {g['home']} {r['exp_x_home']:.1f}") if r else "—",
        "yardage": (y_line(g['away'], r['away']) + " | " + y_line(g['home'], r['home'])
                    + (f" | Expected yds/play: {g['away']} {r['exp_ypp_away']:.2f}, {g['home']} {r['exp_ypp_home']:.2f} · expected plays {r['exp_plays']:.0f}" if r.get('exp_ypp_home') else "")) if r else "—",
        "rating_margin_parts": (f"SP+ gap + home field {r['base_margin']:+.1f}, turnovers {r['to_adj']:+.1f}, explosive plays {r['x_adj']:+.1f}, yards per play {r['y_adj']:+.1f} (home view); "
                                f"total: yards per play {r['y_total_adj']:+.1f}, pace {r['pace_total_adj']:+.1f}") if r else "—",
        "ypp_off_rk_away": r["away"].get("ypp_off_rk") if r else None, "ypp_def_rk_away": r["away"].get("ypp_def_rk") if r else None,
        "ypp_off_rk_home": r["home"].get("ypp_off_rk") if r else None, "ypp_def_rk_home": r["home"].get("ypp_def_rk") if r else None,
        "off_rk_away": r["away"]["off_rk"] if r else None, "def_rk_away": r["away"]["def_rk"] if r else None,
        "off_rk_home": r["home"]["off_rk"] if r else None, "def_rk_home": r["home"]["def_rk"] if r else None,
        "sp_rk_away": r["away"]["sp_rk"] if r else None, "sp_rk_home": r["home"]["sp_rk"] if r else None,
        "adj_ratings": g["adj"].get("ratings"), "adj_ratings_total": g["adj"].get("ratings_total"),
        "adj_home_field": g["adj"]["hfa"], "adj_injury": g["adj"]["injury"], "adj_trend": g["adj"]["trend"],
        "adj_weather_total": g["adj"]["weather_total"], "adj_injury_total": g["adj"]["injury_total"],
        "weather": wx, "weather_impact": w["note"],
        "injuries": g["injuries"], "trend_note": g["trend_note"] or "—",
        "ats_away": ats(g["ats_away"]), "ats_home": ats(g["ats_home"]),
        "sources": "; ".join(d["source_index"][k]["title"] for k in g["sources"]),
        "book": d.get("book", "DraftKings"), "prior_book": "DraftKings", "as_of": d["as_of"],
        # oddsmaker frameworks: power rating + rest/travel, line movement, drive-level simulation, structured book quotes
        "spread_home": s, "proj_margin": round(-ps, 2), "neutral": g.get("neutral", False), "site": g.get("site"),
        "oddsmaker_line": (lambda pm: "Pick'em" if round(pm, 1) == 0 else f"{g['home']} {line(-round(pm, 1))}" if pm > 0 else f"{g['away']} {line(round(pm, 1))}")(g.get("power_margin", 0) or 0),
        "power_margin": g.get("power_margin"), "rating_only_margin": g.get("rating_only_margin"),
        "adj_rest": (g.get("sit") or {}).get("rest"), "adj_travel": (g.get("sit") or {}).get("travel"),
        "rest_note": (lambda S: f"{S['rest_away']} / {S['rest_home']} days rest" if S.get("rest_away") is not None else "rest not loaded")(g.get("sit") or {}),
        "travel_note": (lambda S: (f"{g['away']} travels {round(S['miles_away'], -1):,.0f} mi" + (f", {S['tz_away']} time zone{'s' if S['tz_away'] > 1 else ''}" if S['tz_away'] else "")
                                   + (f"; {g['home']} {round(S['miles_home'], -1):,.0f} mi" if S['miles_home'] else "")) if S.get("miles_away") is not None else "no travel data")(g.get("sit") or {}),
        "adj_move": (g.get("move") or {}).get("adj"), "line_open": (g.get("move") or {}).get("open"), "line_mv": (g.get("move") or {}).get("mv"),
        "line_hist": " · ".join(f"{dd} {line(v)}" for dd, v in (g.get("move") or {}).get("hist", [])),
        "steam": " | ".join((g.get("move") or {}).get("steam", [])) or "—",
        "sim_p3": (g.get("sim") or {}).get("p3"), "sim_p7": (g.get("sim") or {}).get("p7"), "sim_home": (g.get("sim") or {}).get("home_win"),
        "sim_sd": (g.get("sim") or {}).get("sd_margin"),
        "bq": {b: {k2: q.get(k1) for k1, k2 in (("spread_home", "hs"), ("px_spread_home", "hp"), ("px_spread_away", "ap"), ("total", "t"),
                                                ("px_over", "op"), ("px_under", "up"), ("ml_home", "hm"), ("ml_away", "am"))}
               for b, q in (g.get("quotes") or {}).items()},
    })
json.dump(rows, open("games_rows.json", "w"), indent=1)
json.dump([{"key": k, "title": v["title"], "url": v["url"]} for k, v in d["source_index"].items()],
          open("sources_rows.json", "w"), indent=1)
n = sum(r[f"{m}_grade"] in ("Strong lean", "Lean", "Slight") for r in rows for m in ("spread", "total"))
print(len(rows), "games;", n, "spread/total picks graded Slight or better;", sum(r["shop_count"] for r in rows), "line-shopping flags")
