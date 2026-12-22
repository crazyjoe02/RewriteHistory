#!/usr/bin/env python3
"""
Static site generator for the historical baseball league reference site.

Usage:
    python3 build.py

Reads:
    data/teams.csv                      -- master franchise registry
    data/<season>/batting.csv
    data/<season>/pitching.csv
    data/<season>/standings.csv

Writes the full static site into site/
"""
import csv
import json
import os
import re
import shutil
import glob
from collections import defaultdict, Counter
from jinja2 import Environment, FileSystemLoader

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")
SITE_DIR = os.path.join(ROOT, "site")
TEMPLATES_DIR = os.path.join(ROOT, "templates")

LEAGUE_NAMES = {"NL": "National League", "AA": "American Association"}


def load_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def slugify_player_id(name):
    """Baseball-Reference style ID: last5 + first2 + 01, lowercase, alnum only."""
    if "," in name:
        last, first = [p.strip() for p in name.split(",", 1)]
    else:
        parts = name.strip().split(" ", 1)
        last, first = (parts[0], parts[1] if len(parts) > 1 else "")
    last_clean = re.sub(r"[^A-Za-z]", "", last).lower()
    first_clean = re.sub(r"[^A-Za-z]", "", first).lower()
    base = (last_clean[:5] or "xxxxx") + (first_clean[:2] or "xx")
    return base + "01"


def slugify_manager(name):
    """Simple URL-safe slug for a manager/owner name."""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", name.strip()).strip("-").lower()
    return slug or "unknown"


def display_name(raw):
    """Convert 'Last, First' -> 'First Last' for display."""
    if "," in raw:
        last, first = [p.strip() for p in raw.split(",", 1)]
        return f"{first} {last}"
    return raw


def last_name_of(raw):
    """Extract just the last name from 'Last, First' (or 'First Last') for sorting."""
    if "," in raw:
        return raw.split(",", 1)[0].strip()
    parts = raw.strip().split(" ")
    return parts[-1] if parts else raw


def discover_seasons():
    seasons = []
    for entry in sorted(os.listdir(DATA_DIR)):
        full = os.path.join(DATA_DIR, entry)
        if os.path.isdir(full) and entry.isdigit():
            seasons.append(int(entry))
    return sorted(seasons)


def precise_rates(row, grp, kind):
    """Recompute rate stats unrounded from counting stats so leaderboards can show one more
    decimal place than standard (AVG/OPS 4, ERA/WHIP 3). `row` holds the summed totals,
    `grp` the per-season/per-team source rows it was built from."""
    f = lambda k: float(row.get(k) or 0)
    if kind == "bat" and f("AB") > 0:
        row["AVG"] = f("H") / f("AB")
        tb = f("H") + f("2B") + 2 * f("3B") + 3 * f("HR")
        # 1885 exports have no SF column, but their OBP still counts sac flies:
        # recover each stint's SF from its stored OBP so OPS matches WIS.
        sf = 0.0
        for g in grp:
            gv = lambda k: float(g.get(k) or 0)
            if g.get("SF") not in (None, ""):
                sf += gv("SF")
            elif gv("OBP") > 0:
                on = gv("H") + gv("BB") + gv("HBP")
                sf += max(0, round(on / gv("OBP")) - (gv("AB") + gv("BB") + gv("HBP")))
        obp_den = f("AB") + f("BB") + f("HBP") + sf
        obp = (f("H") + f("BB") + f("HBP")) / obp_den if obp_den else 0
        row["OPS"] = obp + tb / f("AB")
    if kind == "pit":
        outs = 0
        for g in grp:
            whole, _, frac = str(g.get("IP") or "0").partition(".")
            outs += int(whole or 0) * 3 + {"": 0, "0": 0, "1": 1, "3": 1, "2": 2, "7": 2}.get(frac[:1], 0)
        if outs:
            er = sum(float(g.get("ER") or 0) for g in grp)
            bbh = sum(float(g.get("BB") or 0) + float(g.get("H") or 0) for g in grp)
            row["ERA"] = 27 * er / outs
            row["WHIP"] = 3 * bbh / outs


