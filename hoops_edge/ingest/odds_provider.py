from __future__ import annotations

import datetime as dt
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

import requests


# ---------- Data model expected by cli.py ----------

@dataclass
class Market:
    prices: Dict[str, float]          # e.g. {"home": -110, "away": +100} or {"over": -110, "under": -110}
    line: Optional[float] = None      # for spread/total


@dataclass
class GameOdds:
    game_id: str                      # e.g. "NYK@BOS_2025-10-22"
    date: dt.datetime                 # naive datetime (local-ish); cli formats it
    home: str
    away: str
    matchup: str                      # "AWAY @ HOME"
    books: Dict[str, Dict[str, Market]]   # book_code -> {"ml": Market, "spread": Market, "total": Market}


# ---------- Helpers ----------

def _parse_commence_time(commence_time: Optional[str], fallback_date: dt.datetime) -> dt.datetime:
    """
    The Odds API returns ISO8601 with 'Z' (UTC). We normalize to a naive datetime.
    If missing or parse fails, use the provided fallback_date.
    """
    if not commence_time:
        return fallback_date
    try:
        # Make ISO8601 parseable by fromisoformat
        iso = commence_time.replace("Z", "+00:00")
        dt_obj = dt.datetime.fromisoformat(iso)
        # Convert to local tz then drop tzinfo to keep code elsewhere simple
        return dt_obj.astimezone().replace(tzinfo=None)
    except Exception:
        return fallback_date


def _market_from_dict(m: Dict, kind: str) -> Optional[Market]:
    """
    Build a Market object from a dict like:
      ML:     {"home": -135, "away": +115}
      Spread: {"line": -2.5, "home": -110, "away": -110}
      Total:  {"line": 222.5, "over": -110, "under": -110}
    """
    if not m or not isinstance(m, dict):
        return None
    prices: Dict[str, float] = {}
    line = None
    try:
        if kind == "ml":
            for k in ("home", "away"):
                if k in m and m[k] is not None:
                    prices[k] = float(m[k])
        elif kind == "spread":
            if "line" in m and m["line"] is not None:
                line = float(m["line"])
            for k in ("home", "away"):
                if k in m and m[k] is not None:
                    prices[k] = float(m[k])
        elif kind == "total":
            if "line" in m and m["line"] is not None:
                line = float(m["line"])
            for k in ("over", "under"):
                if k in m and m[k] is not None:
                    prices[k] = float(m[k])
        else:
            return None
        if not prices and line is None:
            return None
        return Market(prices=prices, line=line)
    except Exception:
        return None


def _normalize_game_struct(
    *,
    home: str,
    away: str,
    game_date_str: str,
    commence_time: Optional[str],
    bookmakers: List[Dict],
    wanted_books: Optional[set],
    title_to_code: Dict[str, str],
) -> Optional[GameOdds]:
    # pick YYYY-MM-DD for the game_id suffix
    try:
        ymd = dt.datetime.fromisoformat(game_date_str).strftime("%Y-%m-%d")
    except Exception:
        ymd = dt.datetime.now().strftime("%Y-%m-%d")

    date = _parse_commence_time(commence_time, dt.datetime.now())
    matchup = f"{away} @ {home}"
    game_id = f"{away}@{home}_{ymd}"

    books: Dict[str, Dict[str, Market]] = {}

    for bm in bookmakers or []:
        title = bm.get("title") or bm.get("key") or ""
        code = title_to_code.get(title, title)
        if wanted_books and code not in wanted_books:
            continue

        ml: Optional[Market] = None
        spread: Optional[Market] = None
        total: Optional[Market] = None

        for market in bm.get("markets", []):
            key = market.get("key")
            outs = market.get("outcomes", []) or []

            if key == "h2h":
                md = {}
                for o in outs:
                    name = o.get("name")
                    price = o.get("price")
                    if name == home:
                        md["home"] = price
                    elif name == away:
                        md["away"] = price
                ml = _market_from_dict(md, "ml")

            elif key == "spreads":
                md = {}
                home_point = away_point = None
                for o in outs:
                    name = o.get("name")
                    price = o.get("price")
                    point = o.get("point")
                    if name == home:
                        home_point = point
                        md["home"] = price
                    elif name == away:
                        away_point = point
                        md["away"] = price
                # normalize line from Home POV
                if home_point is not None:
                    md["line"] = home_point
                elif away_point is not None:
                    try:
                        md["line"] = -float(away_point)
                    except Exception:
                        pass
                spread = _market_from_dict(md, "spread")

            elif key == "totals":
                md = {}
                for o in outs:
                    name = (o.get("name") or "").lower()
                    price = o.get("price")
                    point = o.get("point")
                    if point is not None:
                        try:
                            md["line"] = float(point)
                        except Exception:
                            pass
                    if "over" in name:
                        md["over"] = price
                    elif "under" in name:
                        md["under"] = price
                total = _market_from_dict(md, "total")

        markets: Dict[str, Market] = {}
        if ml:
            markets["ml"] = ml
        if spread:
            markets["spread"] = spread
        if total:
            markets["total"] = total
        if markets:
            books[code] = markets

    if not books:
        return None

    return GameOdds(
        game_id=game_id,
        date=date,
        home=home,
        away=away,
        matchup=matchup,
        books=books,
    )


