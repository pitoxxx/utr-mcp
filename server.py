#!/usr/bin/env python3
"""
UTR Sports (Universal Tennis Rating) MCP Server
Provides real-time access to UTR tennis player searches, profiles,
exact 2-decimal ratings, match histories, and tournament results.
"""

from __future__ import annotations

import os
import re
import json
import logging
from typing import Any, Dict, List, Optional
from datetime import datetime

import httpx
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

# Load optional .env
load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("utr-mcp")

mcp = FastMCP("utr-sports")

APP_BASE = "https://app.utrsports.net"
API_BASE = "https://api.utrsports.net"
JWT = os.environ.get("UTR_JWT", "").strip()

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Content-Type": "application/json",
}

if JWT:
    DEFAULT_HEADERS["Authorization"] = f"Bearer {JWT}"


_NUMERIC_ID_RE = re.compile(r"^\d{1,12}$")
_YEAR_RE = re.compile(r"^\d{4}$")


def _validate_id(value: str, label: str = "ID") -> str:
    cleaned = str(value).strip()
    if not _NUMERIC_ID_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid {label}: expected a numeric ID.")
    return cleaned


async def _fetch(url: str, params: Optional[Dict[str, Any]] = None) -> Any:
    async with httpx.AsyncClient(headers=DEFAULT_HEADERS, timeout=15.0, follow_redirects=False) as client:
        resp = await client.get(url, params=params)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()


def _format_utr(val: Any, display_val: Any = None) -> str:
    """Extract and format UTR rating with 2 decimals whenever possible."""
    if display_val and "xx" in str(display_val):
        return str(display_val)
    if val is not None and isinstance(val, (int, float)) and val > 0:
        return f"{float(val):.2f}"
    if display_val:
        return str(display_val)
    return "Unrated"


def _format_date(date_str: Optional[str]) -> str:
    if not date_str:
        return ""
    try:
        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return str(date_str)[:10]


def _format_score(score_obj: Any, player_is_winner: bool = True) -> str:
    """Format match score sets from player's perspective."""
    if not score_obj:
        return ""
    if isinstance(score_obj, str):
        return score_obj
    if isinstance(score_obj, dict):
        sets = []
        # Sort set numbers numerically
        keys = sorted([k for k in score_obj.keys() if str(k).isdigit()], key=lambda x: int(x))
        for k in keys:
            set_data = score_obj[k]
            if isinstance(set_data, dict):
                w = set_data.get("winner", "?")
                l = set_data.get("loser", "?")
                tb = set_data.get("tiebreak") or set_data.get("winnerTiebreak")
                tb_str = f"({tb})" if tb is not None else ""
                if player_is_winner:
                    sets.append(f"{w}-{l}{tb_str}")
                else:
                    sets.append(f"{l}-{w}{tb_str}")
        return ", ".join(sets) if sets else ""
    return ""


def _extract_match_players(players_dict: dict, current_pid: str) -> tuple[bool, dict]:
    """Determine if current_pid won or lost, and extract the primary opponent."""
    w1 = players_dict.get("winner1") or {}
    w2 = players_dict.get("winner2") or {}
    l1 = players_dict.get("loser1") or {}
    l2 = players_dict.get("loser2") or {}

    winner_ids = {str(p.get("id")) for p in (w1, w2) if p.get("id")}
    is_winner = str(current_pid) in winner_ids
    opp = l1 if is_winner else w1
    return is_winner, opp


@mcp.tool()
async def utr_search_players(query: str, top: int = 5) -> str:
    """Search for tennis players by name on UTR Sports.
    
    Returns a list of matching players with their player ID, location,
    nationality, and singles/doubles ratings (including 2 decimals).
    """
    top_clamped = max(1, min(int(top), 50))
    url = f"{APP_BASE}/api/v2/search/players"
    data = await _fetch(url, params={"query": query.strip(), "top": top_clamped})
    if not data:
        return f"No results found for query: '{query}'."

    hits = data.get("hits", [])
    if not hits:
        return f"No players found matching '{query}'."

    results = []
    for hit in hits[:top_clamped]:
        src = hit.get("source", {})
        pid = src.get("id") or hit.get("id")
        name = src.get("displayName") or f"{src.get('firstName', '')} {src.get('lastName', '')}".strip()
        loc_dict = src.get("location") or {}
        loc = loc_dict.get("display") or src.get("descriptionShort") or "Unknown location"
        nat = src.get("nationality", "")
        
        # 2-decimal ratings
        s_utr = _format_utr(src.get("singlesUtr"), src.get("singlesUtrDisplay"))
        d_utr = _format_utr(src.get("doublesUtr"), src.get("doublesUtrDisplay"))
        s_stat = src.get("ratingStatusSingles", "")
        
        # Affiliations / College
        college = (src.get("playerCollege") or {}).get("name") or (src.get("playerCollegeDetails") or {}).get("collegeName")
        high_school = (src.get("playerHighSchool") or {}).get("name")
        affiliation = college or high_school or ""

        entry = [
            f"**{name}** (ID: `{pid}`)",
            f"- **Singles UTR:** {s_utr} ({s_stat})" if s_stat else f"- **Singles UTR:** {s_utr}",
            f"- **Doubles UTR:** {d_utr}",
            f"- **Location:** {loc}" + (f" [{nat}]" if nat else ""),
        ]
        if affiliation:
            entry.append(f"- **School/Affiliation:** {affiliation}")
        results.append("\n".join(entry))

    return f"### Found {len(hits)} player(s) for '{query}':\n\n" + "\n\n".join(results)