def main():
    # --- Load franchise eras registry ---
    team_eras = load_csv(os.path.join(DATA_DIR, "franchises.csv"))
    teams = team_eras  # backward-compat alias used elsewhere for "all team rows"
    teams_by_abbr = {t["Abbr"]: t for t in team_eras}

    franchises_by_id = defaultdict(list)
    for era in team_eras:
        franchises_by_id[era["FranchiseID"]].append(era)
    for fid in franchises_by_id:
        franchises_by_id[fid].sort(key=lambda e: int(e["StartSeason"]))

    # hub_abbr: every historical abbr -> the CURRENT (most recent / ongoing) abbr for its franchise.
    # An era with a blank EndSeason is the active one; if somehow none are blank, use the latest StartSeason.
    hub_abbr = {}
    current_era_by_franchise = {}
    for fid, eras in franchises_by_id.items():
        current = next((e for e in eras if not e["EndSeason"]), eras[-1])
        current_era_by_franchise[fid] = current
        for e in eras:
            hub_abbr[e["Abbr"]] = current["Abbr"]

    seasons = discover_seasons()
    # Latest season that actually has player stats (a preseason folder may hold only a draft).
    last_stat_season = max((s_ for s_ in seasons
                            if os.path.exists(os.path.join(DATA_DIR, str(s_), "batting.csv"))), default=max(seasons))
    if not seasons:
        print("No season data found under data/<season>/. Nothing to build.")
        return
    latest_season = seasons[-1]
    first_season = seasons[0]

    # --- Load all season data ---
    all_standings = {}   # season -> list of rows
    all_batting = {}     # season -> list of rows
    all_pitching = {}    # season -> list of rows
    all_ps_batting = {}  # season -> list of postseason batting rows
    all_ps_pitching = {} # season -> list of postseason pitching rows
    all_fielding = {}    # season -> list of fielding rows (one row per player+position)
    all_ps_fielding = {} # season -> list of postseason fielding rows (from 1886 on)

    for season in seasons:
        sdir = os.path.join(DATA_DIR, str(season))
        standings_path = os.path.join(sdir, "standings.csv")
        batting_path = os.path.join(sdir, "batting.csv")
        pitching_path = os.path.join(sdir, "pitching.csv")
        ps_batting_path = os.path.join(sdir, "postseason_batting.csv")
        ps_pitching_path = os.path.join(sdir, "postseason_pitching.csv")
        fielding_path = os.path.join(sdir, "fielding.csv")
        ps_fielding_path = os.path.join(sdir, "postseason_fielding.csv")

        standings_rows = load_csv(standings_path) if os.path.exists(standings_path) else []
        batting_rows = load_csv(batting_path) if os.path.exists(batting_path) else []
        pitching_rows = load_csv(pitching_path) if os.path.exists(pitching_path) else []
        ps_batting_rows = load_csv(ps_batting_path) if os.path.exists(ps_batting_path) else []
        ps_pitching_rows = load_csv(ps_pitching_path) if os.path.exists(ps_pitching_path) else []
        fielding_rows = load_csv(fielding_path) if os.path.exists(fielding_path) else []
        ps_fielding_rows = load_csv(ps_fielding_path) if os.path.exists(ps_fielding_path) else []

        # normalize display name to master registry (fixes source typos/casing)
        for row in standings_rows:
            master = teams_by_abbr.get(row["TeamAbbr"])
            if master:
                row["TeamName"] = master["FranchiseName"]
            row["Season"] = season
            row["OwnerSlug"] = slugify_manager(row.get("Owner", ""))

        # compute Finish (rank within league) for standings rows
        by_league = defaultdict(list)
        for row in standings_rows:
            by_league[row["League"]].append(row)
        for lg, rows in by_league.items():
            rows.sort(key=lambda r: -float(r["PCT"]))
            for i, row in enumerate(rows, start=1):
                row["Finish"] = f"{i} of {len(rows)}"

        # assign PlayerID to batting/pitching rows
        for row in batting_rows:
            row["PlayerID"] = slugify_player_id(row["Player"])
            row["LastName"] = last_name_of(row["Player"])
            row["Player"] = display_name(row["Player"])
        for row in pitching_rows:
            row["PlayerID"] = slugify_player_id(row["Player"])
            row["LastName"] = last_name_of(row["Player"])
            row["Player"] = display_name(row["Player"])
        for row in ps_batting_rows:
            row["PlayerID"] = slugify_player_id(row["Player"])
            row["LastName"] = last_name_of(row["Player"])
            row["Player"] = display_name(row["Player"])
        for row in ps_pitching_rows:
            row["PlayerID"] = slugify_player_id(row["Player"])
            row["LastName"] = last_name_of(row["Player"])
            row["Player"] = display_name(row["Player"])
        for row in fielding_rows:
            row["PlayerID"] = slugify_player_id(row["Player"])
            row["LastName"] = last_name_of(row["Player"])
            row["Player"] = display_name(row["Player"])
            row["Season"] = season
            row["Inn"] = float(str(row["Inn"]).replace(",", "") or 0)

        all_standings[season] = standings_rows
        all_batting[season] = batting_rows
        all_pitching[season] = pitching_rows
        all_ps_batting[season] = ps_batting_rows
        all_ps_pitching[season] = ps_pitching_rows
        all_fielding[season] = fielding_rows
        for row in ps_fielding_rows:
            row["PlayerID"] = slugify_player_id(row["Player"])
            row["LastName"] = last_name_of(row["Player"])
            row["Player"] = display_name(row["Player"])
            row["Season"] = season
            row["Inn"] = float(str(row["Inn"]).replace(",", "") or 0)
        all_ps_fielding[season] = ps_fielding_rows

    # --- Set up Jinja ---
    env = Environment(loader=FileSystemLoader(TEMPLATES_DIR), trim_blocks=True, lstrip_blocks=True)
    env.globals["hub_abbr"] = hub_abbr
    env.globals["team_name_by_abbr"] = {abbr: t["FranchiseName"] for abbr, t in teams_by_abbr.items()}

    # --- Reset output dir (keep static/) ---
    if os.path.exists(SITE_DIR):
        for entry in os.listdir(SITE_DIR):
            if entry == "static":
                continue
            full = os.path.join(SITE_DIR, entry)
            if os.path.isdir(full):
                shutil.rmtree(full)
            else:
                os.remove(full)
    os.makedirs(SITE_DIR, exist_ok=True)

    def write(path, template_name, **ctx):
        ctx.setdefault("latest_season", latest_season)
        ctx.setdefault("first_season", first_season)
        full_path = os.path.join(SITE_DIR, path)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        depth = path.count("/")
        ctx["root"] = "../" * depth if depth else "./"
        tmpl = env.get_template(template_name)
        with open(full_path, "w", encoding="utf-8") as f:
            f.write(tmpl.render(**ctx))

    # --- Home page (latest season standings; data written later once postseason data is ready) ---

    # --- Year standings pages (data prepared here; written later once awards/ASG data is ready) ---
    def active_franchises_for_season(season):
        """Whichever era of each franchise applies to this season (handles relocations)."""
        active = []
        for fid, eras in franchises_by_id.items():
            era = next((e for e in eras if int(e["StartSeason"]) <= season
                        and (not e["EndSeason"] or int(e["EndSeason"]) >= season)), None)
            if era:
                active.append(era)
        return active

    # --- Schedule (doesn't need player-ID resolution, safe to load early) ---
    schedule_by_team_season = defaultdict(list)
    for season in seasons:
        sched_path = os.path.join(DATA_DIR, str(season), "schedule.csv")
        if not os.path.exists(sched_path):
            continue
        for row in load_csv(sched_path):
            row["Season"] = int(row["Season"])
            row["GameNum"] = int(row["GameNum"])
            if row.get("Date") and len(row["Date"]) == 10 and row["Date"][4] == "-":
                y, m, d = row["Date"].split("-")
                row["DateDisplay"] = f"{m}-{d}-{y}"
            else:
                row["DateDisplay"] = row.get("Date", "")
            schedule_by_team_season[(row["HomeAbbr"], row["Season"])].append(row)
            schedule_by_team_season[(row["AwayAbbr"], row["Season"])].append(row)
    for key in schedule_by_team_season:
        schedule_by_team_season[key].sort(key=lambda r: r["GameNum"])

    # --- Owner lookup (persistent per franchise, survives relocations) ---
    owners_by_fid = {}
    owners_path = os.path.join(DATA_DIR, "owners.csv")
    if os.path.exists(owners_path):
        for row in load_csv(owners_path):
            owners_by_fid[row["FranchiseID"]] = row["Owner"]

    # --- Live standings, computed directly from schedule.csv results (for in-progress
    # seasons that don't have a final standings.csv yet) ---
    def compute_team_record(abbr, season):
        games = schedule_by_team_season.get((abbr, season), [])
        played = [g for g in games if str(g.get("HomeScore", "")).strip() != "" and str(g.get("AwayScore", "")).strip() != ""]
        w = l = home_w = home_l = away_w = away_l = 0
        one_run_w = one_run_l = 0
        rs = ra = 0
        results = []
        for g in played:
            is_home = g["HomeAbbr"] == abbr
            own = int(g["HomeScore"]) if is_home else int(g["AwayScore"])
            opp = int(g["AwayScore"]) if is_home else int(g["HomeScore"])
            win = own > opp
            rs += own
            ra += opp
            if win:
                w += 1
            else:
                l += 1
            if is_home:
                if win: home_w += 1
                else: home_l += 1
            else:
                if win: away_w += 1
                else: away_l += 1
            if abs(own - opp) == 1:
                if win: one_run_w += 1
                else: one_run_l += 1
            results.append("W" if win else "L")
        streak = ""
        if results:
            last = results[-1]
            cnt = 0
            for r in reversed(results):
                if r != last:
                    break
                cnt += 1
            streak = f"{last}{cnt}"
        if len(results) >= 10:
            last10 = results[-10:]
            l10 = f"{last10.count('W')}-{last10.count('L')}"
        else:
            l10 = "-"
        pct = (w / (w + l)) if (w + l) else 0.0
        return {
            "W": w, "L": l, "PCT": pct, "GamesPlayed": len(played), "Streak": streak, "L10": l10,
            "Home": f"{home_w}-{home_l}", "Away": f"{away_w}-{away_l}",
            "RS": rs, "RA": ra, "OneRun": f"{one_run_w}-{one_run_l}",
        }

    def compute_live_league_table(season, league_code, active_eras):
        rows = []
        for era in active_eras:
            if era["League"] != league_code:
                continue
            rec = compute_team_record(era["Abbr"], season)
            rec["TeamAbbr"] = era["Abbr"]
            rec["TeamName"] = era["FranchiseName"]
            rec["Owner"] = owners_by_fid.get(era["FranchiseID"], "")
            rec["OwnerSlug"] = slugify_manager(rec["Owner"]) if rec["Owner"] else ""
            rows.append(rec)
        rows.sort(key=lambda r: -r["PCT"])
        if rows:
            leader = rows[0]
            for r in rows:
                gb = ((leader["W"] - r["W"]) + (r["L"] - leader["L"])) / 2
                r["GB"] = "-" if gb == 0 else (f"{gb:g}")
            for i, r in enumerate(rows, start=1):
                r["Finish"] = f"{i} of {len(rows)}"
        return rows

    live_standings_by_season_team = {}  # (abbr, season) -> record dict with GB, for team-page lookups

    year_leagues_ctx = {}
    year_is_preseason = {}
    year_is_live = {}
    for season in seasons:
        rows = all_standings[season]
        active = active_franchises_for_season(season)
        has_played_games = any(
            str(g.get("HomeScore", "")).strip() != "" and str(g.get("AwayScore", "")).strip() != ""
            for era in active
            for g in schedule_by_team_season.get((era["Abbr"], season), [])
        )
        if rows:
            year_is_preseason[season] = False
            year_is_live[season] = False
            leagues_ctx = []
            for lg_code in ["AA", "NL"]:
                lg_rows = [r for r in rows if r["League"] == lg_code]
                lg_rows.sort(key=lambda r: -float(r["PCT"]))
                leagues_ctx.append((LEAGUE_NAMES[lg_code], lg_code, lg_rows))
            year_leagues_ctx[season] = leagues_ctx
        elif has_played_games:
            # In-progress season: no final standings.csv yet, but games have been played --
            # compute a live standings table directly from schedule.csv results.
            year_is_preseason[season] = False
            year_is_live[season] = True
            leagues_ctx = []
            for lg_code in ["AA", "NL"]:
                lg_rows = compute_live_league_table(season, lg_code, active)
                leagues_ctx.append((LEAGUE_NAMES[lg_code], lg_code, lg_rows))
                for r in lg_rows:
                    live_standings_by_season_team[(r["TeamAbbr"], season)] = r
            year_leagues_ctx[season] = leagues_ctx
        else:
            # No games played yet -- list active franchises alphabetically instead of a standings table.
            year_is_preseason[season] = True
            year_is_live[season] = False
            leagues_ctx = []
            for lg_code in ["AA", "NL"]:
                lg_teams = sorted([e for e in active if e["League"] == lg_code], key=lambda e: e["FranchiseName"])
                leagues_ctx.append((LEAGUE_NAMES[lg_code], lg_code, lg_teams))
            year_leagues_ctx[season] = leagues_ctx

    # --- Team pages (per-abbr, per-season rosters/stats) ---
    def compute_batting_totals(rows):
        if not rows:
            return None
        sums = defaultdict(int)
        for r in rows:
            for k in ["G", "AB", "R", "H", "2B", "3B", "HR", "RBI", "BB", "SO", "HBP", "SB", "CS"]:
                sums[k] += int(r.get(k) or 0)
        war_sum = sum(float(r.get("WAR") or 0) for r in rows)
        ab = sums["AB"] or 1
        hits = sums["H"]
        walks = sums["BB"]
        hbp = sums["HBP"]
        singles = hits - sums["2B"] - sums["3B"] - sums["HR"]
        tb = singles + 2 * sums["2B"] + 3 * sums["3B"] + 4 * sums["HR"]
        totals = dict(sums)
        if len(rows) == 1:
            # Single season: mirror the source's own rate stats exactly rather than
            # re-deriving them (the sim's OBP formula factors in things like SF that
            # aren't in our export, so a recomputed value can be off by a rounding hair).
            totals["AVG"] = float(rows[0]["AVG"])
            totals["OBP"] = float(rows[0]["OBP"])
            totals["SLG"] = float(rows[0]["SLG"])
            totals["OPS"] = float(rows[0]["OPS"])
        else:
            avg = hits / ab
            obp = (hits + walks + hbp) / (ab + walks + hbp) if (ab + walks + hbp) else 0
            slg = tb / ab
            totals["AVG"] = avg
            totals["OBP"] = obp
            totals["SLG"] = slg
            totals["OPS"] = obp + slg
        totals["WAR"] = round(war_sum, 1)
        return totals

    def compute_pitching_totals(rows):
        if not rows:
            return None
        psums = defaultdict(float)
        outs = 0
        for r in rows:
            for k in ["G", "GS", "CG", "SHO", "W", "L", "SV", "H", "R", "ER", "HR", "BB", "SO"]:
                psums[k] += float(r.get(k) or 0)
            # IP is written in thirds: x.3/x.7 (sim export) or x.1/x.2 (box-score style).
            whole, _, frac = str(r.get("IP") or "0").partition(".")
            outs += int(whole or 0) * 3 + {"": 0, "0": 0, "1": 1, "3": 1, "2": 2, "7": 2}.get(frac[:1], 0)
        war_sum = sum(float(r.get("WAR") or 0) for r in rows)
        psums["IP"] = f"{outs // 3}.{ {0: 0, 1: 3, 2: 7}[outs % 3] }"
        ip = outs / 3 or 1
        era = 9 * psums["ER"] / ip
        whip = (psums["BB"] + psums["H"]) / ip
        totals = dict(psums)
        for k in ["G", "GS", "CG", "SHO", "W", "L", "SV", "H", "R", "ER", "HR", "BB", "SO"]:
            totals[k] = int(totals[k])
        totals["ERA"] = era
        totals["WHIP"] = whip
        totals["WAR"] = round(war_sum, 1)
        return totals

    def group_rows_by_franchise(rows, weight_fn):
        """Group a player's season rows by franchise (collapsing relocations like
        DTN->CLV via hub_abbr to the current/latest abbr), ordered by descending
        total playing time (PA for batting rows, IP for pitching rows) -- matching
        how a player's most-played team should lead a multi-team display."""
        groups = defaultdict(list)
        for r in rows:
            fr = hub_abbr.get(r["Team"], r["Team"])
            groups[fr].append(r)
        out = []
        for fr, grp in groups.items():
            weight = sum(weight_fn(r) for r in grp)
            years = sorted(set(r["SN"] for r in grp), key=lambda s: int(s))
            out.append({"franchise": fr, "rows": grp, "weight": weight, "years": years})
        out.sort(key=lambda g: g["weight"], reverse=True)
        return out

    def _pa_weight(r):
        return float(r.get("AB") or 0) + float(r.get("BB") or 0) + float(r.get("HBP") or 0)

    def _ip_weight(r):
        return float(r.get("IP") or 0)

    def compute_fielding_totals(rows):
        """Team fielding totals row. Straight column sums for counting stats,
        with FPct and RF re-derived from the summed PO/A/E/Inn (the correct
        way to combine rate stats, rather than averaging each player's own
        FPct/RF). CERA is catcher-specific and not meaningfully combinable
        across positions with the data available, so it's left blank."""
        if not rows:
            return None
        sums = defaultdict(float)
        for r in rows:
            for k in ["GP", "GS", "Inn", "E", "PO", "A", "DP", "GoodPlays", "PoorPlays", "SB", "CS", "PB", "PK"]:
                sums[k] += float(r.get(k) or 0)
        totals = dict(sums)
        po_a = sums["PO"] + sums["A"]
        totals["FPct"] = (po_a / (po_a + sums["E"])) if (po_a + sums["E"]) else 0.0
        totals["RF"] = (po_a / sums["Inn"] * 9) if sums["Inn"] else 0.0
        for k in ["GP", "GS", "E", "PO", "A", "DP", "GoodPlays", "PoorPlays", "SB", "CS", "PB", "PK"]:
            totals[k] = int(totals[k])
        return totals

    # --- Season stat-leader lookups, for bold (led league) / bold+italic (led
    # all major leagues) notation on individual player stat lines, matching
    # Baseball-Reference's team-page convention. Scoped to the same categories
    # the site already tracks on its own Leaders pages, using the same
    # qualifying-AB/IP thresholds as those pages.
    LEADER_FIELDS_BAT = {
        "AVG": {"qualify": "AB", "reverse": True},
        "HR": {"qualify": None, "reverse": True},
        "RBI": {"qualify": None, "reverse": True},
        "R": {"qualify": None, "reverse": True},
        "H": {"qualify": None, "reverse": True},
        "SB": {"qualify": None, "reverse": True},
        "OPS": {"qualify": "AB", "reverse": True},
    }
    LEADER_FIELDS_PIT = {
        "W": {"qualify": None, "reverse": True},
        "SO": {"qualify": None, "reverse": True},
        "SV": {"qualify": None, "reverse": True},
        "ERA": {"qualify": "IP", "reverse": False},
        "WHIP": {"qualify": "IP", "reverse": False},
    }

    def season_qual_thresholds(season):
        srows = all_standings[season]
        if srows:
            team_games = max((int(r["W"]) + int(r["L"]) for r in srows), default=162)
        else:
            live_games = [rec["W"] + rec["L"] for (abbr, s), rec in live_standings_by_season_team.items() if s == season]
            team_games = max(live_games, default=162)
        return int(round(3.1 * team_games)), team_games

    season_leaders = {}
    for season in seasons:
        min_ab, min_ip = season_qual_thresholds(season)
        entry = {}
        for field, cfg in LEADER_FIELDS_BAT.items():
            min_value = min_ab if cfg["qualify"] == "AB" else 0
            pool = [r for r in all_batting[season] if r.get(field) not in (None, "")
                    and (not cfg["qualify"] or float(r.get(cfg["qualify"]) or 0) >= min_value)]
            pick = max if cfg["reverse"] else min
            vals = {lg: pick([float(r[field]) for r in pool if r["Lg"] == lg], default=None) for lg in ("AA", "NL")}
            vals["ALL"] = pick([float(r[field]) for r in pool], default=None) if pool else None
            entry[field] = {**vals, "qualify": cfg["qualify"], "min": min_value}
        for field, cfg in LEADER_FIELDS_PIT.items():
            min_value = min_ip if cfg["qualify"] == "IP" else 0
            pool = [r for r in all_pitching[season] if r.get(field) not in (None, "")
                    and (not cfg["qualify"] or float(r.get(cfg["qualify"]) or 0) >= min_value)]
            pick = max if cfg["reverse"] else min
            vals = {lg: pick([float(r[field]) for r in pool if r["League"] == lg], default=None) for lg in ("AA", "NL")}
            vals["ALL"] = pick([float(r[field]) for r in pool], default=None) if pool else None
            entry[field] = {**vals, "qualify": cfg["qualify"], "min": min_value}
        season_leaders[season] = entry

    def stat_mark(season, league, field, value, qualifier_value=None):
        """Returns 'mlb', 'league', or '' for template use in bolding/italicizing
        a player's stat if it ties that season's league or all-majors leader."""
        try:
            season = int(season)
        except (TypeError, ValueError):
            return ""
        entry = season_leaders.get(season, {}).get(field)
        if not entry or value in (None, ""):
            return ""
        value = float(value)
        if entry["qualify"] and float(qualifier_value or 0) < entry["min"]:
            return ""
        all_leader = entry.get("ALL")
        league_leader = entry.get(league)
        if all_leader is not None and abs(value - all_leader) < 1e-9:
            return "mlb"
        if league_leader is not None and abs(value - league_leader) < 1e-9:
            return "league"
        return ""

    env.globals["stat_mark"] = stat_mark


    # --- Ballparks: each team-season's home park (read from its home box scores) + WIS park effects ---
    _bp_path = os.path.join(DATA_DIR, "ballparks.json")
    _bp = json.load(open(_bp_path, encoding="utf-8")) if os.path.exists(_bp_path) else {"effects": {}, "park_names": {}}
    _home_parks = defaultdict(Counter)
    for _s in seasons:
        _gp = os.path.join(DATA_DIR, str(_s), "games.json")
        if os.path.exists(_gp):
            for _g in json.load(open(_gp, encoding="utf-8")):
                if _g.get("location"):
                    _home_parks[(_s, _g["home"])][_g["location"]] += 1

    def ballpark_for(season, abbr):
        c = _home_parks.get((season, abbr))
        if not c:
            return None
        wis = c.most_common(1)[0][0]
        eff = _bp["effects"].get(wis)
        name = _bp.get("park_names", {}).get(str(season), {}).get(abbr) or wis
        if eff is None:
            return {"name": name}
        f = lambda v: f"{int(v)}" if v <= 0 else f"{int(v)}"
        return {"name": name, "effects": f"HR LF/RF:{f(eff[3])}/{f(eff[4])} 1B:{f(eff[0])} 2B:{f(eff[1])} 3B:{f(eff[2])}"}

    # First pass: figure out which (season, abbr) pages will actually be built for each
    # franchise, so we can link "Prev Season" / "Next Season" across relocations too.
    franchise_season_pages = defaultdict(list)
    for abbr, team in teams_by_abbr.items():
        for season in seasons:
            has_standing = any(r["TeamAbbr"] == abbr for r in all_standings[season])
            has_schedule = bool(schedule_by_team_season.get((abbr, season)))
            if has_standing or has_schedule:
                franchise_season_pages[team["FranchiseID"]].append((season, abbr))
    for fid in franchise_season_pages:
        franchise_season_pages[fid].sort(key=lambda t: t[0])

    for abbr, team in teams_by_abbr.items():
        for season in seasons:
            standing = next((r for r in all_standings[season] if r["TeamAbbr"] == abbr), None)
            schedule = schedule_by_team_season.get((abbr, season), [])
            if not standing and not schedule:
                continue
            batters = [r for r in all_batting[season] if r["Team"] == abbr]
            batters.sort(key=lambda r: -float(r["AVG"]) if r["AB"] and int(r["AB"]) > 0 else 0)
            pitchers = [r for r in all_pitching[season] if r["Team"] == abbr]
            pitchers.sort(key=lambda r: -int(r["W"]))
            fielders = [r for r in all_fielding[season] if r["Team"] == abbr]
            fielders.sort(key=lambda r: -float(r["Inn"]))
            playoff_batters = [r for r in all_ps_batting.get(season, []) if r["Team"] == abbr]
            playoff_batters.sort(key=lambda r: -float(r["AVG"]) if r["AB"] and int(r["AB"]) > 0 else 0)
            playoff_pitchers = [r for r in all_ps_pitching.get(season, []) if r["Team"] == abbr]
            playoff_pitchers.sort(key=lambda r: -int(r["W"]))
            _PO = ["P", "C", "1B", "2B", "3B", "SS", "LF", "CF", "RF"]
            playoff_fielders = sorted([r for r in all_ps_fielding.get(season, []) if r["Team"] == abbr],
                                      key=lambda r: (_PO.index(r["Pos"]) if r["Pos"] in _PO else 99, -r["Inn"]))
            # Primary position per player for this team-season: the position with the
            # most innings in the fielding data; pitchers with no fielding row -> P, else PH.
            _inn_by_pos = defaultdict(lambda: defaultdict(float))
            for r in fielders:
                _inn_by_pos[r["PlayerID"]][r["Pos"]] += float(r.get("Inn") or 0)
            _pitcher_ids = {r["PlayerID"] for r in pitchers}
            def _primary(pid):
                d = _inn_by_pos.get(pid)
                if d:
                    return max(d.items(), key=lambda kv: kv[1])[0]
                return "P" if pid in _pitcher_ids else "PH"
            for r in batters:
                r["PrimaryPos"] = _primary(r["PlayerID"])
            for r in playoff_batters:
                r["PrimaryPos"] = _primary(r["PlayerID"])

            # Default order (Baseball-Reference style): the player with the most AB at each
            # position, in the order C, 1B, 2B, SS, 3B, LF, CF, RF, then everyone else by AB.
            def _bref_batting_order(rows):
                _ab = lambda r: int(r.get("AB") or 0)
                for r in rows:
                    r["_starter"] = False
                starters, used = [], set()
                for pos in ["C", "1B", "2B", "SS", "3B", "LF", "CF", "RF"]:
                    cands = [r for r in rows if r["PrimaryPos"] == pos and id(r) not in used]
                    if cands:
                        best = max(cands, key=_ab)
                        best["_starter"] = True
                        starters.append(best)
                        used.add(id(best))
                rest = sorted((r for r in rows if id(r) not in used),
                              key=lambda r: (-_ab(r), r.get("LastName") or r["Player"]))
                return starters + rest
            batters = _bref_batting_order(batters)
            playoff_batters = _bref_batting_order(playoff_batters)

            # Pitchers: SP (more starts than relief appearances) first, then RP; each by IP.
            def _outs(ip):
                whole, _, frac = str(ip or "0").partition(".")
                return int(whole or 0) * 3 + int(frac[:1] or 0)
            def _bref_pitching_order(rows):
                for r in rows:
                    gs = int(r.get("GS") or 0)
                    r["Role"] = "SP" if gs > int(r.get("G") or 0) - gs else "RP"
                return sorted(rows, key=lambda r: (r["Role"] != "SP", -_outs(r.get("IP"))))
            pitchers = _bref_pitching_order(pitchers)
            playoff_pitchers = _bref_pitching_order(playoff_pitchers)

            batting_totals = compute_batting_totals(batters)
            pitching_totals = compute_pitching_totals(pitchers)
            fielding_totals = compute_fielding_totals(fielders)
            pages = franchise_season_pages[team["FranchiseID"]]
            idx = pages.index((season, abbr))
            prev_season = pages[idx - 1] if idx > 0 else None
            next_season = pages[idx + 1] if idx < len(pages) - 1 else None
            write(f"teams/{abbr}/{season}.html", "team_season.html",
                  team=team, season=season, standing=standing,
                  ballpark=ballpark_for(season, abbr),
                  live_record=live_standings_by_season_team.get((abbr, season)),
                  prev_season=prev_season, next_season=next_season,
                  batters=batters, pitchers=pitchers,
                  fielders=fielders, schedule=schedule,
                  batting_totals=batting_totals, pitching_totals=pitching_totals,
                  fielding_totals=fielding_totals,
                  playoff_batters=playoff_batters, playoff_pitchers=playoff_pitchers,
                  playoff_fielders=playoff_fielders)

    # --- Franchise hub pages (Baseball-Reference style: franchise names, summary,
    # season-by-season history, and top-50 franchise leaders). Prospects are
    # excluded from every leaderboard here but stay on the per-season team pages. ---
    ws_by_season = {}
    for season in seasons:
        ps_path = os.path.join(DATA_DIR, str(season), "postseason.json")
        if os.path.exists(ps_path):
            with open(ps_path, encoding="utf-8") as fh:
                ws_by_season[season] = json.load(fh)

    def _f(v):
        try:
            return float(str(v).replace(",", "")) if v not in (None, "") else 0.0
        except ValueError:
            return 0.0

    def _ip_outs(v):
        """Innings in thirds -> outs. Handles 'x.1/x.2' (box score), 'x.3/x.7' (sim
        export) and floats that were parsed from either form."""
        s_ = str(v or "0")
        whole, _, frac = s_.partition(".")
        d = frac[:1]
        return int(whole or 0) * 3 + {"": 0, "0": 0, "1": 1, "3": 1, "2": 2, "6": 2, "7": 2}.get(d, 0)

    def _ip_str(outs):
        return f"{outs // 3}.{outs % 3}"

    def _not_prospect(r):
        return str(r.get("Prospect") or "").strip().upper() != "Y"

    def _pa(r):
        if str(r.get("PA") or "").strip():
            return int(_f(r["PA"]))
        return int(_f(r.get("AB")) + _f(r.get("BB")) + _f(r.get("HBP")) + _f(r.get("SF")) + _f(r.get("SH")))

    def _years_label(ys):
        ys = sorted(set(int(y) for y in ys))
        if not ys:
            return ""
        return str(ys[0]) if ys[0] == ys[-1] else f"{ys[0]}&ndash;{ys[-1]}"

    def _bat_line(rows):
        t = defaultdict(float)
        for r in rows:
            for k in ["G", "AB", "R", "H", "2B", "3B", "HR", "RBI", "BB", "SO", "HBP", "SB", "CS"]:
                t[k] += _f(r.get(k))
            t["PA"] += _pa(r)
            t["WAR"] += _f(r.get("WAR"))
        ab = t["AB"]
        tb = t["H"] + t["2B"] + 2 * t["3B"] + 3 * t["HR"]
        t["TB"] = tb
        if len(rows) == 1:
            r = rows[0]
            t["AVG"], t["OBP"], t["SLG"], t["OPS"] = _f(r.get("AVG")), _f(r.get("OBP")), _f(r.get("SLG")), _f(r.get("OPS"))
        else:
            t["AVG"] = t["H"] / ab if ab else 0.0
            den = ab + t["BB"] + t["HBP"]
            t["OBP"] = (t["H"] + t["BB"] + t["HBP"]) / den if den else 0.0
            t["SLG"] = tb / ab if ab else 0.0
            t["OPS"] = t["OBP"] + t["SLG"]
        return t

    def _pit_line(rows):
        t = defaultdict(float)
        outs = 0
        for r in rows:
            for k in ["G", "GS", "CG", "SHO", "W", "L", "SV", "H", "R", "ER", "HR", "BB", "SO"]:
                t[k] += _f(r.get(k))
            outs += _ip_outs(r.get("IP"))
            t["WAR"] += _f(r.get("WAR"))
        t["OUTS"] = outs
        ip = outs / 3
        t["IPf"] = ip
        t["ERA"] = 9 * t["ER"] / ip if ip else 0.0
        t["WHIP"] = (t["BB"] + t["H"]) / ip if ip else 0.0
        t["SO9"] = 9 * t["SO"] / ip if ip else 0.0
        dec = t["W"] + t["L"]
        t["WLP"] = t["W"] / dec if dec else 0.0
        t["DEC"] = dec
        return t

    def _fld_line(rows):
        t = defaultdict(float)
        outs = 0
        pos_inn = defaultdict(int)
        for r in rows:
            for k in ["GP", "E", "PO", "A", "DP", "GoodPlays"]:
                t[k] += _f(r.get(k))
            o = _ip_outs(r.get("Inn"))
            outs += o
            pos_inn[r.get("Pos")] += o
            if r.get("Pos") == "C":
                t["CCS"] += _f(r.get("CS"))
                t["CSB"] += _f(r.get("SB"))
        t["OUTS"] = outs
        inn = outs / 3
        t["INNf"] = inn
        ch = t["PO"] + t["A"] + t["E"]
        t["FPCT"] = (t["PO"] + t["A"]) / ch if ch else 0.0
        t["RF9"] = 9 * (t["PO"] + t["A"]) / inn if inn else 0.0
        t["CSP"] = t["CCS"] / (t["CCS"] + t["CSB"]) if (t["CCS"] + t["CSB"]) else 0.0
        t["POS"] = "-".join([p for p, _ in sorted(pos_inn.items(), key=lambda kv: -kv[1]) if p][:3])
        return t

    # (key, label, fmt, higher_is_better, qualifier-kind)
    BAT_CATS = [
        ("WAR", "Batting WAR", "{:.1f}", True, None),
        ("AVG", "Batting Average", "{:.3f}", True, "PA"), ("OBP", "On-Base %", "{:.3f}", True, "PA"),
        ("SLG", "Slugging %", "{:.3f}", True, "PA"), ("OPS", "OPS", "{:.3f}", True, "PA"),
        ("G", "Games Played", "{:.0f}", True, None), ("PA", "Plate Appearances", "{:.0f}", True, None),
        ("AB", "At Bats", "{:.0f}", True, None), ("R", "Runs Scored", "{:.0f}", True, None),
        ("H", "Hits", "{:.0f}", True, None), ("TB", "Total Bases", "{:.0f}", True, None),
        ("2B", "Doubles", "{:.0f}", True, None), ("3B", "Triples", "{:.0f}", True, None),
        ("HR", "Home Runs", "{:.0f}", True, None), ("RBI", "Runs Batted In", "{:.0f}", True, None),
        ("BB", "Bases on Balls", "{:.0f}", True, None), ("SO", "Strikeouts", "{:.0f}", True, None),
        ("SB", "Stolen Bases", "{:.0f}", True, None), ("HBP", "Hit By Pitch", "{:.0f}", True, None),
    ]
    PIT_CATS = [
        ("WAR", "Pitching WAR", "{:.1f}", True, None),
        ("ERA", "Earned Run Average", "{:.2f}", False, "IP"), ("WHIP", "WHIP", "{:.3f}", False, "IP"),
        ("WLP", "Win-Loss %", "{:.3f}", True, "DEC"), ("SO9", "Strikeouts per 9 IP", "{:.2f}", True, "IP"),
        ("W", "Wins", "{:.0f}", True, None), ("L", "Losses", "{:.0f}", True, None),
        ("G", "Games Pitched", "{:.0f}", True, None), ("GS", "Games Started", "{:.0f}", True, None),
        ("CG", "Complete Games", "{:.0f}", True, None), ("SHO", "Shutouts", "{:.0f}", True, None),
        ("SV", "Saves", "{:.0f}", True, None), ("IP", "Innings Pitched", None, True, None),
        ("SO", "Strikeouts", "{:.0f}", True, None), ("BB", "Bases on Balls", "{:.0f}", True, None),
        ("H", "Hits Allowed", "{:.0f}", True, None), ("HR", "Home Runs Allowed", "{:.0f}", True, None),
    ]
    FLD_CATS = [
        ("GP", "Games in the Field", "{:.0f}", True, None), ("INN", "Innings in the Field", None, True, None),
        ("PO", "Putouts", "{:.0f}", True, None), ("A", "Assists", "{:.0f}", True, None),
        ("DP", "Double Plays Turned", "{:.0f}", True, None), ("FPCT", "Fielding %", "{:.3f}", True, "INN"),
        ("RF9", "Range Factor / 9 Inn", "{:.2f}", True, "INN"), ("GoodPlays", "Good Plays", "{:.0f}", True, None),
        ("E", "Errors", "{:.0f}", True, None), ("CCS", "Runners Caught Stealing (C)", "{:.0f}", True, None),
        ("CSP", "Caught Stealing % (C)", "{:.1%}", True, "CATCH"),
    ]

    def _value(line, key):
        if key == "IP":
            return line["OUTS"]
        if key == "INN":
            return line["OUTS"]
        return line[key]

    def _display(line, key, fmt):
        if key in ("IP", "INN"):
            return _ip_str(int(line["OUTS"]))
        v = line[key]
        s_ = fmt.format(v)
        if fmt == "{:.3f}" and s_.startswith("0."):
            s_ = s_[1:]
        return s_

    def _rank_table(entries, cats, quals, n=50):
        out = []
        for key, label, fmt, hib, qk in cats:
            pool = []
            for e in entries:
                line = e["line"]
                quals_e = e.get("q") or quals
                if qk == "PA" and line["PA"] < quals_e["PA"]:
                    continue
                if qk == "IP" and line["OUTS"] < quals_e["IP"] * 3:
                    continue
                if qk == "DEC" and line["DEC"] < quals_e["DEC"]:
                    continue
                if qk == "INN" and line["OUTS"] < quals_e["INN"] * 3:
                    continue
                if qk == "CATCH" and (line["CCS"] + line["CSB"]) < quals_e["CATCH"]:
                    continue
                v = _value(line, key)
                if qk is None and not v:
                    continue
                pool.append((v, e))
            pool.sort(key=lambda t: (-t[0] if hib else t[0], t[1]["last"]))
            rows, prev, rank = [], None, 0
            for i, (v, e) in enumerate(pool[:n], start=1):
                disp = _display(e["line"], key, fmt)
                if disp != prev:
                    rank = i
                prev = disp
                rows.append({"rank": rank, "PlayerID": e["pid"], "Player": e["name"], "LastName": e["last"],
                             "years": e["years"], "pos": e["line"].get("POS", "") if isinstance(e["line"].get("POS", ""), str) else "",
                             "display": disp})
            out.append({"key": key, "label": label, "rows": rows,
                        "qual": qk})
        return out

    for fid, eras in franchises_by_id.items():
        current = current_era_by_franchise[fid]
        era_abbrs = {e["Abbr"] for e in eras}
        franchise_seasons = []
        for season in seasons:
            for era in eras:
                match = next((r for r in all_standings[season] if r["TeamAbbr"] == era["Abbr"]), None)
                if match:
                    entry = dict(match)
                    entry["RS"] = match.get("RF")
                    entry["InProgress"] = False
                    franchise_seasons.append(entry)
                elif schedule_by_team_season.get((era["Abbr"], season)):
                    live = live_standings_by_season_team.get((era["Abbr"], season))
                    if live:
                        franchise_seasons.append({
                            "Season": season, "TeamAbbr": era["Abbr"], "TeamName": era["FranchiseName"],
                            "League": era["League"], "W": live["W"], "L": live["L"], "PCT": live["PCT"],
                            "GB": live["GB"], "Finish": live.get("Finish"), "InProgress": True,
                            "RS": live["RS"], "RA": live["RA"],
                            "Owner": live.get("Owner"), "OwnerSlug": live.get("OwnerSlug"),
                        })
                    else:
                        franchise_seasons.append({
                            "Season": season, "TeamAbbr": era["Abbr"], "TeamName": era["FranchiseName"],
                            "League": era["League"], "W": None, "L": None, "PCT": None, "GB": None,
                            "Finish": None, "InProgress": False,
                        })

        # Per-season extras: postseason result and the top WAR player (non-prospect).
        total_w = total_l = 0
        playoffs = pennants = titles = 0
        franchise_games = 0
        for fs in franchise_seasons:
            season, abbr = fs["Season"], fs["TeamAbbr"]
            if fs.get("W") is not None:
                total_w += int(fs["W"])
                total_l += int(fs["L"])
                franchise_games += int(fs["W"]) + int(fs["L"])
            if not fs.get("Owner"):
                fs["Owner"] = owners_by_fid.get(fid, "")
                fs["OwnerSlug"] = slugify_manager(fs["Owner"]) if fs["Owner"] else ""
            ws = ws_by_season.get(season)
            fs["Playoffs"] = ""
            ws_teams = [t["team"] for t in (ws.get("teams") or [ws.get("winner"), ws.get("loser")]) if t] if ws else []
            if ws and abbr in ws_teams:
                playoffs += 1
                if not ws.get("winner"):
                    fs["Playoffs"] = "World's Championship (in progress)"
                elif ws["winner"]["team"] == abbr:
                    titles += 1
                    fs["Playoffs"] = "Won World's Championship"
                else:
                    fs["Playoffs"] = "Lost World's Championship"
            if not fs.get("InProgress") and str(fs.get("Finish") or "").startswith("1 of"):
                pennants += 1
            best = None
            for r in all_batting.get(season, []) + all_pitching.get(season, []):
                if r["Team"] != abbr or not _not_prospect(r):
                    continue
                w = _f(r.get("WAR"))
                if best is None or w > best[0]:
                    best = (w, r)
            fs["TopPlayer"] = ({"PlayerID": best[1]["PlayerID"], "Player": best[1]["Player"], "WAR": best[0]}
                               if best and str(best[1].get("WAR") or "").strip() else None)

        # Gather non-prospect rows for this franchise across every era.
        bat_rows = [r for s_ in seasons for r in all_batting[s_] if r["Team"] in era_abbrs and _not_prospect(r)]
        pit_rows = [r for s_ in seasons for r in all_pitching[s_] if r["Team"] in era_abbrs and _not_prospect(r)]
        fld_rows = [r for s_ in seasons for r in all_fielding[s_] if r["Team"] in era_abbrs and _not_prospect(r)]

        def _entries(rows, line_fn, career):
            groups = defaultdict(list)
            for r in rows:
                key = r["PlayerID"] if career else (r["PlayerID"], r.get("SN") or r.get("Season"))
                groups[key].append(r)
            out = []
            for key, grp in groups.items():
                yrs = [g.get("SN") or g.get("Season") for g in grp]
                out.append({"pid": grp[0]["PlayerID"], "name": grp[0]["Player"],
                            "last": grp[0].get("LastName") or grp[0]["Player"],
                            "years": _years_label(yrs), "line": line_fn(grp),
                            "q": None if career else season_q.get(int(yrs[0]))})
            return out

        # Qualifiers follow the site's existing conventions (3.1 PA and 1 IP per team game).
        # Single season: scaled to that season's team games. Career: one full season's
        # worth (the franchise's longest season), so the career lists aren't limited to
        # only the players who were full-time in every season on record.
        # Fielding rate stats are judged on innings at the position: 6 innings per team
        # game (two-thirds of the team's innings), 4.5 at C (one half), 1 at P (the
        # pitching qualifier); "All Positions" uses the 6-inning standard.
        season_games = [int(fs["W"]) + int(fs["L"]) for fs in franchise_seasons if fs.get("W") is not None]
        def _q(g):
            return {"G": g, "PA": round(3.1 * g), "IP": g, "DEC": max(1, round(g / 10)),
                    "INN": round(6 * g), "CATCH": max(1, round(g / 4))}
        season_q = {int(fs["Season"]): _q(int(fs["W"]) + int(fs["L"]))
                    for fs in franchise_seasons if fs.get("W") is not None}
        max_season_games = max(season_games, default=0)
        career_q = _q(max_season_games)
        single_q = _q(max_season_games)

        FIELD_POSITIONS = [("ALL", "All Positions", 6.0), ("P", "Pitcher", 1.0), ("C", "Catcher", 4.5),
                           ("1B", "First Base", 6.0), ("2B", "Second Base", 6.0), ("3B", "Third Base", 6.0),
                           ("SS", "Shortstop", 6.0), ("LF", "Left Field", 6.0), ("CF", "Center Field", 6.0),
                           ("RF", "Right Field", 6.0)]

        def _fld_sets(career):
            out = []
            for pos, plabel, mult in FIELD_POSITIONS:
                rows_p = fld_rows if pos == "ALL" else [r for r in fld_rows if r.get("Pos") == pos]
                ents = _entries(rows_p, _fld_line, career)
                for e in ents:
                    base = e["q"] or career_q
                    e["q"] = dict(base, INN=round(mult * base["G"]))
                cats = FLD_CATS if pos in ("ALL", "C") else [c for c in FLD_CATS if c[0] not in ("CCS", "CSP")]
                out.append({"pos": pos, "label": plabel, "cats": _rank_table(ents, cats, career_q),
                            "inn_min": round(mult * (career_q["G"]))})
            return out

        leaders = [
            {"id": "bat", "title": "Batting", "sets": [
                {"id": "career", "label": "Career", "positions": [{"pos": "ALL", "cats": _rank_table(_entries(bat_rows, _bat_line, True), BAT_CATS, career_q)}]},
                {"id": "season", "label": "Single Season", "positions": [{"pos": "ALL", "cats": _rank_table(_entries(bat_rows, _bat_line, False), BAT_CATS, single_q)}]},
            ]},
            {"id": "pit", "title": "Pitching", "sets": [
                {"id": "career", "label": "Career", "positions": [{"pos": "ALL", "cats": _rank_table(_entries(pit_rows, _pit_line, True), PIT_CATS, career_q)}]},
                {"id": "season", "label": "Single Season", "positions": [{"pos": "ALL", "cats": _rank_table(_entries(pit_rows, _pit_line, False), PIT_CATS, single_q)}]},
            ]},
            {"id": "fld", "title": "Fielding", "positions": [(p, l) for p, l, _ in FIELD_POSITIONS], "sets": [
                {"id": "career", "label": "Career", "positions": _fld_sets(True)},
                {"id": "season", "label": "Single Season", "positions": _fld_sets(False)},
            ]},
        ]
        fld_cat_list = [(c[0], c[1]) for c in FLD_CATS]

        cities = []
        for e in eras:
            if e["City"] not in cities:
                cities.append(e["City"])
        played = [fs for fs in franchise_seasons if fs.get("W") is not None]
        summary = {
            "cities": cities,
            "first": min((fs["Season"] for fs in franchise_seasons), default=None),
            "last": max((fs["Season"] for fs in franchise_seasons), default=None),
            "nseasons": len(franchise_seasons),
            "W": total_w, "L": total_l,
            "PCT": (total_w / (total_w + total_l)) if (total_w + total_l) else 0.0,
            "playoffs": playoffs, "pennants": pennants, "titles": titles,
            "in_progress": any(fs.get("InProgress") for fs in franchise_seasons),
            "owner": owners_by_fid.get(fid, ""),
            "owner_slug": slugify_manager(owners_by_fid.get(fid, "")) if owners_by_fid.get(fid) else "",
            "played": len(played),
        }
        write(f"teams/{current['Abbr']}/index.html", "team_index.html",
              team=current, seasons=list(reversed(franchise_seasons)), eras=eras,
              summary=summary, leaders=leaders, career_q=career_q, single_q=single_q)

    # --- Player pages ---
    players = defaultdict(lambda: {"batting": [], "pitching": [], "postseason_batting": [], "postseason_pitching": [], "postseason_fielding": [], "fielding": [], "name": None, "last_name": None, "bats": None, "throws": None})
    for season in seasons:
        for row in all_batting[season]:
            pid = row["PlayerID"]
            players[pid]["batting"].append(row)
            players[pid]["name"] = row["Player"]
            players[pid]["last_name"] = row.get("LastName")
            players[pid]["bats"] = row.get("B")
        for row in all_pitching[season]:
            pid = row["PlayerID"]
            players[pid]["pitching"].append(row)
            players[pid]["name"] = row["Player"]
            players[pid]["last_name"] = row.get("LastName")
            players[pid]["throws"] = row.get("T")
        for row in all_ps_batting[season]:
            pid = row["PlayerID"]
            players[pid]["postseason_batting"].append(row)
            players[pid]["name"] = row["Player"]
            players[pid]["last_name"] = row.get("LastName")
        for row in all_ps_fielding.get(season, []):
            if row["PlayerID"] in players:
                players[row["PlayerID"]]["postseason_fielding"].append(row)
        for row in all_ps_pitching[season]:
            pid = row["PlayerID"]
            players[pid]["postseason_pitching"].append(row)
            players[pid]["name"] = row["Player"]
            players[pid]["last_name"] = row.get("LastName")
        for row in all_fielding[season]:
            pid = row["PlayerID"]
            players[pid]["fielding"].append(row)
            players[pid]["name"] = row["Player"]
            players[pid]["last_name"] = row.get("LastName")

    # --- All-Star selections ---
    name_to_pid = {}
    dupe_names = set()
    for pid, pdata in players.items():
        nm = pdata["name"]
        if nm in name_to_pid and name_to_pid[nm] != pid:
            dupe_names.add(nm)
        name_to_pid[nm] = pid
    if dupe_names:
        print(f"WARNING: duplicate player display names, All-Star matching may be ambiguous: {sorted(dupe_names)}")

    # --- Placeholder pages for drafted players with no stats yet (e.g. incoming rookies) ---
    NAME_ALIASES = {
        "Charlie Bassett": "Charley Bassett",
        "Thomas Esterbrook": "Dude Esterbrook",
    }

    def resolve_player_name(name):
        name = NAME_ALIASES.get(name, name)
        return name_to_pid.get(name)

    placeholder_count = 0
    for draft_path in sorted(glob.glob(os.path.join(DATA_DIR, "*", "draft.csv"))):
        for row in load_csv(draft_path):
            raw_name = row["Player"].strip()
            name = NAME_ALIASES.get(raw_name, raw_name)
            if name in name_to_pid:
                continue
            # Draft names are "First Last"; build the ID the same way real stat rows ("Last, First") do,
            # so the page keeps its URL once the player's first stats are imported.
            _first, _, _last = name.partition(" ")
            base_pid = slugify_player_id(f"{_last}, {_first}" if _last else name)
            pid = base_pid
            n = 2
            while pid in players:
                pid = base_pid[:-2] + f"{n:02d}"
                n += 1
            players[pid]["name"] = name
            players[pid]["is_placeholder"] = True
            name_to_pid[name] = pid
            placeholder_count += 1
    if placeholder_count:
        print(f"NOTE: created {placeholder_count} placeholder player page(s) for drafted players with no stats yet.")

    # --- Player photos (optional; public-domain images only) ---
    photos_path = os.path.join(DATA_DIR, "photos.csv")
    photo_count = 0
    if os.path.exists(photos_path):
        for row in load_csv(photos_path):
            name = display_name(row["Player"])
            pid = name_to_pid.get(name)
            if not pid:
                print(f"NOTE: Photo for '{row['Player']}' has no matching player page -- skipped.")
                continue
            players[pid]["photo_url"] = row["PhotoURL"]
            players[pid]["photo_credit"] = row["PhotoCredit"]
            players[pid]["photo_credit_url"] = row["PhotoCreditURL"]
            photo_count += 1
    if photo_count:
        print(f"NOTE: attached {photo_count} player photo(s).")

    for pid in players:
        players[pid]["allstar_seasons"] = []

    for season in seasons:
        allstar_path = os.path.join(DATA_DIR, str(season), "allstars.csv")
        if not os.path.exists(allstar_path):
            continue
        for row in load_csv(allstar_path):
            nm = row["Player"].strip()
            pid = name_to_pid.get(nm)
            if not pid:
                print(f"WARNING: All-Star '{nm}' ({season}) not found among loaded players -- check spelling.")
                continue
            players[pid]["allstar_seasons"].append({
                "Season": row["Season"], "League": row["League"],
                "Pos": row["Pos"], "Team": row["Team"],
            })

    # --- Awards ---
    AWARD_ORDER = ["MVP", "Champion Hurler", "Rookie of the Year", "Fireman", "Silver Slugger", "Gold Glove"]
    AWARD_DISPLAY = {
        "MVP": "Most Valuable Player",
        "Champion Hurler": "Champion Hurler Award",
        "Rookie of the Year": "Rookie of the Year",
        "Fireman": "Fireman Award",
        "Silver Slugger": "Silver Slugger Award",
        "Gold Glove": "Gold Glove Award",
    }
    AWARD_TYPE = {
        "MVP": "voting", "Champion Hurler": "voting", "Rookie of the Year": "voting", "Fireman": "voting",
        "Silver Slugger": "position", "Gold Glove": "position",
    }
    POSITION_ORDER = ["P", "C", "1B", "2B", "3B", "SS", "LF", "CF", "RF", "OF"]

    for pid in players:
        players[pid]["awards_won"] = []

    awards_by_season = {}
    for season in seasons:
        awards_path = os.path.join(DATA_DIR, str(season), "awards.csv")
        season_awards = []
        if os.path.exists(awards_path):
            raw_rows = load_csv(awards_path)
            by_award = defaultdict(list)
            for row in raw_rows:
                row["PlayerID"] = name_to_pid.get(row["Player"].strip())
                if not row["PlayerID"]:
                    print(f"WARNING: Award entry '{row['Player']}' ({season}, {row['Award']}) not found among loaded players -- check spelling.")
                by_award[row["Award"]].append(row)

            for award_key in AWARD_ORDER:
                rows = by_award.get(award_key, [])
                if not rows:
                    continue  # skip awards with no entries this season
                nl_rows = [r for r in rows if r["League"] == "NL"]
                aa_rows = [r for r in rows if r["League"] == "AA"]
                if AWARD_TYPE[award_key] == "voting":
                    nl_rows.sort(key=lambda r: int(r["Rank"]))
                    aa_rows.sort(key=lambda r: int(r["Rank"]))
                else:
                    nl_rows.sort(key=lambda r: POSITION_ORDER.index(r["Pos"]) if r["Pos"] in POSITION_ORDER else 99)
                    aa_rows.sort(key=lambda r: POSITION_ORDER.index(r["Pos"]) if r["Pos"] in POSITION_ORDER else 99)
                season_awards.append({
                    "key": award_key,
                    "display": AWARD_DISPLAY[award_key],
                    "type": AWARD_TYPE[award_key],
                    "nl_rows": nl_rows,
                    "aa_rows": aa_rows,
                })
                # winner badges: rank 1 for voting awards; every row for position awards (each is already a sole winner)
                for row in rows:
                    if int(row["Rank"]) == 1 and row["PlayerID"]:
                        label = f"{season} {row['League']} {AWARD_DISPLAY[award_key]}"
                        if AWARD_TYPE[award_key] == "position":
                            label += f" ({row['Pos']})"
                        players[row["PlayerID"]]["awards_won"].append({"Season": season, "Label": label})
        awards_by_season[season] = season_awards

    # --- Postseason data (loaded early so World Series MVP badge is ready before player pages render) ---
    postseason_by_season = {}
    for season in seasons:
        ps_path = os.path.join(DATA_DIR, str(season), "postseason.json")
        if not os.path.exists(ps_path):
            continue
        with open(ps_path, encoding="utf-8") as f:
            series = json.load(f)
        mvp = series.get("mvp")
        if mvp:
            mvp_pid = name_to_pid.get(mvp["player"])
            if mvp_pid:
                label = f"{season} World's Championship Series MVP"
                players[mvp_pid]["awards_won"].append({"Season": season, "Label": label})
                mvp["pid"] = mvp_pid
            else:
                print(f"WARNING: World Series MVP '{mvp['player']}' ({season}) not found among loaded players -- check spelling.")
        postseason_by_season[season] = series

    # --- Transactions (draft picks + trades; loaded early so player pages can show them) ---
    for pid in players:
        players[pid]["draft_picks"] = []
        players[pid]["trades"] = []

    draft_by_season = defaultdict(list)
    trades_by_season = defaultdict(list)

    for draft_path in sorted(glob.glob(os.path.join(DATA_DIR, "*", "draft.csv"))):
        for row in load_csv(draft_path):
            row["Season"] = int(row["Season"])
            row["Round"] = int(row["Round"])
            row["Pick"] = int(row["Pick"])
            pid = resolve_player_name(row["Player"])
            row["PlayerID"] = pid
            team = teams_by_abbr.get(row["TeamAbbr"])
            row["TeamName"] = team["FranchiseName"] if team else row["TeamAbbr"]
            draft_by_season[row["Season"]].append(row)
            if pid:
                players[pid]["draft_picks"].append(row)
            else:
                print(f"NOTE: Draft pick for '{row['Player']}' ({row['Season']}) has no matching player page -- shown as plain text.")

    for trades_path in sorted(glob.glob(os.path.join(DATA_DIR, "*", "trades.csv"))):
        for row in load_csv(trades_path):
            row["Season"] = int(row["Season"])
            pid = resolve_player_name(row["Player"])
            row["PlayerID"] = pid
            from_team = teams_by_abbr.get(row["FromTeamAbbr"])
            to_team = teams_by_abbr.get(row["ToTeamAbbr"])
            row["FromTeamName"] = from_team["FranchiseName"] if from_team else row["FromTeamAbbr"]
            row["ToTeamName"] = to_team["FranchiseName"] if to_team else row["ToTeamAbbr"]
            trades_by_season[row["Season"]].append(row)
            if pid:
                players[pid]["trades"].append(row)
            else:
                print(f"WARNING: Trade involving '{row['Player']}' ({row['Season']}) not found among loaded players -- check spelling.")

    for season_key in draft_by_season:
        draft_by_season[season_key].sort(key=lambda r: (r["Round"], r["Pick"]))

    # --- Narrative draft-day trades (multi-asset trades involving picks + players) ---
    TEAM_LINK_ALIASES = {
        "Baltimore Orioles": "BLN", "Orioles": "BLN",
        "Brooklyn Grays": "BRO", "Grays": "BRO",
        "Cincinnati Red Stockings": "CIN", "Red Stockings": "CIN",
        "Louisville Colonels": "LOU", "Colonels": "LOU",
        "Philadelphia Athletics": "PAT", "Athletics": "PAT",
        "St. Louis Browns": "STL", "Browns": "STL",
        "Boston Beaneaters": "BSN", "Beaneaters": "BSN",
        "Chicago White Stockings": "CHC", "White Stockings": "CHC",
        "Cleveland Blues": "CLV", "Blues": "CLV",
        "Detroit Wolverines": "DTN", "Wolverines": "DTN",
        "New York Giants": "NYG", "Giants": "NYG",
        "Philadelphia Quakers": "PHI", "Quakers": "PHI",
        "Pittsburgh Alleghenys": "PIT", "Alleghenys": "PIT",
    }
    TRADE_NAME_ALIASES = {"Charlie Radbourne": "Charley Radbourn"}

    _team_pattern = re.compile("|".join(re.escape(k) for k in sorted(TEAM_LINK_ALIASES, key=len, reverse=True)))

    def _team_sub(m):
        name = m.group(0)
        abbr = TEAM_LINK_ALIASES[name]
        return f'<a href="../teams/{hub_abbr.get(abbr, abbr)}/index.html">{name}</a>'

    all_player_names = sorted(set(name_to_pid) | set(TRADE_NAME_ALIASES), key=len, reverse=True)
    _player_pattern = re.compile("|".join(re.escape(n) for n in all_player_names)) if all_player_names else None

    def linkify_trade_text(text):
        matched_pids = []

        def player_sub(m):
            name = m.group(0)
            pid = name_to_pid.get(TRADE_NAME_ALIASES.get(name, name))
            if not pid:
                print(f"NOTE: Trade text mentions '{name}' -- no matching player page, left as plain text.")
                return name
            matched_pids.append(pid)
            return f'<a href="../players/{pid}.html">{name}</a>'

        text = _team_pattern.sub(_team_sub, text)
        if _player_pattern:
            text = _player_pattern.sub(player_sub, text)
        return text, matched_pids

    for pid in players:
        players[pid]["trade_mentions"] = []

    pick_trades_by_season = {}
    for pt_path in sorted(glob.glob(os.path.join(DATA_DIR, "*", "pick_trades.json"))):
        season = int(os.path.basename(os.path.dirname(pt_path)))
        with open(pt_path, encoding="utf-8") as f:
            raw_trades = json.load(f)
        linked_list = []
        for t in raw_trades:
            html, matched_pids = linkify_trade_text(t)
            linked_list.append(html)
            for pid in set(matched_pids):
                players[pid]["trade_mentions"].append({"season": season, "html": html})
        pick_trades_by_season[season] = linked_list



    def build_display_rows(rows, totals_fn):
        """Group a player's rows by season; when a season has stints with more than
        one team (a mid-season trade), insert a bold combined '2TM'-style row BEFORE
        the individual stints (which follow in the order he played for each team),
        matching Baseball-Reference's convention for split seasons."""
        from itertools import groupby
        rows_sorted = sorted(rows, key=lambda r: int(r["SN"]))
        display = []
        for season, group in groupby(rows_sorted, key=lambda r: r["SN"]):
            group = list(group)
            if len(group) > 1:
                combined = totals_fn(group)
                combined["SN"] = season
                combined["Team"] = f"{len(group)}TM"
                combined["_combined"] = True
                display.append(combined)
            display.extend(group)
        return display

    from player_extras import LeagueContext, POS_NAME
    _ctx = LeagueContext(DATA_DIR, seasons, name_fn=display_name)
    for pid, pdata in players.items():
        # Within a season, list a traded player's stints chronologically: the team he was
        # traded away from comes before the team he was traded to.
        _from_teams = {(int(t["Season"]), t["FromTeamAbbr"]) for t in pdata.get("trades", [])}
        _stint_key = lambda r: (int(r["SN"]), 0 if (int(r["SN"]), r["Team"]) in _from_teams else 1)
        batting_rows = sorted(pdata["batting"], key=_stint_key)
        pitching_rows = sorted(pdata["pitching"], key=_stint_key)
        ps_batting_rows = sorted(pdata["postseason_batting"], key=lambda r: int(r["SN"]))
        ps_pitching_rows = sorted(pdata["postseason_pitching"], key=lambda r: int(r["SN"]))
        _PO2 = ["P", "C", "1B", "2B", "3B", "SS", "LF", "CF", "RF"]
        ps_fielding_rows = sorted(pdata.get("postseason_fielding", []),
                                  key=lambda r: (int(r["SN"]), _PO2.index(r["Pos"]) if r["Pos"] in _PO2 else 99))

        batting_career = compute_batting_totals(batting_rows)
        pitching_career = compute_pitching_totals(pitching_rows)
        ps_batting_career = compute_batting_totals(ps_batting_rows)
        ps_pitching_career = compute_pitching_totals(ps_pitching_rows)

        pdata["batting_career"] = batting_career
        pdata["pitching_career"] = pitching_career
        pdata["teams"] = sorted(set(r["Team"] for r in batting_rows) | set(r["Team"] for r in pitching_rows))

        # Franchise-grouped career splits (relocations like DTN->CLV collapsed to the
        # current abbr via hub_abbr), ordered by descending playing time -- used both
        # for the "Team(s)" column on the Career Leaders page and for the per-franchise
        # breakdown rows shown under the career totals on this player's own page.
        batting_franchise_groups = group_rows_by_franchise(batting_rows, _pa_weight)
        pitching_franchise_groups = group_rows_by_franchise(pitching_rows, _ip_weight)
        pdata["teams_by_pa"] = [g["franchise"] for g in batting_franchise_groups]
        pdata["teams_by_ip"] = [g["franchise"] for g in pitching_franchise_groups]

        batting_by_franchise = []
        if len(batting_franchise_groups) > 1:
            for g in batting_franchise_groups:
                tot = compute_batting_totals(g["rows"])
                tot["Franchise"] = g["franchise"]
                tot["Years"] = len(g["years"])
                batting_by_franchise.append(tot)

        pitching_by_franchise = []
        if len(pitching_franchise_groups) > 1:
            for g in pitching_franchise_groups:
                tot = compute_pitching_totals(g["rows"])
                tot["Franchise"] = g["franchise"]
                tot["Years"] = len(g["years"])
                pitching_by_franchise.append(tot)

        allstar_seasons = sorted(pdata.get("allstar_seasons", []), key=lambda a: int(a["Season"]))
        allstar_years = [a["Season"] for a in allstar_seasons]
        awards_won = sorted(pdata.get("awards_won", []), key=lambda a: int(a["Season"]))
        # Collapse repeat wins into one line per award (league + position kept distinct):
        # "2x AA Most Valuable Player (1885, 1886)", like the All-Star line.
        _grouped = {}
        for a in awards_won:
            name = a["Label"][len(str(a["Season"])) + 1:] if a["Label"].startswith(f'{a["Season"]} ') else a["Label"]
            name = re.sub(r" \(([^()]+)\)$", r", \1", name)  # "Gold Glove Award (2B)" -> "Gold Glove Award, 2B"
            _grouped.setdefault(name, []).append(a["Season"])
        awards_won = [{"Name": n, "Count": len(ys), "Years": ys,
                       "Label": (f"{len(ys)}\u00d7 " if len(ys) > 1 else "") + f"{n} ({', '.join(str(y) for y in ys)})"}
                      for n, ys in _grouped.items()]
        old_trades = sorted(pdata.get("trades", []), key=lambda t: t["Season"])
        draft_picks = sorted(pdata.get("draft_picks", []), key=lambda d: d["Season"])
        trade_mentions = sorted(pdata.get("trade_mentions", []), key=lambda t: t["season"])

        # Fallback for old simple trades.csv entries not covered by a narrative trade
        # mention in that same season (keeps players like Jim McCormick from losing
        # their only trade record).
        narrative_seasons = set(t["season"] for t in trade_mentions)
        trade_entries = list(trade_mentions)
        for t in old_trades:
            if t["Season"] in narrative_seasons:
                continue
            html = (f'Traded by <a href="../teams/{hub_abbr.get(t["FromTeamAbbr"], t["FromTeamAbbr"])}/index.html">{t["FromTeamName"]}</a> to the '
                    f'<a href="../teams/{hub_abbr.get(t["ToTeamAbbr"], t["ToTeamAbbr"])}/index.html">{t["ToTeamName"]}</a>.')
            trade_entries.append({"season": t["Season"], "html": html})

        # Interleave by season: draft pick(s) for a season, then trade(s) for that season.
        tx_seasons = sorted(set(d["Season"] for d in draft_picks) | set(e["season"] for e in trade_entries))
        transactions = []
        for s in tx_seasons:
            for d in draft_picks:
                if d["Season"] == s:
                    transactions.append({"kind": "draft", "data": d})
            for e in trade_entries:
                if e["season"] == s:
                    transactions.append({"kind": "trade", "html": e["html"], "season": s})

        batting_display_rows = build_display_rows(batting_rows, compute_batting_totals)
        pitching_display_rows = build_display_rows(pitching_rows, compute_pitching_totals)

        # --- Fielding: season-by-season rows plus one career-totals row per position ---
        # Scorebook order: P, C, 1B, 2B, 3B, SS, LF, CF, RF (anything else after).
        _FLD_ORDER = ["P", "C", "1B", "2B", "3B", "SS", "LF", "CF", "RF", "OF", "DH"]
        _pos_rank = lambda p: _FLD_ORDER.index(p) if p in _FLD_ORDER else len(_FLD_ORDER)
        _fld_stint = lambda r: 0 if (int(r["Season"]), r["Team"]) in _from_teams else 1
        fielding_rows_for_player = sorted(
            pdata.get("fielding", []),
            key=lambda r: (int(r["Season"]), _pos_rank(r["Pos"]), _fld_stint(r)))
        fielding_by_pos = defaultdict(list)
        for r in fielding_rows_for_player:
            fielding_by_pos[r["Pos"]].append(r)

        def compute_fielding_totals(rows):
            sums = defaultdict(float)
            for r in rows:
                for k in ["GP", "GS", "Inn", "E", "PO", "A", "DP", "GoodPlays", "PoorPlays", "SB", "CS", "PB", "PK"]:
                    sums[k] += float(r.get(k) or 0)
            totals = dict(sums)
            for k in ["GP", "GS", "E", "PO", "A", "DP", "GoodPlays", "PoorPlays", "SB", "CS", "PB", "PK"]:
                totals[k] = int(totals[k])
            if len(rows) == 1:
                totals["FPct"] = float(rows[0]["FPct"])
                totals["CERA"] = float(rows[0]["CERA"])
                totals["RF"] = float(rows[0]["RF"])
            else:
                chances = sums["PO"] + sums["A"] + sums["E"]
                totals["FPct"] = (sums["PO"] + sums["A"]) / chances if chances else 0.0
                totals["CERA"] = (sum(float(r.get("CERA") or 0) * float(r.get("Inn") or 0) for r in rows) / sums["Inn"]) if sums["Inn"] else 0.0
                totals["RF"] = 9 * (sums["PO"] + sums["A"]) / sums["Inn"] if sums["Inn"] else 0.0
            return totals

        fielding_career_by_pos = {pos: compute_fielding_totals(fielding_by_pos[pos])
                                  for pos in sorted(fielding_by_pos, key=_pos_rank)}

        # Display rows: per season, per position (scorebook order); when a player played a
        # position for more than one team that season, a bold combined 'nTM' line comes
        # first, then each team's line in the order he played for them.
        fielding_display_rows = []
        from itertools import groupby as _gb
        for (_sn, _pos), _grp in _gb(fielding_rows_for_player, key=lambda r: (r["Season"], r["Pos"])):
            _grp = list(_grp)
            if len(_grp) > 1:
                _c = compute_fielding_totals(_grp)
                _c.update({"Season": _sn, "Pos": _pos, "Team": f"{len(_grp)}TM", "_combined": True})
                fielding_display_rows.append(_c)
            fielding_display_rows.extend(_grp)

        # Position summary for the subtitle line, ordered by total innings at each
        # position (career, most-played first) -- e.g. "SS-CF".
        position_summary = "-".join(
            pos for pos, _ in sorted(
                fielding_career_by_pos.items(), key=lambda kv: kv[1]["Inn"], reverse=True
            )
        )

        # Pitchers (primary career position P, or pitching-only with no fielding rows)
        # get their Pitching section shown before Batting on the player page.
        _first_pos = position_summary.split("-")[0] if position_summary else ""
        is_pitcher = _first_pos == "P" or (not position_summary and bool(pitching_rows))

        # --- Current team (header line): most recent trade destination if the trade is in/after
        # the player's latest stat season; otherwise the single team he played for that season.
        # Only shown for players active in the most recent season.
        current_team = None
        stat_seasons = [int(r["SN"]) for r in batting_rows + pitching_rows] + [int(r["Season"]) for r in fielding_rows_for_player]
        if stat_seasons and max(stat_seasons) == last_stat_season:
            latest = max(stat_seasons)
            # Trades flagged Pending (e.g. agreed during the postseason) don't move the player yet.
            later_trades = [t for t in pdata.get("trades", []) if int(t["Season"]) >= latest and not t.get("Pending")]
            cur_abbr = None
            if later_trades:
                cur_abbr = later_trades[-1]["ToTeamAbbr"]
            else:
                season_teams = {r["Team"] for r in batting_rows + pitching_rows if int(r["SN"]) == latest}
                season_teams |= {r["Team"] for r in fielding_rows_for_player if int(r["Season"]) == latest}
                if len(season_teams) == 1:
                    cur_abbr = next(iter(season_teams))
            if cur_abbr:
                tinfo = teams_by_abbr.get(cur_abbr)
                current_team = {"abbr": hub_abbr.get(cur_abbr, cur_abbr),
                                "name": tinfo["FranchiseName"] if tinfo else cur_abbr}

        # Re-drafted after his last stat season (e.g. a new rookie card for a player already in the league):
        # the drafting team takes over, then any trade since that draft.
        _later_drafts = [d for d in pdata.get("draft_picks", []) if stat_seasons and d["Season"] > max(stat_seasons)]
        if _later_drafts:
            dp = sorted(_later_drafts, key=lambda d: d["Season"])[-1]
            cur_abbr = dp["TeamAbbr"]
            moves = [t for t in pdata.get("trades", []) if int(t["Season"]) >= dp["Season"] and not t.get("Pending")]
            if moves:
                cur_abbr = moves[-1]["ToTeamAbbr"]
            tinfo = teams_by_abbr.get(cur_abbr)
            current_team = {"abbr": hub_abbr.get(cur_abbr, cur_abbr),
                            "name": tinfo["FranchiseName"] if tinfo else cur_abbr}
        if current_team is None and not stat_seasons and pdata.get("draft_picks"):
            # Drafted player with no stats yet: drafting team, unless a later trade moved him.
            dp = sorted(pdata["draft_picks"], key=lambda d: d["Season"])[-1]
            cur_abbr = dp["TeamAbbr"]
            moves = [t for t in pdata.get("trades", []) if int(t["Season"]) >= dp["Season"] and not t.get("Pending")]
            if moves:
                cur_abbr = moves[-1]["ToTeamAbbr"]
            tinfo = teams_by_abbr.get(cur_abbr)
            current_team = {"abbr": hub_abbr.get(cur_abbr, cur_abbr),
                            "name": tinfo["FranchiseName"] if tinfo else cur_abbr}

        extras = _ctx.player(pdata["name"], pdata["name"], batting_rows, pitching_rows, fielding_rows_for_player,
                             pdata.get("trades", []), is_pitcher)
        _ctx.enrich_fielding(fielding_display_rows, extras["bio"])
        _pos_main = [p for p in position_summary.split("-") if p][:3]
        _pw = [POS_NAME.get(p, p) for p in _pos_main]
        extras["position_words"] = (", ".join(_pw[:-1]) + " and " + _pw[-1]) if len(_pw) > 1 else "".join(_pw)
        write(f"players/{pid}.html", "player.html", x=extras,
              player_name=pdata["name"], bats=pdata["bats"], throws=pdata["throws"],
              position_summary=position_summary,
              photo_url=pdata.get("photo_url"), photo_credit=pdata.get("photo_credit"),
              photo_credit_url=pdata.get("photo_credit_url"),
              batting_rows=batting_display_rows, pitching_rows=pitching_display_rows,
              batting_career=batting_career, pitching_career=pitching_career,
              batting_by_franchise=batting_by_franchise, pitching_by_franchise=pitching_by_franchise,
              allstar_count=len(allstar_years), allstar_years=allstar_years,
              awards_won=awards_won,
              ps_batting_rows=ps_batting_rows, ps_pitching_rows=ps_pitching_rows, ps_fielding_rows=ps_fielding_rows,
              ps_batting_career=ps_batting_career, ps_pitching_career=ps_pitching_career,
              fielding_rows=fielding_display_rows, fielding_career_by_pos=fielding_career_by_pos,
              transactions=transactions, current_team=current_team, is_pitcher=is_pitcher,
              is_placeholder=pdata.get("is_placeholder", False))

    # --- WAR explanation page ---
    write("war-explained.html", "war_explained.html")

    # --- League leaders pages ---
    def top_n(rows, key_field, n=10, reverse=True, min_field=None, min_value=0):
        pool = rows
        if min_field:
            pool = [r for r in pool if float(r.get(min_field) or 0) >= min_value]
        pool = [r for r in pool if r.get(key_field) not in (None, "")]
        pool_sorted = sorted(pool, key=lambda r: _ip_outs(r[key_field]) if key_field == "IP" else float(r[key_field]), reverse=reverse)
        return pool_sorted[:n]

    def fmt_rows(rows, key_field, fmt):
        out = []
        for r in rows:
            r2 = dict(r)
            r2["display"] = _ip_str(_ip_outs(r[key_field])) if key_field == "IP" else fmt.format(float(r[key_field]))
            out.append(r2)
        return out

    write("leaders/index.html", "leaders_index.html", seasons=seasons)
    season_qual = {}  # season -> (min AB, min IP) for that season's rate-stat qualifiers

    for season in seasons:
        batting_rows = all_batting[season]
        pitching_rows = all_pitching[season]

        # season length proxy from standings (W+L), used for qualifying thresholds.
        # Fall back to live-computed records (schedule.csv) for in-progress seasons
        # that don't have a final standings.csv yet, so the qualifier scales with
        # actual games played instead of defaulting to a full 162-game season.
        srows = all_standings[season]
        if srows:
            team_games = max((int(r["W"]) + int(r["L"]) for r in srows), default=162)
        else:
            live_games = [rec["W"] + rec["L"] for (abbr, s), rec in live_standings_by_season_team.items() if s == season]
            team_games = max(live_games, default=162)
        min_ab = int(round(3.1 * team_games))
        min_ip = team_games  # 1.0 * team games, B-Ref convention
        season_qual[season] = (min_ab, min_ip)

        _tb_rows = []
        for _r in batting_rows:
            _r2 = dict(_r)
            _r2["TB"] = sum(float(_r.get(k) or 0) * m for k, m in (("H", 1), ("2B", 1), ("3B", 2), ("HR", 3)))
            _tb_rows.append(_r2)
        batting_categories = [
            {"label": "AVG", "rows": fmt_rows(top_n(batting_rows, "AVG", min_field="AB", min_value=min_ab), "AVG", "{:.3f}")},
            {"label": "HR", "rows": fmt_rows(top_n(batting_rows, "HR"), "HR", "{:.0f}")},
            {"label": "RBI", "rows": fmt_rows(top_n(batting_rows, "RBI"), "RBI", "{:.0f}")},
            {"label": "Runs", "rows": fmt_rows(top_n(batting_rows, "R"), "R", "{:.0f}")},
            {"label": "Hits", "rows": fmt_rows(top_n(batting_rows, "H"), "H", "{:.0f}")},
            {"label": "SB", "rows": fmt_rows(top_n(batting_rows, "SB"), "SB", "{:.0f}")},
            {"label": "OPS", "rows": fmt_rows(top_n(batting_rows, "OPS", min_field="AB", min_value=min_ab), "OPS", "{:.3f}")},
            {"label": "WAR", "rows": fmt_rows(top_n(batting_rows, "WAR"), "WAR", "{:.1f}")},
            {"label": "OBP", "rows": fmt_rows(top_n(batting_rows, "OBP", min_field="AB", min_value=min_ab), "OBP", "{:.3f}")},
            {"label": "SLG", "rows": fmt_rows(top_n(batting_rows, "SLG", min_field="AB", min_value=min_ab), "SLG", "{:.3f}")},
            {"label": "Total Bases", "rows": fmt_rows(top_n(_tb_rows, "TB"), "TB", "{:.0f}")},
            {"label": "Doubles", "rows": fmt_rows(top_n(batting_rows, "2B"), "2B", "{:.0f}")},
            {"label": "Triples", "rows": fmt_rows(top_n(batting_rows, "3B"), "3B", "{:.0f}")},
            {"label": "Walks", "rows": fmt_rows(top_n(batting_rows, "BB"), "BB", "{:.0f}")},
        ]
        for _c, _k in zip(batting_categories, ["AVG", "HR", "RBI", "R", "H", "SB", "OPS", "WAR", "OBP", "SLG", "TB", "2B", "3B", "BB"]):
            _c["anchor"] = "bat-" + _k
        pitching_categories = [
            {"label": "Wins", "rows": fmt_rows(top_n(pitching_rows, "W"), "W", "{:.0f}")},
            {"label": "WAR", "rows": fmt_rows(top_n(pitching_rows, "WAR"), "WAR", "{:.1f}")},
            {"label": "ERA", "rows": fmt_rows(top_n(pitching_rows, "ERA", reverse=False, min_field="IP", min_value=min_ip), "ERA", "{:.2f}")},
            {"label": "Strikeouts", "rows": fmt_rows(top_n(pitching_rows, "SO"), "SO", "{:.0f}")},
            {"label": "Saves", "rows": fmt_rows(top_n(pitching_rows, "SV"), "SV", "{:.0f}")},
            {"label": "WHIP", "rows": fmt_rows(top_n(pitching_rows, "WHIP", reverse=False, min_field="IP", min_value=min_ip), "WHIP", "{:.2f}")},
            {"label": "Innings Pitched", "rows": fmt_rows(top_n(pitching_rows, "IP"), "IP", "{:.1f}")},
            {"label": "Complete Games", "rows": fmt_rows(top_n(pitching_rows, "CG"), "CG", "{:.0f}")},
            {"label": "Shutouts", "rows": fmt_rows(top_n(pitching_rows, "SHO"), "SHO", "{:.0f}")},
        ]
        for _c, _k in zip(pitching_categories, ["W", "WAR", "ERA", "SO", "SV", "WHIP", "IP", "CG", "SHO"]):
            _c["anchor"] = "pit-" + _k

        write(f"leaders/{season}.html", "leaders_season.html",
              season=season, batting_categories=batting_categories,
              pitching_categories=pitching_categories, min_ab=min_ab, min_ip=min_ip)

    # --- Career (all-time) leaders ---
    # Career qualifying thresholds scale with total team-games played across every loaded season,
    # consistent with how each individual season's thresholds were computed above.
    total_team_games = 0
    for season in seasons:
        srows = all_standings[season]
        if srows:
            total_team_games += max(int(r["W"]) + int(r["L"]) for r in srows)
        else:
            live_games = [rec["W"] + rec["L"] for (abbr, s), rec in live_standings_by_season_team.items() if s == season]
            total_team_games += max(live_games, default=162)
    career_min_ab = int(round(3.1 * total_team_games))
    career_min_ip = total_team_games

    career_batting_pool = []
    career_pitching_pool = []
    for pid, pdata in players.items():
        # Team(s) column: franchises ordered by how much the player played for each
        # (PA for the batting board, IP for the pitching board), with relocated
        # franchises (e.g. DTN->CLV) already collapsed to their current abbr.
        batting_teams_str = "/".join(pdata["teams_by_pa"]) or "/".join(pdata["teams"])
        pitching_teams_str = "/".join(pdata["teams_by_ip"]) or "/".join(pdata["teams"])
        if pdata["batting_career"]:
            row = dict(pdata["batting_career"])
            row["PlayerID"] = pid
            row["Player"] = pdata["name"]
            row["LastName"] = pdata["last_name"]
            row["Teams"] = batting_teams_str
            precise_rates(row, pdata["batting"], "bat")
            career_batting_pool.append(row)
        if pdata["pitching_career"]:
            row = dict(pdata["pitching_career"])
            row["PlayerID"] = pid
            row["Player"] = pdata["name"]
            row["LastName"] = pdata["last_name"]
            row["Teams"] = pitching_teams_str
            precise_rates(row, pdata["pitching"], "pit")
            career_pitching_pool.append(row)

    career_batting_categories = [
        {"label": "AVG", "rows": fmt_rows(top_n(career_batting_pool, "AVG", min_field="AB", min_value=career_min_ab), "AVG", "{:.4f}")},
        {"label": "HR", "rows": fmt_rows(top_n(career_batting_pool, "HR"), "HR", "{:.0f}")},
        {"label": "RBI", "rows": fmt_rows(top_n(career_batting_pool, "RBI"), "RBI", "{:.0f}")},
        {"label": "Runs", "rows": fmt_rows(top_n(career_batting_pool, "R"), "R", "{:.0f}")},
        {"label": "Hits", "rows": fmt_rows(top_n(career_batting_pool, "H"), "H", "{:.0f}")},
        {"label": "SB", "rows": fmt_rows(top_n(career_batting_pool, "SB"), "SB", "{:.0f}")},
        {"label": "OPS", "rows": fmt_rows(top_n(career_batting_pool, "OPS", min_field="AB", min_value=career_min_ab), "OPS", "{:.4f}")},
        {"label": "WAR", "rows": fmt_rows(top_n(career_batting_pool, "WAR"), "WAR", "{:.1f}")},
    ]
    career_pitching_categories = [
        {"label": "Wins", "rows": fmt_rows(top_n(career_pitching_pool, "W"), "W", "{:.0f}")},
        {"label": "WAR", "rows": fmt_rows(top_n(career_pitching_pool, "WAR"), "WAR", "{:.1f}")},
        {"label": "ERA", "rows": fmt_rows(top_n(career_pitching_pool, "ERA", reverse=False, min_field="IP", min_value=career_min_ip), "ERA", "{:.3f}")},
        {"label": "Strikeouts", "rows": fmt_rows(top_n(career_pitching_pool, "SO"), "SO", "{:.0f}")},
        {"label": "Saves", "rows": fmt_rows(top_n(career_pitching_pool, "SV"), "SV", "{:.0f}")},
        {"label": "WHIP", "rows": fmt_rows(top_n(career_pitching_pool, "WHIP", reverse=False, min_field="IP", min_value=career_min_ip), "WHIP", "{:.3f}")},
        {"label": "Innings Pitched", "rows": fmt_rows(top_n(career_pitching_pool, "IP"), "IP", "{:.1f}")},
        {"label": "Complete Games", "rows": fmt_rows(top_n(career_pitching_pool, "CG"), "CG", "{:.0f}")},
    ]

    write("leaders/career.html", "career_leaders.html",
          batting_categories=career_batting_categories,
          pitching_categories=career_pitching_categories,
          min_ab=career_min_ab, min_ip=career_min_ip)

    # --- Single-season leaders ---
    # One row per player per season (a traded player's stints are combined, like the
    # bold 2TM rows on player pages), ranked across every loaded season. Rate stats use
    # each season's own qualifier, so the in-progress season qualifies on games played
    # so far. Stats from the current season are flagged with an asterisk.
    current_season = latest_season
    ss_batting_pool, ss_pitching_pool = [], []
    for pid, pdata in players.items():
        for kind, rows_all, totals_fn, pool in (
                ("bat", pdata["batting"], compute_batting_totals, ss_batting_pool),
                ("pit", pdata["pitching"], compute_pitching_totals, ss_pitching_pool)):
            by_season = defaultdict(list)
            for r in rows_all:
                by_season[int(r["SN"])].append(r)
            for sn, grp in by_season.items():
                if sn not in season_qual:
                    continue
                row = dict(totals_fn(grp)) if len(grp) > 1 else dict(grp[0])
                row["PlayerID"] = pid
                row["Player"] = pdata["name"]
                row["LastName"] = pdata["last_name"]
                row["Teams"] = "/".join(r["Team"] for r in grp)
                row["Season"] = sn
                row["Current"] = (sn == current_season)
                row["_minAB"], row["_minIP"] = season_qual[sn]
                row["_qualAB"] = float(row.get("AB") or 0) >= row["_minAB"]
                precise_rates(row, grp, kind)
                row["_qualIP"] = float(row.get("IP") or 0) >= row["_minIP"]
                pool.append(row)

    def ss_top(pool, key, fmt, reverse=True, qual=None, n=10):
        cand = [r for r in pool if r.get(key) not in (None, "") and (qual is None or r[qual])]
        cand.sort(key=lambda r: _ip_outs(r[key]) if key == "IP" else float(r[key]), reverse=reverse)
        out = []
        for r in cand[:n]:
            r2 = dict(r)
            r2["display"] = (_ip_str(_ip_outs(r[key])) if key == "IP" else fmt.format(float(r[key]))) + ("*" if r["Current"] else "")
            out.append(r2)
        return out

    ss_batting_categories = [
        {"label": "AVG", "rows": ss_top(ss_batting_pool, "AVG", "{:.4f}", qual="_qualAB")},
        {"label": "HR", "rows": ss_top(ss_batting_pool, "HR", "{:.0f}")},
        {"label": "RBI", "rows": ss_top(ss_batting_pool, "RBI", "{:.0f}")},
        {"label": "Runs", "rows": ss_top(ss_batting_pool, "R", "{:.0f}")},
        {"label": "Hits", "rows": ss_top(ss_batting_pool, "H", "{:.0f}")},
        {"label": "SB", "rows": ss_top(ss_batting_pool, "SB", "{:.0f}")},
        {"label": "OPS", "rows": ss_top(ss_batting_pool, "OPS", "{:.4f}", qual="_qualAB")},
        {"label": "WAR", "rows": ss_top(ss_batting_pool, "WAR", "{:.1f}")},
    ]
    ss_pitching_categories = [
        {"label": "Wins", "rows": ss_top(ss_pitching_pool, "W", "{:.0f}")},
        {"label": "WAR", "rows": ss_top(ss_pitching_pool, "WAR", "{:.1f}")},
        {"label": "ERA", "rows": ss_top(ss_pitching_pool, "ERA", "{:.3f}", reverse=False, qual="_qualIP")},
        {"label": "Strikeouts", "rows": ss_top(ss_pitching_pool, "SO", "{:.0f}")},
        {"label": "Saves", "rows": ss_top(ss_pitching_pool, "SV", "{:.0f}")},
        {"label": "WHIP", "rows": ss_top(ss_pitching_pool, "WHIP", "{:.3f}", reverse=False, qual="_qualIP")},
        {"label": "Innings Pitched", "rows": ss_top(ss_pitching_pool, "IP", "{:.1f}")},
        {"label": "Complete Games", "rows": ss_top(ss_pitching_pool, "CG", "{:.0f}")},
    ]
    write("leaders/single-season.html", "single_season_leaders.html",
          batting_categories=ss_batting_categories,
          pitching_categories=ss_pitching_categories,
          current_season=current_season,
          season_qual=[(sn, season_qual[sn][0], season_qual[sn][1]) for sn in seasons if sn in season_qual])

    # --- Manager pages ---
    managers = defaultdict(lambda: {"name": None, "seasons": []})
    for season in seasons:
        for row in all_standings[season]:
            slug = row["OwnerSlug"]
            managers[slug]["name"] = row.get("Owner", "Unknown")
            managers[slug]["seasons"].append(row)

    for season in seasons:
        if all_standings[season]:
            continue
        # In-progress season with no final standings.csv: use the live record
        # computed from schedule.csv so manager pages update with every game upload.
        for (abbr, s_), rec in live_standings_by_season_team.items():
            if s_ != season or not rec.get("OwnerSlug"):
                continue
            era = teams_by_abbr.get(abbr, {})
            row = {"Season": season, "TeamAbbr": abbr, "TeamName": rec["TeamName"],
                   "League": era.get("League", ""), "W": rec["W"], "L": rec["L"],
                   "PCT": rec["PCT"], "GB": rec["GB"], "Finish": rec.get("Finish", ""),
                   "Owner": rec["Owner"], "OwnerSlug": rec["OwnerSlug"],
                   "RF": rec["RS"], "RA": rec["RA"], "InProgress": True,
                   "GamesPlayed": rec["GamesPlayed"]}
            managers[rec["OwnerSlug"]]["name"] = rec["Owner"]
            managers[rec["OwnerSlug"]]["seasons"].append(row)

    for slug, mdata in managers.items():
        seasons_sorted = sorted(mdata["seasons"], key=lambda r: int(r["Season"]))
        tw = sum(int(r["W"]) for r in seasons_sorted)
        tl = sum(int(r["L"]) for r in seasons_sorted)
        mtotals = {"W": tw, "L": tl, "PCT": (tw / (tw + tl)) if (tw + tl) else 0.0,
                   "RF": sum(int(r.get("RF") or 0) for r in seasons_sorted),
                   "RA": sum(int(r.get("RA") or 0) for r in seasons_sorted)}
        titles = []
        for r in seasons_sorted:
            if not r.get("InProgress") and str(r.get("Finish", "")).startswith("1 of"):
                titles.append(f"{r['Season']} {LEAGUE_NAMES.get(r['League'], r['League'])} Pennant")
            ws = ws_by_season.get(int(r["Season"]))
            if ws and ws.get("winner") and ws["winner"]["team"] == r["TeamAbbr"]:
                titles.append(f"{r['Season']} World's Championship")
        write(f"managers/{slug}.html", "manager.html",
              manager_name=mdata["name"], seasons=seasons_sorted, totals=mtotals, titles=titles)

    # --- Awards pages ---
    write("awards/index.html", "awards_index.html", seasons=seasons)
    for season in seasons:
        write(f"awards/{season}.html", "awards_season.html",
              season=season, categories=awards_by_season[season],
              ws_mvp=postseason_by_season.get(season, {}).get("mvp"))

    # --- All-Star Game pages ---
    def resolve_pids(game_data):
        """Fill in each batting/pitching row's player-page link by matching against the site roster."""
        for team_data in list(game_data.get("batting", {}).values()) + list(game_data.get("pitching", {}).values()):
            for row in team_data.get("rows", []):
                row["pid"] = name_to_pid.get(row["player"])

    ASG_LEAGUE_NAME = {"AA": "American Association", "NL": "National League"}
    allstar_game_seasons = set()
    allstar_summary_by_season = {}
    for season in seasons:
        asg_path = os.path.join(DATA_DIR, str(season), "allstar_game.json")
        if os.path.exists(asg_path):
            with open(asg_path, encoding="utf-8") as f:
                game_data = json.load(f)
            resolve_pids(game_data)
            # Display the full league names ("1885 American Association All-Stars") instead of "1885 AA".
            full = {code: f"{season} {name} All-Stars" for code, name in ASG_LEAGUE_NAME.items()}
            short = {f"{season} {code}": full[code] for code in ASG_LEAGUE_NAME}
            for lsrow in game_data["linescore"]["rows"]:
                lsrow["label"] = full.get(lsrow["team"], lsrow["label"])
            for half in game_data.get("playbyplay", []):
                half["team"] = full.get(half["team"], half["team"])
                for side in ("away", "home"):
                    sa = half.get("score_after", {}).get(side)
                    if sa: sa["team"] = short.get(sa["team"], sa["team"])
            pog = game_data.get("player_of_game")
            if pog: pog["team"] = ASG_LEAGUE_NAME.get(pog["team"], pog["team"])
            rows = sorted(game_data["linescore"]["rows"], key=lambda r: -r["R"])
            n_inn = len(game_data["linescore"]["innings"])
            allstar_summary_by_season[season] = {
                "result": f'{rows[0]["label"].split(" ", 1)[1]} {rows[0]["R"]}, {rows[1]["label"].split(" ", 1)[1]} {rows[1]["R"]}'
                          + (f" ({n_inn} innings)" if n_inn > 9 else ""),
                "location": (game_data.get("location") or "").split(" (")[0],
                "pog": pog,
            }
            write(f"allstar-game/{season}.html", "allstar_game.html", season=season, game=game_data)
            allstar_game_seasons.add(season)

    # --- Regular season game box scores (linked from each team's Schedule section) ---
    for season in seasons:
        games_path = os.path.join(DATA_DIR, str(season), "games.json")
        if not os.path.exists(games_path):
            continue
        with open(games_path, encoding="utf-8") as f:
            game_list = json.load(f)
        for g in game_list:
            slug = f"{g['game_num']}-{g['away'].lower()}-{g['home'].lower()}"
            resolve_pids(g)
            write(f"boxscore/{season}/{slug}.html", "allstar_game.html",
                  season=season, game=g, is_regular_season_game=True)

    # --- Postseason pages (write box scores + index using data already loaded above) ---
    for season, series in postseason_by_season.items():
        for g in series["games"]:
            resolve_pids(g)
            score_rows = {r["team"]: r["R"] for r in g["linescore"]["rows"]}
            ps_names = {t["team"]: t["team_name"] for t in (series.get("teams") or [series["winner"], series["loser"]]) if t}
            g["winner_team"] = max(score_rows, key=score_rows.get)
            g["score_summary"] = f'{ps_names.get(g["winner_team"], g["winner_team"])} win {max(score_rows.values())}-{min(score_rows.values())}'
            write(f"postseason-game/{season}-{g['game_number']}.html", "allstar_game.html",
                  season=season, game=g, is_postseason_game=True, series=series)
        ps_teams = series.get("teams") or [series["winner"], series["loser"]]
        series["wins"] = {t["team"]: sum(1 for g in series["games"] if g.get("winner_team") == t["team"]) for t in ps_teams}
        series["teams_list"] = ps_teams
        if series.get("in_progress"):
            (t1, w1), (t2, w2) = sorted(series["wins"].items(), key=lambda kv: -kv[1])
            nm = {t["team"]: t["team_name"] for t in ps_teams}
            if not series["games"]:
                series["result"] = f'{ps_teams[0]["team_name"]} ({ps_teams[0]["league"]}) vs. {ps_teams[1]["team_name"]} ({ps_teams[1]["league"]}) \u2014 series begins soon'
            elif w1 == w2:
                series["result"] = f"Series tied {w1}-{w2}"
            else:
                series["result"] = f"{nm[t1]} lead series {w1}-{w2}"
        played = {g["game_number"]: g for g in series["games"]}
        _guaranteed = len(series["games"]) + (4 - max(series["wins"].values(), default=0))
        for sg in series.get("schedule", []):
            sg["played"] = played.get(sg["game_number"])
            # a game is "if necessary" only while it could still be skipped; once a team has 4 wins, unplayed games are "not needed"
            sg["if_necessary"] = sg["game_number"] > _guaranteed and max(series["wins"].values(), default=0) < 4
            sg["not_needed"] = not sg["played"] and max(series["wins"].values(), default=0) >= 4
        write(f"postseason/{season}.html", "postseason_index.html", season=season, series=series)

    # --- Season hub pages (standings + condensed awards + All-Star Game link + postseason) ---
    for season in seasons:
        write(f"years/{season}.html", "standings.html",
              leagues=year_leagues_ctx[season], season=season,
              categories=awards_by_season[season],
              has_allstar_game=season in allstar_game_seasons,
              allstar=allstar_summary_by_season.get(season),
              postseason=postseason_by_season.get(season),
              has_draft=season in draft_by_season,
              trades=trades_by_season.get(season, []),
              pick_trades=pick_trades_by_season.get(season, []),
              is_preseason=year_is_preseason[season], is_live=year_is_live[season])

    for season, picks in draft_by_season.items():
        write(f"draft/{season}.html", "draft_results.html", season=season, draft_picks=picks)

    # --- Seasons index page (modeled on baseball-reference.com/leagues/) ---
    SUMMARY_AWARDS = ["MVP", "Champion Hurler", "Fireman", "Rookie of the Year"]
    seasons_summary = []
    for season in sorted(seasons, reverse=True):
        awards_dict = {cat["key"]: cat for cat in awards_by_season.get(season, [])}
        row = {"season": season}
        for lg_code in ["AA", "NL"]:
            lg_rows = [r for r in all_standings[season] if r["League"] == lg_code]
            champion = max(lg_rows, key=lambda r: float(r["PCT"]), default=None)
            entry = {"champion": champion}
            for award_key in SUMMARY_AWARDS:
                cat = awards_dict.get(award_key)
                winner = None
                if cat:
                    rows_for_lg = cat["aa_rows"] if lg_code == "AA" else cat["nl_rows"]
                    winner = next((r for r in rows_for_lg if r["Rank"] == "1"), None)
                entry[award_key] = winner
            row[lg_code] = entry
        seasons_summary.append(row)
    write("seasons/index.html", "seasons_index.html", seasons_summary=seasons_summary)

    most_recent_postseason = None
    completed_ps = {s: v for s, v in postseason_by_season.items() if v.get("winner")}
    if completed_ps:
        most_recent_postseason = completed_ps[max(completed_ps.keys())]

    write("index.html", "index.html",
          leagues=year_leagues_ctx[latest_season], season=latest_season,
          all_teams=sorted(current_era_by_franchise.values(), key=lambda t: t["FranchiseName"]),
          postseason=most_recent_postseason,
          live_series=next((v for v in postseason_by_season.values() if v.get("in_progress")), None),
          upcoming_draft=latest_season if (year_is_preseason[latest_season] and latest_season in draft_by_season) else None,
          upcoming_draft_picks=len(draft_by_season.get(latest_season, [])),
          is_preseason=year_is_preseason[latest_season], is_live=year_is_live[latest_season])

    # --- Search index (client-side JSON, used by the header search box) ---
    search_entries = []
    for abbr, team in teams_by_abbr.items():
        if not any(r["TeamAbbr"] == abbr for s in seasons for r in all_standings[s]):
            continue
        search_entries.append({
            "type": "Team",
            "name": team["FranchiseName"],
            "sub": f'{team["League"]} \u00b7 {abbr}',
            "url": f"teams/{abbr}/index.html",
        })
    for pid, pdata in players.items():
        seasons_played = sorted(set(r["SN"] for r in pdata["batting"] + pdata["pitching"]))
        if not seasons_played:
            yr_range = "no stats yet"
        elif len(seasons_played) == 1:
            yr_range = f"{seasons_played[0]}"
        else:
            yr_range = f"{seasons_played[0]}\u2013{seasons_played[-1]}"
        search_entries.append({
            "type": "Player",
            "name": pdata["name"],
            "sub": yr_range,
            "url": f"players/{pid}.html",
        })
    for season in seasons:
        search_entries.append({
            "type": "Season",
            "name": f"{season} Season",
            "sub": "Standings",
            "url": f"years/{season}.html",
        })
    search_entries.append({
        "type": "Leaders",
        "name": "Career Leaders",
        "sub": "All-time totals",
        "url": "leaders/career.html",
    })
    search_entries.append({
        "type": "Leaders",
        "name": "Single-Season Leaders",
        "sub": "Best individual seasons",
        "url": "leaders/single-season.html",
    })
    for season in seasons:
        search_entries.append({
            "type": "Awards",
            "name": f"{season} Awards",
            "sub": "MVP, Champion Hurler, and more",
            "url": f"awards/{season}.html",
        })
    for season in allstar_game_seasons:
        search_entries.append({
            "type": "All-Star Game",
            "name": f"{season} All-Star Game",
            "sub": "Box score & play-by-play",
            "url": f"allstar-game/{season}.html",
        })
    for season, series in postseason_by_season.items():
        search_entries.append({
            "type": "Postseason",
            "name": series["series_name"],
            "sub": series["result"],
            "url": f"postseason/{season}.html",
        })
    for season in draft_by_season:
        search_entries.append({
            "type": "Draft",
            "name": f"{season} Draft Results",
            "sub": f"{len(draft_by_season[season])} picks",
            "url": f"draft/{season}.html",
        })
    for slug, mdata in managers.items():
        seasons_managed = sorted(set(str(r["Season"]) for r in mdata["seasons"]))
        yr_range = seasons_managed[0] if len(seasons_managed) == 1 else f"{seasons_managed[0]}\u2013{seasons_managed[-1]}"
        search_entries.append({
            "type": "Manager",
            "name": mdata["name"],
            "sub": yr_range,
            "url": f"managers/{slug}.html",
        })

    search_index_path = os.path.join(SITE_DIR, "static", "search-index.json")
    os.makedirs(os.path.dirname(search_index_path), exist_ok=True)
    with open(search_index_path, "w", encoding="utf-8") as f:
        json.dump(search_entries, f)

    print(f"Built site for seasons: {seasons}")
    print(f"  {len(teams_by_abbr)} teams, {len(players)} players")
    print(f"Output: {SITE_DIR}")


if __name__ == "__main__":
    main()