# ---------- Providers ----------

class ReplayOddsProvider:
    """Deterministic odds from a JSON replay fixture, normalized to GameOdds."""
    def __init__(self, replay_path: str | Path) -> None:
        self.replay_path = Path(replay_path)

    def fetch(self, target_date: dt.datetime, books: List[str]) -> List[GameOdds]:
        data = json.loads(self.replay_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data = [data]

        wanted_books = set([b.strip() for b in books]) if books else None
        title_to_code = {
            "DraftKings": "DK",
            "FanDuel": "FD",
            "Caesars": "CZ",
            "BetMGM": "MGM",
            "PointsBet (US)": "PB",
            "bet365": "B365",
            # if fixtures already use short codes, pass-through
            "DK": "DK", "FD": "FD", "CZ": "CZ", "MGM": "MGM", "PB": "PB", "B365": "B365",
        }

        out: List[GameOdds] = []
        for g in data:
            # Two fixture shapes are supported:
            # 1) Raw Odds API-ish with "bookmakers"/"markets"
            # 2) Normalized dict with "books": {"DK": {"ml": {...}, "spread": {...}, "total": {...}}}
            if "bookmakers" in g:
                home = g.get("home") or g.get("home_team")
                away = g.get("away") or g.get("away_team")
                commence = g.get("commence_time")
                # For target_date suffix:
                ymd = target_date.strftime("%Y-%m-%d")
                game = _normalize_game_struct(
                    home=home,
                    away=away,
                    game_date_str=ymd,
                    commence_time=commence,
                    bookmakers=g.get("bookmakers", []),
                    wanted_books=wanted_books,
                    title_to_code=title_to_code,
                )
                if game:
                    out.append(game)
            elif "books" in g and "home" in g and "away" in g:
                # Already normalized-ish; just build GameOdds
                home = g["home"]
                away = g["away"]
                ymd = (target_date.strftime("%Y-%m-%d"))
                date = dt.datetime.now()
                matchup = f"{away} @ {home}"
                books_map: Dict[str, Dict[str, Market]] = {}
                for bcode, markets in (g.get("books") or {}).items():
                    if wanted_books and bcode not in wanted_books:
                        continue
                    m: Dict[str, Market] = {}
                    for mk, v in (markets or {}).items():
                        mv = _market_from_dict(v, mk)  # mk in {"ml","spread","total"}
                        if mv:
                            m[mk] = mv
                    if m:
                        books_map[bcode] = m
                if books_map:
                    out.append(GameOdds(
                        game_id=f"{away}@{home}_{ymd}",
                        date=date,
                        home=home,
                        away=away,
                        matchup=matchup,
                        books=books_map,
                    ))
        return out


class TheOddsAPIProvider:
    """
    Live odds via The Odds API v4.

    Endpoint: https://api.the-odds-api.com/v4/sports/basketball_nba/odds
    Markets: h2h (moneyline), spreads, totals
    Env: ODDS_API_KEY must be set
    """
    BASE_URL = "https://api.the-odds-api.com/v4/sports/basketball_nba/odds"

    def __init__(self, api_key: Optional[str] = None, session: Optional[requests.Session] = None) -> None:
        self.api_key = api_key or os.getenv("ODDS_API_KEY")
        self.session = session or requests.Session()
        if not self.api_key:
            raise RuntimeError("ODDS_API_KEY is not set. Create .env with ODDS_API_KEY=...")

    def fetch(self, target_date: dt.datetime, books: List[str]) -> List[GameOdds]:
        params = {
            "apiKey": self.api_key,
            "regions": "us",
            "markets": "h2h,spreads,totals",
            "oddsFormat": "american",
        }
        resp = self.session.get(self.BASE_URL, params=params, timeout=15)
        resp.raise_for_status()
        raw = resp.json()

        wanted_books = set([b.strip() for b in books]) if books else None
        title_to_code = {
            "DraftKings": "DK",
            "FanDuel": "FD",
            "Caesars": "CZ",
            "BetMGM": "MGM",
            "PointsBet (US)": "PB",
            "bet365": "B365",
        }

        out: List[GameOdds] = []
        ymd = target_date.strftime("%Y-%m-%d")
        for ev in raw:
            home = ev.get("home_team")
            away = ev.get("away_team")
            if not home or not away:
                continue
            game = _normalize_game_struct(
                home=home,
                away=away,
                game_date_str=ymd,
                commence_time=ev.get("commence_time"),
                bookmakers=ev.get("bookmakers", []),
                wanted_books=wanted_books,
                title_to_code=title_to_code,
            )
            if game:
                out.append(game)
        return out