@mcp.tool()
async def utr_get_player_profile(player_id: str) -> str:
    """Get the full UTR profile for a player by their numeric player ID.
    
    Includes 2-decimal singles and doubles ratings, rating progress/reliability,
    gender, location, nationality, club memberships, and category rankings.
    """
    pid = _validate_id(player_id, "player_id")
    url = f"{APP_BASE}/api/v1/player/{pid}"
    data = await _fetch(url)
    if not data:
        return f"Player with ID `{pid}` not found."

    name = f"{data.get('firstName', '')} {data.get('lastName', '')}".strip()
    gender = data.get("gender", "")
    city = data.get("city")
    state = data.get("state")
    loc_parts = [p for p in [city, state, data.get("nationality")] if p]
    location = ", ".join(loc_parts) if loc_parts else "Not specified"

    s_utr = _format_utr(data.get("singlesUtr"), data.get("singlesUtrDisplay"))
    s_status = data.get("ratingStatusSingles", "Unknown")
    s_prog = data.get("ratingProgressSingles", "0")

    d_utr = _format_utr(data.get("doublesUtr"), data.get("doublesUtrDisplay"))
    d_status = data.get("ratingStatusDoubles", "Unknown")
    d_prog = data.get("ratingProgressDoubles", "0")

    lines = [
        f"## {name} (Player ID: `{pid}`)",
        f"**Gender:** {gender} | **Location:** {location}",
        "",
        "### Ratings",
        f"- **Singles UTR:** {s_utr} (Status: {s_status}, Reliability: {s_prog}%)",
        f"- **Doubles UTR:** {d_utr} (Status: {d_status}, Reliability: {d_prog}%)",
    ]

    # Check historic ratings
    hist = data.get("historicRatings", {})
    if hist:
        hist_s = hist.get("historicSinglesRating")
        hist_d = hist.get("historicDoublesRating")
        if hist_s or hist_d:
            lines.append("")
            lines.append("### Historic Ratings")
            if hist_s:
                lines.append(f"- **Singles Peak/Historic:** {_format_utr(hist_s)} (Date: {_format_date(hist.get('historicSinglesRatingDate'))})")
            if hist_d:
                lines.append(f"- **Doubles Peak/Historic:** {_format_utr(hist_d)} (Date: {_format_date(hist.get('historicDoublesRatingDate'))})")

    # Check ranking categories if present
    rankings = data.get("rankings") or []
    if rankings:
        lines.append("")
        lines.append("### Rankings")
        for r in rankings[:5]:
            rank_val = r.get("rank")
            cats = [c.get("label", "") for c in r.get("rankingCategories", []) if c.get("label")]
            cat_str = " - ".join(cats)
            lines.append(f"- **#{rank_val}:** {cat_str}")

    return "\n".join(lines)


@mcp.tool()
async def utr_get_match_history(player_id: str, limit: int = 20, year: Optional[str] = None) -> str:
    """Get the full match history and results for a tennis player.
    
    Shows past matches, opponents, opponent ratings (with decimals), scores,
    and tournament events.
    """
    pid = _validate_id(player_id, "player_id")
    limit = max(1, min(int(limit), 100))
    url = f"{APP_BASE}/api/v1/player/{pid}/results"
    params = {}
    if year:
        y_clean = str(year).strip()
        if not _YEAR_RE.fullmatch(y_clean):
            raise ValueError("Invalid year: expected YYYY.")
        params["year"] = y_clean

    data = await _fetch(url, params=params)
    if not data:
        return f"No match results found for player ID `{pid}`."

    wins = data.get("wins", 0)
    losses = data.get("losses", 0)
    total = wins + losses
    win_pct = f"{(wins / total * 100):.1f}%" if total > 0 else "N/A"

    events = data.get("events", [])
    if not events:
        return f"Player ID `{pid}` has no recorded match history."

    match_lines = []
    count = 0

    for event in events:
        event_name = event.get("name", "Tournament")
        draws = event.get("draws", []) or ([{"results": event.get("results", [])}] if event.get("results") else [])
        
        for draw in draws:
            draw_name = draw.get("name")
            results = draw.get("results", [])
            for res in results:
                if limit > 0 and count >= limit:
                    break

                date_str = _format_date(res.get("date"))
                players = res.get("players") or {}
                is_winner, opp = _extract_match_players(players, pid)
                outcome_icon = "✅ WON" if is_winner else "❌ LOST"
                
                opp_name = f"{opp.get('firstName', '')} {opp.get('lastName', '')}".strip() or "Unknown Opponent"
                opp_utr = _format_utr(opp.get("singlesUtr"), opp.get("singlesUtrDisplay"))
                opp_id = opp.get("id", "")

                score = _format_score(res.get("score"), player_is_winner=is_winner)
                round_dict = res.get("round") or {}
                round_name = round_dict.get("name") or round_dict.get("code") or ""
                
                detail = f"{outcome_icon} vs. **{opp_name}** (UTR: {opp_utr}) — `{score}`"
                meta_parts = [date_str, event_name]
                if draw_name:
                    meta_parts.append(draw_name)
                if round_name:
                    meta_parts.append(round_name)
                meta_str = " | ".join(meta_parts)
                
                match_lines.append(f"- {detail}\n  *{meta_str}*")
                count += 1
            if limit > 0 and count >= limit:
                break
        if limit > 0 and count >= limit:
            break

    summary = [
        f"## Match Record: {wins}W - {losses}L ({win_pct})",
        f"Showing {len(match_lines)} recent match(es):",
        "",
        "\n\n".join(match_lines),
    ]

    return "\n".join(summary)


@mcp.tool()
async def utr_get_event_details(event_id: str) -> str:
    """Get tournament / event details including dates, location, draws, and results.
    
    Accepts the numeric event ID from a tournament URL or match log.
    """
    eid = _validate_id(event_id, "event_id")
    url = f"{APP_BASE}/api/v1/event/{eid}"
    data = await _fetch(url)
    if not data:
        return f"Event with ID `{eid}` not found."

    name = data.get("name", "Tennis Event")
    event_type = (data.get("eventType") or {}).get("label") or "Tournament"
    utr_type = (data.get("utrType") or {}).get("label") or "Verified UTR"
    
    sched = data.get("eventSchedule") or {}
    dates = sched.get("eventDatesLong") or sched.get("eventDatesShort") or "Dates not specified"
    
    loc_list = data.get("eventLocations") or []
    loc = loc_list[0] if loc_list else {}
    city = loc.get("cityName")
    state = loc.get("stateAbbr") or loc.get("stateName")
    loc_str = f"{city}, {state}" if city and state else loc.get("display", "Unknown location")
    
    reg_state = ((data.get("eventState") or {}).get("registrationState") or {}).get("label", "Unknown")
    registered_count = data.get("registeredCount", 0)

    lines = [
        f"## {name} (Event ID: `{eid}`)",
        f"- **Type:** {event_type} ({utr_type})",
        f"- **Dates:** {dates}",
        f"- **Location:** {loc_str}",
        f"- **Registration Status:** {reg_state} ({registered_count} players registered)",
        "",
    ]

    draws = data.get("draws", [])
    if draws:
        lines.append(f"### Draws & Brackets ({len(draws)})")
        for draw in draws:
            d_name = draw.get("name", "Main Draw")
            results = draw.get("results", [])
            lines.append(f"#### {d_name} ({len(results)} matches)")
            for r in results[:5]:
                date_str = _format_date(r.get("date"))
                players_dict = r.get("players") or {}
                w = players_dict.get("winner1") or {}
                l = players_dict.get("loser1") or {}
                w_name = f"{w.get('firstName', '')} {w.get('lastName', '')}".strip()
                l_name = f"{l.get('firstName', '')} {l.get('lastName', '')}".strip()
                score = _format_score(r.get("score"))
                lines.append(f"- {w_name} def. {l_name} `{score}` ({date_str})")
            if len(results) > 5:
                lines.append(f"- ... and {len(results) - 5} more match(es)")
            lines.append("")
    else:
        members = data.get("registeredMembers", [])
        if members:
            lines.append(f"### Registered Players ({len(members)})")
            sample = [f"{m.get('firstName', '')} {m.get('lastName', '')}".strip() for m in members[:10]]
            lines.append(", ".join(sample))

    return "\n".join(lines)


@mcp.tool()
async def utr_compare_players(player_id_1: str, player_id_2: str) -> str:
    """Compare two tennis players head-to-head.
    
    Compares their singles ratings (2-decimal), doubles ratings,
    overall win/loss records, and looks for any recorded head-to-head matches between them.
    """
    pid1 = _validate_id(player_id_1, "player_id_1")
    pid2 = _validate_id(player_id_2, "player_id_2")

    # Fetch both profiles and match histories
    p1_data = await _fetch(f"{APP_BASE}/api/v1/player/{pid1}")
    p2_data = await _fetch(f"{APP_BASE}/api/v1/player/{pid2}")

    if not p1_data:
        return f"Player 1 (`{pid1}`) not found."
    if not p2_data:
        return f"Player 2 (`{pid2}`) not found."

    p1_name = f"{p1_data.get('firstName', '')} {p1_data.get('lastName', '')}".strip()
    p2_name = f"{p2_data.get('firstName', '')} {p2_data.get('lastName', '')}".strip()

    p1_s = _format_utr(p1_data.get("singlesUtr"), p1_data.get("singlesUtrDisplay"))
    p2_s = _format_utr(p2_data.get("singlesUtr"), p2_data.get("singlesUtrDisplay"))

    p1_d = _format_utr(p1_data.get("doublesUtr"), p1_data.get("doublesUtrDisplay"))
    p2_d = _format_utr(p2_data.get("doublesUtr"), p2_data.get("doublesUtrDisplay"))

    # Fetch match results for both to check head to head
    h2h_matches = []
    p1_results = await _fetch(f"{APP_BASE}/api/v1/player/{pid1}/results")
    p1_w, p1_l = (p1_results.get("wins", 0), p1_results.get("losses", 0)) if p1_results else (0, 0)
    
    p2_results = await _fetch(f"{APP_BASE}/api/v1/player/{pid2}/results")
    p2_w, p2_l = (p2_results.get("wins", 0), p2_results.get("losses", 0)) if p2_results else (0, 0)

    if p1_results:
        for ev in p1_results.get("events", []):
            for draw in ev.get("draws", []) or ([{"results": ev.get("results", [])}] if ev.get("results") else []):
                for r in draw.get("results", []):
                    players_dict = r.get("players") or {}
                    w1 = players_dict.get("winner1") or {}
                    l1 = players_dict.get("loser1") or {}
                    w_id = str(w1.get("id") or "")
                    l_id = str(l1.get("id") or "")
                    
                    # Check if match was between p1 and p2
                    if (w_id == str(pid1) and l_id == str(pid2)) or (w_id == str(pid2) and l_id == str(pid1)):
                        w_name = p1_name if w_id == str(pid1) else p2_name
                        l_name = p2_name if w_id == str(pid1) else p1_name
                        score = _format_score(r.get("score"), player_is_winner=True)
                        date = _format_date(r.get("date"))
                        ev_name = ev.get("name", "Tournament")
                        h2h_matches.append(f"- **{w_name}** def. {l_name} `{score}` at *{ev_name}* ({date})")

    lines = [
        f"## Head-to-Head: {p1_name} vs. {p2_name}",
        "",
        "| Metric | " + p1_name + " | " + p2_name + " |",
        "| :--- | :--- | :--- |",
        f"| **Player ID** | `{pid1}` | `{pid2}` |",
        f"| **Singles UTR** | **{p1_s}** | **{p2_s}** |",
        f"| **Doubles UTR** | {p1_d} | {p2_d} |",
        f"| **Overall Record** | {p1_w}W - {p1_l}L | {p2_w}W - {p2_l}L |",
        f"| **Nationality** | {p1_data.get('nationality', 'N/A')} | {p2_data.get('nationality', 'N/A')} |",
        "",
        f"### Direct Matches Played ({len(h2h_matches)})",
    ]

    if h2h_matches:
        lines.extend(h2h_matches)
    else:
        lines.append("No direct head-to-head matches found in recorded history.")

    return "\n".join(lines)


if __name__ == "__main__":
    mcp.run()
