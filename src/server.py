#!/usr/bin/env python3
"""
Localhost dashboard server for Agent Decisions HUD (http://127.0.0.1:8790).
- Full Dashboard: http://127.0.0.1:8790/
- Compact Floating HUD: http://127.0.0.1:8790/?hud=1
- JSON API: GET /api/stats, POST /api/refresh, GET /health
Tracks Decisions, Human Decode (decision tokens), and Human Prefill (agent reply
tokens attributed to the human's reply timestamp).
100% local, zero telemetry, zero external dependencies.
"""
import json
import os
import sys
import threading
import time
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collector

HOST = "127.0.0.1"
PORT = int(os.environ.get("AGENT_HUD_PORT", "8790"))
LOCAL_TZ = datetime.now().astimezone().tzinfo
AGENTS = ["Claude Code", "Antigravity", "Codex", "Orca"]
LABELS = ["no_rec", "went_against", "agreed", "skip"]
TOKEN_CAP = 500

STATE_LOCK = threading.Lock()
REFRESH_LOCK = threading.Lock()
CACHED_STATS = None


def _rec_tokens(r):
    t = r.get("tokens")
    if isinstance(t, (int, float)) and t >= 0:
        return int(t)
    toks, _ = collector.token_metrics(r.get("user_input", ""), r.get("input_kind", "message"))
    return toks


def _rec_prefill(r):
    t = r.get("prefill_tokens")
    if isinstance(t, (int, float)) and t >= 0:
        return int(t)
    return collector.estimate_tokens(r.get("prev_reply", ""))


def build_stats(records):
    now_local = datetime.now(LOCAL_TZ)
    today_iso = now_local.strftime("%Y-%m-%d")
    tz_name = now_local.tzname() or "Local"
    eff_dates = [r["date"] for r in records if r.get("date")]
    d0 = date.fromisoformat(min(eff_dates)) if eff_dates else date.fromisoformat(today_iso)
    d1 = max(date.fromisoformat(max(eff_dates)), date.fromisoformat(today_iso)) if eff_dates else date.fromisoformat(today_iso)

    days = []
    cur = d0
    while cur <= d1:
        days.append(cur.isoformat())
        cur += timedelta(days=1)

    day_to_idx = {d: i for i, d in enumerate(days)}
    agent_to_idx = {a: i for i, a in enumerate(AGENTS)}
    lbl_to_idx = {l: i for i, l in enumerate(LABELS)}

    daily = {d: {a: [0, 0, 0, 0] for a in AGENTS} for d in days}
    daily_tokens = {d: {a: [0, 0, 0, 0] for a in AGENTS} for d in days}
    daily_tokens_cap = {d: {a: [0, 0, 0, 0] for a in AGENTS} for d in days}
    daily_prefill = {d: {a: [0, 0, 0, 0] for a in AGENTS} for d in days}

    kinds = []
    kind_to_idx = {}
    sess_to_idx = {}
    events = []
    recent_decisions = []

    for r in records:
        d = r.get("date")
        a = r.get("agent")
        l = r.get("label", "no_rec")
        li = lbl_to_idx.get(l, 0)
        toks = _rec_tokens(r)
        toks_cap = min(toks, TOKEN_CAP)
        pf_toks = _rec_prefill(r)

        if d in daily and a in daily[d]:
            daily[d][a][li] += 1
            daily_tokens[d][a][li] += toks
            daily_tokens_cap[d][a][li] += toks_cap
            daily_prefill[d][a][li] += pf_toks

            ts = r.get("timestamp") or ""
            hr = int(ts[11:13]) if len(ts) >= 13 and ts[11:13].isdigit() else 12
            try:
                dow = date.fromisoformat(d).weekday()  # 0=Mon..6=Sun
            except Exception:
                dow = 0
            k_name = r.get("input_kind") or "message"
            if k_name not in kind_to_idx:
                kind_to_idx[k_name] = len(kinds)
                kinds.append(k_name)
            s_key = f"{a}:{r.get('session_id') or 'default'}"
            if s_key not in sess_to_idx:
                sess_to_idx[s_key] = len(sess_to_idx)
            events.append([
                day_to_idx[d],
                hr,
                dow,
                agent_to_idx[a],
                li,
                kind_to_idx[k_name],
                toks,
                sess_to_idx[s_key],
                pf_toks,
            ])

        if l != "skip":
            recent_decisions.append({
                "ts": r.get("timestamp", ""),
                "date": d,
                "agent": a,
                "kind": r.get("input_kind", "message"),
                "label": l,
                "tokens": toks,
                "prefill": pf_toks,
                "text": (r.get("user_input") or "").replace("\n", " ")[:120],
            })

    recent_decisions = recent_decisions[-30:][::-1]
    today_counts = {a: daily[today_iso][a] for a in AGENTS}
    today_toks = {a: daily_tokens[today_iso][a] for a in AGENTS}
    today_toks_cap = {a: daily_tokens_cap[today_iso][a] for a in AGENTS}
    today_pf = {a: daily_prefill[today_iso][a] for a in AGENTS}
    today_eff = sum(c[0] + c[1] + c[2] for c in today_counts.values())
    today_eff_tok = sum(c[0] + c[1] + c[2] for c in today_toks.values())
    today_eff_tok_cap = sum(c[0] + c[1] + c[2] for c in today_toks_cap.values())
    today_pf_all = sum(sum(c) for c in today_pf.values())

    return {
        "updated_at": now_local.isoformat(timespec="seconds"),
        "tz_name": tz_name,
        "today": today_iso,
        "token_cap": TOKEN_CAP,
        "today_summary": {
            "eff": today_eff,
            "no_rec": sum(c[0] for c in today_counts.values()),
            "went_against": sum(c[1] for c in today_counts.values()),
            "agreed": sum(c[2] for c in today_counts.values()),
            "tokens": today_eff_tok,
            "tokens_cap": today_eff_tok_cap,
            "prefill": today_pf_all,
            "by_agent": {a: today_counts[a][0] + today_counts[a][1] + today_counts[a][2] for a in AGENTS},
            "tokens_by_agent": {a: today_toks[a][0] + today_toks[a][1] + today_toks[a][2] for a in AGENTS},
            "prefill_by_agent": {a: sum(today_pf[a]) for a in AGENTS},
        },
        "agents": AGENTS,
        "kinds": kinds,
        "days": days,
        "daily": daily,
        "daily_tokens": daily_tokens,
        "daily_tokens_cap": daily_tokens_cap,
        "daily_prefill": daily_prefill,
        "events": events,
        "total_records": len(records),
        "recent": recent_decisions,
    }


def load_cached_records_fast():
    recs = []
    if os.path.exists(collector.RECORDS_PATH):
        with open(collector.RECORDS_PATH, errors="replace") as fh:
            for line in fh:
                try:
                    recs.append(json.loads(line))
                except Exception:
                    continue
    return recs


def do_refresh():
    global CACHED_STATS
    with REFRESH_LOCK:
        recs, added = collector.refresh_records()
        stats = build_stats(recs)
        stats["newly_added"] = added
        with STATE_LOCK:
            CACHED_STATS = stats
        return stats


def background_loop():
    while True:
        time.sleep(90)
        try:
            do_refresh()
        except Exception as exc:
            print(f"[AgentDecisionsHUD] background refresh error: {exc}", file=sys.stderr, flush=True)


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Daily Effective Decisions — Coding Agents HUD</title>
<style>
  :root {
    --bg: #f8f9fb; --card: #ffffff; --muted: #eef0f4; --fg: #181a1f; --sub: #5f6368;
    --border: #e4e7ec; --hover: #e9edf3; --popover: #18181b; --popover-fg: #fafafa;
    --axis: #5f6368; --grid: #eaecf0; --accent: #1a73e8; --prefill: #0ea5a4;
  }
  [data-theme="dark"] {
    --bg: #111317; --card: #191c22; --muted: #22262e; --fg: #f3f4f6; --sub: #9ca3af;
    --border: #2a2f3a; --hover: #2d3340; --popover: #0b0d10; --popover-fg: #f9fafb;
    --axis: #6b7280; --grid: #252932; --accent: #60a5fa; --prefill: #2dd4bf;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Helvetica Neue", Arial, sans-serif;
    background: var(--bg); color: var(--fg); line-height: 1.45; -webkit-font-smoothing: antialiased;
  }
  .app { max-width: 1120px; margin: 0 auto; padding: 22px 24px 42px; }
  .top-bar { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 12px; margin-bottom: 14px; }
  .title { font-size: 22px; font-weight: 700; letter-spacing: -0.02em; }
  .subtitle { font-size: 12.5px; color: var(--sub); margin-top: 2px; }
  .top-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .today-badge {
    display: inline-flex; align-items: center; gap: 6px;
    background: rgba(26,115,232,0.12); color: #1a73e8;
    font-size: 12px; font-weight: 600; padding: 5px 11px; border-radius: 999px;
    font-variant-numeric: tabular-nums;
  }
  [data-theme="dark"] .today-badge { background: rgba(138,180,248,0.16); color: #8ab4f8; }
  .live-dot { width: 7px; height: 7px; border-radius: 50%; background: #22c55e; display: inline-block; }
  .btn {
    border: 1px solid var(--border); background: var(--card); color: var(--fg);
    font-size: 12px; font-weight: 500; padding: 6px 11px; border-radius: 8px;
    cursor: pointer; font-family: inherit; transition: background 0.12s;
  }
  .btn:hover { background: var(--hover); }
  .btn-primary { background: #1a73e8; color: #fff; border-color: #1a73e8; }
  .btn-primary:hover { background: #1557b0; }

  .controls { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 14px; align-items: center; }
  .seg-group { display: inline-flex; background: var(--muted); border: 1px solid var(--border); border-radius: 9px; padding: 2px; gap: 2px; }
  .seg-btn {
    border: none; background: transparent; color: var(--sub); font-size: 12px; font-weight: 500;
    padding: 5px 10px; border-radius: 7px; cursor: pointer; font-family: inherit; white-space: nowrap;
  }
  .seg-btn:hover { color: var(--fg); background: var(--hover); }
  .seg-btn.active { background: var(--card); color: var(--fg); font-weight: 600; box-shadow: 0 1px 2px rgba(0,0,0,0.08); }

  .kpis { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 10px; margin-bottom: 16px; }
  @media (max-width: 960px) { .kpis { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
  @media (max-width: 620px) { .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  .kpi { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; }
  .kpi.highlight { border-color: rgba(26,115,232,0.5); }
  .kpi.highlight-pf { border-color: rgba(14,165,164,0.6); }
  .kpi-label { font-size: 11px; color: var(--sub); margin-bottom: 4px; font-weight: 500; }
  .kpi-val { font-size: 22px; font-weight: 700; letter-spacing: -0.02em; font-variant-numeric: tabular-nums; line-height: 1.15; }
  .kpi-unit { font-size: 12px; font-weight: 500; opacity: 0.72; }
  .kpi-sub { font-size: 11px; color: var(--sub); margin-top: 4px; font-variant-numeric: tabular-nums; }

  .panel { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px 18px; margin-bottom: 16px; }
  .chart-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 10px; }
  .legend { display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; }
  .legend-item { display: inline-flex; align-items: center; gap: 6px; }
  .swatch { width: 11px; height: 11px; border-radius: 2px; display: inline-block; }
  .swatch-line { width: 16px; height: 3px; border-radius: 2px; display: inline-block; }
  .chart-note { font-size: 11.5px; color: var(--sub); }
  svg.bar-svg { width: 100%; height: auto; display: block; overflow: visible; }

  /* ===== HUMAN LLM PREFILL vs DECODE BANNER ===== */
  .llm-banner {
    background: var(--card); border: 1px solid var(--border); border-radius: 12px;
    padding: 15px 18px; margin-bottom: 14px;
    display: grid; grid-template-columns: 1.15fr 1fr; gap: 18px; align-items: center;
  }
  @media (max-width: 820px) { .llm-banner { grid-template-columns: 1fr; } }
  .llm-head { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; margin-bottom: 8px; }
  .llm-ratio-bar { display: flex; height: 12px; border-radius: 6px; overflow: hidden; background: var(--muted); margin: 8px 0; }
  .llm-metrics { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; margin-top: 8px; }
  .llm-box { background: var(--bg); border-radius: 8px; padding: 8px 10px; font-variant-numeric: tabular-nums; }
  .llm-box-lbl { font-size: 10.5px; color: var(--sub); font-weight: 500; }
  .llm-box-val { font-size: 16px; font-weight: 700; margin-top: 1px; }
  .llm-box-sub { font-size: 10px; color: var(--sub); }
  .agent-ratio-list { display: flex; flex-direction: column; gap: 7px; }
  .ar-row { display: grid; grid-template-columns: 92px 1fr 126px; align-items: center; gap: 8px; font-size: 11.5px; font-variant-numeric: tabular-nums; }
  .ar-track { height: 8px; border-radius: 4px; background: var(--muted); overflow: hidden; }
  .ar-fill { height: 100%; border-radius: 4px; }
  .ar-val { text-align: right; color: var(--sub); font-size: 11px; white-space: nowrap; }

  .insights-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; margin-bottom: 16px; }
  @media (max-width: 820px) { .insights-grid { grid-template-columns: 1fr; } }
  .insight-card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 15px 16px; display: flex; flex-direction: column; gap: 10px; }
  .section-title { font-size: 13.5px; font-weight: 600; display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .section-sub { font-size: 11px; font-weight: 400; color: var(--sub); }

  .tier-row { display: grid; grid-template-columns: 122px 1fr 128px; align-items: center; gap: 8px; font-size: 11.5px; font-variant-numeric: tabular-nums; }
  .tier-name { font-weight: 500; color: var(--fg); white-space: nowrap; }
  .tier-bars { display: flex; flex-direction: column; gap: 3px; }
  .tier-track { height: 7px; border-radius: 4px; background: var(--muted); overflow: hidden; }
  .tier-fill { height: 100%; border-radius: 4px; }
  .tier-nums { text-align: right; color: var(--sub); font-size: 11px; white-space: nowrap; }

  .outcome-strip { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 6px; padding-top: 8px; border-top: 1px solid var(--border); }
  .outcome-box { background: var(--bg); border-radius: 8px; padding: 7px 8px; font-variant-numeric: tabular-nums; }
  .outcome-lbl { font-size: 10px; color: var(--sub); font-weight: 600; }
  .outcome-val { font-size: 14px; font-weight: 700; margin-top: 2px; }
  .outcome-sub { font-size: 10px; color: var(--sub); }

  .mini-chips { display: flex; flex-wrap: wrap; gap: 6px; }
  .chip { background: var(--bg); border: 1px solid var(--border); border-radius: 7px; padding: 4px 8px; font-size: 11px; color: var(--sub); font-variant-numeric: tabular-nums; }
  .chip b { color: var(--fg); font-weight: 600; }

  .stat-tiles { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
  .stat-tile { background: var(--bg); border-radius: 9px; padding: 10px 11px; font-variant-numeric: tabular-nums; }
  .stat-tile-lbl { font-size: 10.5px; color: var(--sub); }
  .stat-tile-val { font-size: 17px; font-weight: 700; margin-top: 2px; letter-spacing: -0.01em; }
  .stat-tile-sub { font-size: 10.5px; color: var(--sub); margin-top: 2px; }

  .chan-bar { display: flex; height: 10px; border-radius: 5px; overflow: hidden; background: var(--muted); }
  .chan-legend { display: flex; flex-wrap: wrap; gap: 8px 12px; font-size: 11px; color: var(--sub); font-variant-numeric: tabular-nums; }

  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 11.8px; font-variant-numeric: tabular-nums; }
  th { text-align: right; font-weight: 600; color: var(--sub); padding: 6px 6px; border-bottom: 1px solid var(--border); white-space: nowrap; }
  th:first-child, td:first-child { text-align: left; }
  td { text-align: right; padding: 7px 6px; border-bottom: 1px solid var(--border); white-space: nowrap; }
  tr:last-child td { border-bottom: none; font-weight: 600; }
  .pill { display: inline-flex; align-items: center; gap: 6px; font-weight: 600; }
  .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
  .mini-bar { display: inline-flex; height: 7px; width: 58px; border-radius: 3px; overflow: hidden; background: var(--muted); vertical-align: middle; }

  .recent-list { display: flex; flex-direction: column; gap: 6px; max-height: 230px; overflow-y: auto; }
  .recent-item { display: flex; align-items: center; gap: 7px; font-size: 12px; padding: 6px 8px; border-radius: 7px; background: var(--bg); }
  .tag { font-size: 10.5px; font-weight: 600; padding: 2px 6px; border-radius: 5px; white-space: nowrap; }
  .tag-no_rec { background: rgba(26,115,232,0.14); color: #1a73e8; }
  .tag-went_against { background: rgba(138,180,248,0.22); color: #2563eb; }
  .tag-agreed { background: rgba(156,163,175,0.22); color: var(--sub); }
  [data-theme="dark"] .tag-no_rec { color: #60a5fa; }
  [data-theme="dark"] .tag-went_against { color: #93c5fd; }
  .tok-pill { font-size: 10.5px; font-weight: 600; padding: 2px 6px; border-radius: 5px; white-space: nowrap; font-variant-numeric: tabular-nums; background: var(--muted); color: var(--sub); }
  .tok-pill.deep { background: rgba(139,92,246,0.16); color: #7c3aed; }
  .tok-pill.sub { background: rgba(16,163,127,0.15); color: #0f766e; }
  .pf-pill { font-size: 10px; font-weight: 500; padding: 2px 5px; border-radius: 5px; white-space: nowrap; font-variant-numeric: tabular-nums; background: rgba(14,165,164,0.12); color: #0f766e; }
  [data-theme="dark"] .tok-pill.deep { color: #c4b5fd; }
  [data-theme="dark"] .tok-pill.sub { color: #5eead4; }
  [data-theme="dark"] .pf-pill { color: #5eead4; }
  .recent-txt { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; }
  .recent-ts { color: var(--sub); font-size: 11px; font-variant-numeric: tabular-nums; white-space: nowrap; }

  .tooltip {
    position: fixed; pointer-events: none; background: var(--popover); color: var(--popover-fg);
    border: 1px solid rgba(255,255,255,0.12); border-radius: 8px; padding: 8px 10px;
    font-size: 11.5px; box-shadow: 0 8px 24px rgba(0,0,0,0.3); z-index: 999; display: none; min-width: 205px;
  }
  .tt-date { font-weight: 700; margin-bottom: 4px; }
  .tt-row { display: flex; justify-content: space-between; gap: 14px; font-variant-numeric: tabular-nums; }
  .tt-div { border-top: 1px solid rgba(255,255,255,0.14); margin: 4px 0; }
  .empty-state { text-align: center; padding: 48px 20px; color: var(--sub); font-size: 13.5px; }

  /* ===== COMPACT FLOATING HUD MODE (?hud=1) ===== */
  body.hud-mode { overflow: hidden; background: var(--bg); width: 100%; }
  .hud { padding: 9px 11px 9px; display: flex; flex-direction: column; gap: 6px; height: 100vh; width: 100%; justify-content: space-between; }
  .hud-top { display: flex; justify-content: space-between; align-items: center; min-width: 0; gap: 6px; }
  .hud-big { display: flex; align-items: baseline; gap: 6px; min-width: 0; }
  .hud-num { font-size: 25px; font-weight: 800; letter-spacing: -0.03em; font-variant-numeric: tabular-nums; line-height: 1; }
  .hud-lbl { font-size: 10.8px; color: var(--sub); font-weight: 500; white-space: nowrap; }
  .hud-btns { display: flex; gap: 3px; flex-shrink: 0; }
  .hud-btn { border: 1px solid var(--border); background: var(--card); color: var(--sub); font-size: 10.5px; font-weight: 600; padding: 3px 6px; border-radius: 6px; cursor: pointer; font-family: inherit; }
  .hud-btn:hover { color: var(--fg); background: var(--hover); }
  .hud-btn.on { background: rgba(26,115,232,0.14); color: var(--accent); border-color: rgba(26,115,232,0.35); }
  .hud-btn.on-pf { background: rgba(14,165,164,0.15); color: var(--prefill); border-color: rgba(14,165,164,0.4); }
  .hud-meta { display: flex; justify-content: space-between; font-size: 10.2px; color: var(--sub); font-variant-numeric: tabular-nums; }
  .hud-chart { background: var(--card); border: 1px solid var(--border); border-radius: 9px; padding: 6px 8px 4px; width: 100%; }
  .hud-agents { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 4px; width: 100%; }
  .hud-pill { background: var(--card); border: 1px solid var(--border); border-radius: 7px; padding: 4px 3px; text-align: center; font-variant-numeric: tabular-nums; min-width: 0; overflow: hidden; }
  .hud-pill-name { font-size: 9.5px; color: var(--sub); display: flex; align-items: center; justify-content: center; gap: 3px; white-space: nowrap; }
  .hud-pill-val { font-size: 11.5px; font-weight: 700; margin-top: 1px; white-space: nowrap; }
  .hud-pill-sub { font-size: 8.8px; font-weight: 400; color: var(--sub); display: block; line-height: 1.1; }
</style>
</head>
<body>
<div id="root"><div class="empty-state">Scanning local coding agent sessions…</div></div>
<div class="tooltip" id="tooltip"></div>

<script>
const IS_HUD = new URLSearchParams(location.search).get("hud") === "1";
const DECISION_COLORS = { no_rec: "#1A73E8", went_against: "#8AB4F8", agreed: "#C5C9CE", skip: "#94A3B8" };
const PREFILL_COLORS = { no_rec: "#0EA5A4", went_against: "#5EEAD4", agreed: "#99F6E4", skip: "#CBD5E1" };
const DECISION_LINE_COLORS = { total: "#1A73E8", prefill: "#0EA5A4", went_against: "#F59E0B", agreed: "#6B7280", skip: "#94A3B8" };
const AGENT_COLORS = { "Claude Code": "#D97757", "Antigravity": "#1A73E8", "Codex": "#10A37F", "Orca": "#8B5CF6" };
const AGENT_SHORT = { "Claude Code": "Claude", "Antigravity": "AGY", "Codex": "Codex", "Orca": "Orca" };
const CHAN_COLORS = { message: "#1A73E8", side_chat: "#8B5CF6", cli_history: "#D97757", popup_answer: "#10A37F", goal: "#F59E0B", cli_db: "#64748B" };
const CHAN_LABELS = { message: "Main Chat", side_chat: "Side Chat", cli_history: "CLI History", popup_answer: "Popup Q&A", goal: "/goal", cli_db: "CLI DB" };
const DOW_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

let DATA = null;
let state = {
  agent: "ALL",
  range: "all",
  metric: "decisions", // decisions | tokens | tokens_cap | prefill
  chart: "bar",        // bar | line | smoothed
  mode: "decision",    // decision | agent
  hudMetric: "decisions", // decisions | tokens | prefill
  hudSmooth: false,
};

function applyTheme(t) {
  if (t === "system") {
    const dark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
    document.documentElement.setAttribute("data-theme", dark ? "dark" : "light");
  } else {
    document.documentElement.setAttribute("data-theme", t);
  }
}
applyTheme(localStorage.getItem("hud_theme") || "system");
if (window.matchMedia) {
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    if ((localStorage.getItem("hud_theme") || "system") === "system") applyTheme("system");
  });
}

function fmtDate(iso) {
  const [, m, d] = iso.split("-").map(Number);
  const ms = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
  return `${ms[m-1]} ${d}`;
}

function fmtCompact(n) {
  if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "k";
  return String(Math.round(n));
}

function fmtMetricVal(n, isTok) {
  if (!isTok) return Math.round(n).toLocaleString();
  if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (n >= 1e4) return (n / 1e3).toFixed(1) + "k";
  return Math.round(n).toLocaleString();
}

function niceAxis(maxVal) {
  const raw = Math.max(5, maxVal);
  const exp = Math.pow(10, Math.floor(Math.log10(raw)));
  const frac = raw / exp;
  let stepBase;
  if (frac <= 1.5) stepBase = 0.25;
  else if (frac <= 3) stepBase = 0.5;
  else if (frac <= 6) stepBase = 1;
  else stepBase = 2;
  const step = Math.max(1, Math.round(stepBase * exp));
  const yMax = Math.max(step, Math.ceil(raw / step) * step);
  return { step, yMax };
}

function rollingMean(values, win) {
  const n = values.length;
  const out = new Array(n);
  for (let i = 0; i < n; i++) {
    const start = Math.max(0, i - win + 1);
    let s = 0;
    for (let j = start; j <= i; j++) s += values[j];
    out[i] = s / (i - start + 1);
  }
  return out;
}

function monotoneSplinePath(pts) {
  const n = pts.length;
  if (n === 0) return "";
  if (n === 1) return `M ${pts[0][0].toFixed(2)} ${pts[0][1].toFixed(2)}`;
  if (n === 2) return `M ${pts[0][0].toFixed(2)} ${pts[0][1].toFixed(2)} L ${pts[1][0].toFixed(2)} ${pts[1][1].toFixed(2)}`;

  const dx = new Array(n - 1), dy = new Array(n - 1), m = new Array(n - 1);
  for (let i = 0; i < n - 1; i++) {
    dx[i] = pts[i + 1][0] - pts[i][0];
    dy[i] = pts[i + 1][1] - pts[i][1];
    m[i] = dx[i] !== 0 ? dy[i] / dx[i] : 0;
  }
  const t = new Array(n);
  t[0] = m[0]; t[n - 1] = m[n - 2];
  for (let i = 1; i < n - 1; i++) t[i] = (m[i - 1] * m[i] <= 0) ? 0 : (m[i - 1] + m[i]) / 2;
  for (let i = 0; i < n - 1; i++) {
    if (Math.abs(m[i]) < 1e-9) { t[i] = 0; t[i + 1] = 0; }
    else {
      const a = t[i] / m[i], b = t[i + 1] / m[i], h = Math.hypot(a, b);
      if (h > 3) { t[i] = (3 / h) * a * m[i]; t[i + 1] = (3 / h) * b * m[i]; }
    }
  }
  let d = `M ${pts[0][0].toFixed(2)} ${pts[0][1].toFixed(2)}`;
  for (let i = 0; i < n - 1; i++) {
    const h = dx[i] / 3;
    const cx1 = pts[i][0] + h, cy1 = pts[i][1] + h * t[i];
    const cx2 = pts[i + 1][0] - h, cy2 = pts[i + 1][1] - h * t[i + 1];
    d += ` C ${cx1.toFixed(2)} ${cy1.toFixed(2)}, ${cx2.toFixed(2)} ${cy2.toFixed(2)}, ${pts[i + 1][0].toFixed(2)} ${pts[i + 1][1].toFixed(2)}`;
  }
  return d;
}

function drawMonotoneCanvas(ctx, pts) {
  const n = pts.length;
  if (n === 0) return;
  ctx.beginPath();
  ctx.moveTo(pts[0][0], pts[0][1]);
  if (n === 1) return;
  if (n === 2) { ctx.lineTo(pts[1][0], pts[1][1]); return; }
  const dx = new Array(n - 1), m = new Array(n - 1);
  for (let i = 0; i < n - 1; i++) {
    dx[i] = pts[i + 1][0] - pts[i][0];
    m[i] = dx[i] !== 0 ? (pts[i + 1][1] - pts[i][1]) / dx[i] : 0;
  }
  const t = new Array(n);
  t[0] = m[0]; t[n - 1] = m[n - 2];
  for (let i = 1; i < n - 1; i++) t[i] = (m[i - 1] * m[i] <= 0) ? 0 : (m[i - 1] + m[i]) / 2;
  for (let i = 0; i < n - 1; i++) {
    if (Math.abs(m[i]) < 1e-9) { t[i] = 0; t[i + 1] = 0; }
    else {
      const a = t[i] / m[i], b = t[i + 1] / m[i], h = Math.hypot(a, b);
      if (h > 3) { t[i] = (3 / h) * a * m[i]; t[i + 1] = (3 / h) * b * m[i]; }
    }
  }
  for (let i = 0; i < n - 1; i++) {
    const h = dx[i] / 3;
    ctx.bezierCurveTo(
      pts[i][0] + h, pts[i][1] + h * t[i],
      pts[i + 1][0] - h, pts[i + 1][1] - h * t[i + 1],
      pts[i + 1][0], pts[i + 1][1]
    );
  }
}

function getVisibleDaysWithRange() {
  const total = DATA.days.length;
  let startIdx = 0;
  if (state.range === "14") startIdx = Math.max(0, total - 14);
  else if (state.range === "30") startIdx = Math.max(0, total - 30);
  else if (state.range === "60") startIdx = Math.max(0, total - 60);
  return { startIdx, days: DATA.days.slice(startIdx) };
}

function getDailySource(metric) {
  if (metric === "prefill") return DATA.daily_prefill || DATA.daily_tokens || DATA.daily;
  if (metric === "tokens") return DATA.daily_tokens || DATA.daily;
  if (metric === "tokens_cap") return DATA.daily_tokens_cap || DATA.daily_tokens || DATA.daily;
  return DATA.daily;
}

function medianOf(arr) {
  if (!arr.length) return 0;
  const s = arr.slice().sort((a, b) => a - b);
  const mid = Math.floor(s.length / 2);
  return s.length % 2 ? s[mid] : Math.round((s[mid - 1] + s[mid]) / 2);
}

function computeInsights(startIdx, days) {
  const events = DATA.events || [];
  const selAgentIdx = state.agent === "ALL" ? -1 : DATA.agents.indexOf(state.agent);
  const cap = DATA.token_cap || 500;
  const useCap = state.metric === "tokens_cap";

  const tierDefs = [
    { key: "micro", label: "Micro (≤10 tok)", test: t => t <= 10, color: "#94A3B8" },
    { key: "short", label: "Short (11–40)", test: t => t >= 11 && t <= 40, color: "#60A5FA" },
    { key: "sub",   label: "Substantive (41–150)", test: t => t >= 41 && t <= 150, color: "#1A73E8" },
    { key: "deep",  label: "Deep (>150 tok)", test: t => t > 150, color: "#7C3AED" },
  ];
  const tiers = tierDefs.map(d => ({ ...d, count: 0, tokens: 0 }));

  const outcomeToks = [[], [], [], []];
  const outcomePf = [[], [], [], []];
  const byHour = Array.from({ length: 24 }, () => ({ count: 0, tokens: 0, prefill: 0 }));
  const byDow = Array.from({ length: 7 }, () => ({ count: 0, tokens: 0, prefill: 0, activeDays: new Set() }));
  const byChan = {};
  const sessStats = new Map();
  const dayAgents = new Map();
  const activeDateSet = new Set();

  let effToks = [];
  let pfNonZero = [];
  let totalPrefill = 0;
  let maxPrompt = { tokens: 0, date: "", agent: "" };
  let maxPrefill = { tokens: 0, date: "", agent: "" };

  for (let i = 0; i < events.length; i++) {
    const ev = events[i];
    const di = ev[0];
    if (di < startIdx) continue;
    const hr = ev[1], dow = ev[2], ai = ev[3], li = ev[4], ki = ev[5], rawTok = ev[6], si = ev[7], pfTok = ev[8] || 0;
    if (selAgentIdx !== -1 && ai !== selAgentIdx) continue;
    const tok = useCap ? Math.min(rawTok, cap) : rawTok;

    outcomeToks[li].push(tok);
    if (pfTok > 0) {
      outcomePf[li].push(pfTok);
      pfNonZero.push(pfTok);
    }
    totalPrefill += pfTok;
    byHour[hr].prefill += pfTok;
    byDow[dow].prefill += pfTok;
    if (pfTok > maxPrefill.tokens) {
      maxPrefill = { tokens: pfTok, date: DATA.days[di], agent: DATA.agents[ai] };
    }

    if (li === 3) continue; // skip excluded from effective decision insights

    effToks.push(tok);
    const dStr = DATA.days[di];
    activeDateSet.add(dStr);
    if (!dayAgents.has(di)) dayAgents.set(di, new Set());
    dayAgents.get(di).add(ai);

    for (let t = 0; t < tiers.length; t++) {
      if (tiers[t].test(rawTok)) {
        tiers[t].count++;
        tiers[t].tokens += tok;
        break;
      }
    }

    byHour[hr].count++;
    byHour[hr].tokens += tok;

    byDow[dow].count++;
    byDow[dow].tokens += tok;
    byDow[dow].activeDays.add(di);

    const kName = (DATA.kinds && DATA.kinds[ki]) || "message";
    if (!byChan[kName]) byChan[kName] = { count: 0, tokens: 0, prefill: 0 };
    byChan[kName].count++;
    byChan[kName].tokens += tok;
    byChan[kName].prefill += pfTok;

    let ss = sessStats.get(si);
    if (!ss) { ss = { count: 0, tokens: 0, prefill: 0, agent: DATA.agents[ai] }; sessStats.set(si, ss); }
    ss.count++;
    ss.tokens += tok;
    ss.prefill += pfTok;

    if (rawTok > maxPrompt.tokens) {
      maxPrompt = { tokens: rawTok, date: dStr, agent: DATA.agents[ai] };
    }
  }

  let curStreak = 0, bestStreak = 0, bestStart = "", bestEnd = "", run = 0, runStart = "";
  for (let i = 0; i < days.length; i++) {
    const d = days[i];
    if (activeDateSet.has(d)) {
      if (run === 0) runStart = d;
      run++;
      if (run > bestStreak) { bestStreak = run; bestStart = runStart; bestEnd = d; }
    } else {
      run = 0;
    }
  }
  for (let i = days.length - 1; i >= 0; i--) {
    if (activeDateSet.has(days[i])) curStreak++;
    else if (i === days.length - 1) continue;
    else break;
  }

  let multiAgentDays = 0;
  for (const s of dayAgents.values()) if (s.size >= 2) multiAgentDays++;

  const totalEff = effToks.length;
  const totalTok = effToks.reduce((a, b) => a + b, 0);
  const medTok = medianOf(effToks);
  const medPrefill = medianOf(pfNonZero);
  const avgPrefill = pfNonZero.length ? Math.round(totalPrefill / pfNonZero.length) : 0;
  const sortedEff = effToks.slice().sort((a, b) => a - b);
  const p90Tok = sortedEff.length ? sortedEff[Math.floor(sortedEff.length * 0.9)] : 0;

  let peakHour = 0, deepestHour = 0, deepestAvg = 0;
  let nightCount = 0;
  for (let h = 0; h < 24; h++) {
    if (byHour[h].count > byHour[peakHour].count) peakHour = h;
    if (byHour[h].count >= 5) {
      const avg = byHour[h].tokens / byHour[h].count;
      if (avg > deepestAvg) { deepestAvg = avg; deepestHour = h; }
    }
    if (h >= 22 || h <= 3) nightCount += byHour[h].count;
  }

  return {
    tiers, outcomeToks, outcomePf, byHour, byDow, byChan,
    totalEff, totalTok, totalPrefill, medTok, medPrefill, avgPrefill, p90Tok,
    pfTurns: pfNonZero.length,
    curStreak, bestStreak, bestStart, bestEnd,
    sessionCount: sessStats.size,
    multiAgentDays, activeDayCount: activeDateSet.size,
    peakHour, deepestHour, deepestAvg, nightCount, maxPrompt, maxPrefill,
  };
}

async function fetchStats() {
  const res = await fetch("/api/stats");
  DATA = await res.json();
  render();
}

async function triggerRefresh() {
  const btn = document.getElementById("refresh-btn");
  if (btn) btn.textContent = IS_HUD ? "…" : "Syncing…";
  try {
    const res = await fetch("/api/refresh", { method: "POST" });
    DATA = await res.json();
    render();
  } finally {
    const b2 = document.getElementById("refresh-btn");
    if (b2) b2.textContent = IS_HUD ? "↻" : "↻ Refresh";
  }
}

function buildSeries(days, metric, selAgents) {
  const src = getDailySource(metric);
  const srcCnt = DATA.daily;
  const srcTok = DATA.daily_tokens || DATA.daily;
  const srcCap = DATA.daily_tokens_cap || srcTok;
  const srcPf = DATA.daily_prefill || srcTok;
  const includeSkip = metric === "prefill";
  return days.map(d => {
    let nr = 0, wa = 0, ag = 0, sk = 0;
    let cntTot = 0, tokTot = 0, capTot = 0, pfTot = 0;
    const perAgent = {};
    for (const a of selAgents) {
      const c = src[d][a];
      nr += c[0]; wa += c[1]; ag += c[2]; sk += c[3];
      perAgent[a] = c[0] + c[1] + c[2] + (includeSkip ? c[3] : 0);
      const cc = srcCnt[d][a], ct = srcTok[d][a], cp = srcCap[d][a], cpf = srcPf[d][a];
      cntTot += cc[0] + cc[1] + cc[2];
      tokTot += ct[0] + ct[1] + ct[2];
      capTot += cp[0] + cp[1] + cp[2];
      pfTot += cpf[0] + cpf[1] + cpf[2] + cpf[3];
    }
    return {
      d, nr, wa, ag, sk,
      tot: nr + wa + ag + (includeSkip ? sk : 0),
      cntTot, tokTot, capTot, pfTot, perAgent,
    };
  });
}

function export4x5Png() {
  if (!DATA) return;
  const { days } = getVisibleDaysWithRange();
  const selAgents = state.agent === "ALL" ? DATA.agents : [state.agent];
  const isTok = state.metric !== "decisions";
  const isPf = state.metric === "prefill";
  const pal = isPf ? PREFILL_COLORS : DECISION_COLORS;
  const mainCol = isPf ? DECISION_LINE_COLORS.prefill : DECISION_LINE_COLORS.total;
  const series = buildSeries(days, state.metric, selAgents);
  const smoothWin = series.length <= 16 ? 5 : 7;

  const W = 1600, H = 2000;
  const c = document.createElement("canvas");
  c.width = W; c.height = H;
  const ctx = c.getContext("2d");

  ctx.fillStyle = "#FBFBFB";
  ctx.fillRect(0, 0, W, H);
  ctx.fillStyle = "#1F2328";
  ctx.font = "700 58px -apple-system, BlinkMacSystemFont, Helvetica Neue, Arial, sans-serif";
  const titleTxt = state.metric === "decisions"
    ? "Daily effective decisions"
    : isPf
      ? "Daily human prefill (agent replies)"
      : state.metric === "tokens_cap"
        ? "Daily human decode (≤500 cap)"
        : "Daily human decode (decision tokens)";
  ctx.fillText(titleTxt, 124, 184);

  const scope = state.agent === "ALL" ? "Claude Code, Antigravity, Codex & Orca" : state.agent;
  const yr = days[days.length - 1].slice(0, 4);
  const chartTag = state.chart === "smoothed" ? ` · ${smoothWin}d smoothed` : state.chart === "line" ? " · daily line" : "";
  const pfTag = isPf ? " · attributed to reply date" : "";
  ctx.fillStyle = "#5F6368";
  ctx.font = "400 34px -apple-system, BlinkMacSystemFont, Helvetica Neue, Arial, sans-serif";
  ctx.fillText(`${scope}, ${fmtDate(days[0])} – ${fmtDate(days[days.length - 1])}, ${yr}${chartTag}${pfTag}`, 124, 272);

  const drawSw = (x, y, col, lbl, isLine) => {
    ctx.fillStyle = col;
    if (isLine) ctx.fillRect(x, y + 13, 40, 8);
    else ctx.fillRect(x, y, 34, 34);
    ctx.fillStyle = "#1F2328";
    ctx.font = "400 35px -apple-system, BlinkMacSystemFont, Helvetica Neue, Arial, sans-serif";
    ctx.fillText(lbl, x + 54, y + 29);
  };

  if (state.mode === "decision") {
    if (state.chart === "bar") {
      drawSw(124, 370, pal.no_rec, isPf ? "Led to proactive decision" : "No agent recommendation", false);
      drawSw(784, 370, pal.went_against, "Went against the agent", false);
      drawSw(124, 450, isPf ? pal.agreed : "#DADCE0", "Agreed with the agent", false);
      if (isPf) drawSw(784, 450, pal.skip, "Led to follow-up Q (skip)", false);
    } else {
      drawSw(124, 370, mainCol, state.chart === "smoothed" ? `${smoothWin}d smoothed total` : "Daily total", true);
      drawSw(720, 370, DECISION_LINE_COLORS.went_against, "Went against", true);
      drawSw(1120, 370, DECISION_LINE_COLORS.agreed, "Agreed", true);
      if (state.chart === "smoothed") drawSw(124, 446, "#C5CED8", "Raw daily", true);
    }
  } else {
    const coords = [[124, 370], [560, 370], [980, 370], [124, 446]];
    DATA.agents.forEach((a, idx) => drawSw(coords[idx][0], coords[idx][1], AGENT_COLORS[a], a, state.chart !== "bar"));
  }

  ctx.fillStyle = "#1F2328";
  ctx.font = "500 38px -apple-system, BlinkMacSystemFont, Helvetica Neue, Arial, sans-serif";
  ctx.fillText(isPf ? "Agent reply tokens read" : isTok ? "Decision tokens" : "Decisions", 124, 594);

  const smoothTot = rollingMean(series.map(s => s.tot), smoothWin);
  let maxV;
  if (state.chart === "smoothed" && state.mode === "agent") {
    maxV = Math.max(5, ...DATA.agents.flatMap(a => rollingMean(series.map(s => s.perAgent[a] || 0), smoothWin)));
  } else if (state.chart === "smoothed") {
    maxV = Math.max(5, ...series.map(s => s.tot), ...smoothTot);
  } else if (state.chart === "line" && state.mode === "agent") {
    maxV = Math.max(5, ...series.flatMap(s => DATA.agents.map(a => s.perAgent[a] || 0)));
  } else {
    maxV = Math.max(5, ...series.map(s => s.tot));
  }
  const { step, yMax } = niceAxis(maxV);

  const padL = 124, plotL = 266, plotR = W - 124, plotT = 702, plotB = 1800;
  const plotW = plotR - plotL, plotH = plotB - plotT;

  for (let yv = 0; yv <= yMax; yv += step) {
    const y = plotB - (yv / yMax) * plotH;
    ctx.strokeStyle = yv === 0 ? "#5F6368" : "#E6E8EB";
    ctx.lineWidth = yv === 0 ? 4.4 : 2.4;
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(plotR, y); ctx.stroke();
    ctx.fillStyle = "#5F6368";
    ctx.font = "400 36px -apple-system, BlinkMacSystemFont, Helvetica Neue, Arial, sans-serif";
    ctx.fillText(isTok ? fmtCompact(yv) : String(yv), padL + 4, y - 16);
  }

  const slot = plotW / Math.max(1, series.length);
  const xAt = i => plotL + i * slot + slot / 2;
  const yAt = v => plotB - (v / yMax) * plotH;

  if (state.chart === "bar") {
    const bw = Math.max(4, slot * 0.74);
    const gap = 3.2;
    series.forEach((s, i) => {
      const x = plotL + i * slot + (slot - bw) / 2;
      const segs = state.mode === "decision"
        ? (isPf
          ? [[s.nr, pal.no_rec], [s.wa, pal.went_against], [s.ag, pal.agreed], [s.sk, pal.skip]]
          : [[s.nr, pal.no_rec], [s.wa, pal.went_against], [s.ag, "#DADCE0"]])
        : DATA.agents.map(a => [s.perAgent[a] || 0, AGENT_COLORS[a]]);
      let acc = 0;
      segs.filter(z => z[0] > 0).forEach(([v, col], k) => {
        const yb = yAt(acc), yt = yAt(acc + v);
        let h = yb - yt;
        if (k > 0 && h > gap + 2) h -= gap;
        if (h > 1) { ctx.fillStyle = col; ctx.fillRect(x, yt, bw, h); }
        acc += v;
      });
    });
  } else {
    const isSm = state.chart === "smoothed";
    if (state.mode === "decision") {
      if (isSm) {
        ctx.strokeStyle = isPf ? "rgba(14,165,164,0.22)" : "rgba(26,115,232,0.22)";
        ctx.lineWidth = 3.2;
        ctx.beginPath();
        series.forEach((s, i) => { const x = xAt(i), y = yAt(s.tot); i ? ctx.lineTo(x, y) : ctx.moveTo(x, y); });
        ctx.stroke();
      }
      const mainVals = isSm ? smoothTot : series.map(s => s.tot);
      const pts = mainVals.map((v, i) => [xAt(i), yAt(v)]);
      ctx.save();
      if (isSm) drawMonotoneCanvas(ctx, pts);
      else { ctx.beginPath(); pts.forEach((p, i) => i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1])); }
      ctx.lineTo(pts[pts.length - 1][0], plotB);
      ctx.lineTo(pts[0][0], plotB);
      ctx.closePath();
      const grad = ctx.createLinearGradient(0, plotT, 0, plotB);
      grad.addColorStop(0, isPf ? "rgba(14,165,164,0.22)" : "rgba(26,115,232,0.22)");
      grad.addColorStop(1, isPf ? "rgba(14,165,164,0.01)" : "rgba(26,115,232,0.01)");
      ctx.fillStyle = grad;
      ctx.fill();
      ctx.restore();

      const waVals = isSm ? rollingMean(series.map(s => s.wa), smoothWin) : series.map(s => s.wa);
      const agVals = isSm ? rollingMean(series.map(s => s.ag), smoothWin) : series.map(s => s.ag);
      [[waVals, DECISION_LINE_COLORS.went_against], [agVals, DECISION_LINE_COLORS.agreed]].forEach(([vals, col]) => {
        const sPts = vals.map((v, i) => [xAt(i), yAt(v)]);
        ctx.strokeStyle = col; ctx.lineWidth = 4.2;
        if (isSm) drawMonotoneCanvas(ctx, sPts);
        else { ctx.beginPath(); sPts.forEach((p, i) => i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1])); }
        ctx.stroke();
      });

      ctx.strokeStyle = mainCol; ctx.lineWidth = 6.5;
      if (isSm) drawMonotoneCanvas(ctx, pts);
      else { ctx.beginPath(); pts.forEach((p, i) => i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1])); }
      ctx.stroke();
    } else {
      DATA.agents.forEach(a => {
        const raw = series.map(s => s.perAgent[a] || 0);
        if (raw.every(v => v === 0)) return;
        const vals = isSm ? rollingMean(raw, smoothWin) : raw;
        const pts = vals.map((v, i) => [xAt(i), yAt(v)]);
        ctx.strokeStyle = AGENT_COLORS[a]; ctx.lineWidth = 5.5;
        if (isSm) drawMonotoneCanvas(ctx, pts);
        else { ctx.beginPath(); pts.forEach((p, i) => i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1])); }
        ctx.stroke();
      });
    }
  }

  const tickN = Math.min(5, series.length);
  const stepI = Math.max(1, Math.floor((series.length - 1) / Math.max(1, tickN - 1)));
  ctx.fillStyle = "#5F6368";
  ctx.font = "400 36px -apple-system, BlinkMacSystemFont, Helvetica Neue, Arial, sans-serif";
  ctx.textAlign = "center";
  for (let i = 0; i < series.length; i += stepI) {
    if (i > series.length - 1 - stepI * 0.4 && i !== series.length - 1) continue;
    ctx.fillText(fmtDate(series[i].d), xAt(i), plotB + 60);
  }
  ctx.textAlign = "right";
  ctx.fillText(fmtDate(series[series.length - 1].d), plotR, plotB + 60);
  ctx.textAlign = "left";

  const totDec = series.reduce((a, b) => a + b.cntTot, 0);
  const totDecodeTok = series.reduce((a, b) => a + b.tokTot, 0);
  const totPrefillTok = series.reduce((a, b) => a + b.pfTot, 0);
  const ratio = totDecodeTok ? (totPrefillTok / totDecodeTok).toFixed(1) : "0.0";
  const act = series.filter(s => s.cntTot > 0).length;
  ctx.fillStyle = "#80868B";
  ctx.font = "400 26px -apple-system, BlinkMacSystemFont, Helvetica Neue, Arial, sans-serif";
  const footer = isPf
    ? `${fmtCompact(totPrefillTok)} human prefill tokens read (${act} active days)  ·  Human decode ${fmtCompact(totDecodeTok)}  ·  Prefill:Decode ${ratio}:1`
    : isTok
      ? `${fmtCompact(series.reduce((a,b)=>a+b.tot,0))} decode tokens across ${totDec.toLocaleString()} decisions  ·  Prefill ${fmtCompact(totPrefillTok)} (${ratio}:1)`
      : `${totDec.toLocaleString()} effective decisions (${act} active days)  ·  Decode ${fmtCompact(totDecodeTok)}  ·  Prefill ${fmtCompact(totPrefillTok)} (${ratio}:1)`;
  ctx.fillText(footer, 124, 1938);

  const a = document.createElement("a");
  a.download = `agent-decisions-${state.metric}-${state.chart}-${state.agent.toLowerCase().replace(/\s+/g,'-')}-${state.range}.png`;
  a.href = c.toDataURL("image/png");
  a.click();
}

function renderHud() {
  document.body.classList.add("hud-mode");
  const t = DATA.today_summary;
  const isPf = state.hudMetric === "prefill";
  const isTok = state.hudMetric !== "decisions";
  const src = isPf ? (DATA.daily_prefill || DATA.daily_tokens || DATA.daily)
    : isTok ? (DATA.daily_tokens || DATA.daily) : DATA.daily;
  const pal = isPf ? PREFILL_COLORS : DECISION_COLORS;
  const strokeCol = isPf ? "#0EA5A4" : "#1A73E8";

  const last14 = DATA.days.slice(-14).map(d => {
    let nr = 0, wa = 0, ag = 0, sk = 0, cnt = 0, tok = 0, pf = 0;
    for (const a of DATA.agents) {
      const c = src[d][a]; nr += c[0]; wa += c[1]; ag += c[2]; sk += c[3];
      const cc = DATA.daily[d][a], ct = (DATA.daily_tokens || DATA.daily)[d][a], cpf = (DATA.daily_prefill || ct)[d][a];
      cnt += cc[0] + cc[1] + cc[2];
      tok += ct[0] + ct[1] + ct[2];
      pf += cpf[0] + cpf[1] + cpf[2] + cpf[3];
    }
    return { d, nr, wa, ag, sk, tot: nr + wa + ag + (isPf ? sk : 0), cnt, tok, pf };
  });

  let totalAll = 0, totalTokAll = 0, totalPfAll = 0, activeAll = 0;
  for (const d of DATA.days) {
    let dayT = 0;
    for (const a of DATA.agents) {
      const c = DATA.daily[d][a], ct = (DATA.daily_tokens || DATA.daily)[d][a], cpf = (DATA.daily_prefill || ct)[d][a];
      dayT += c[0] + c[1] + c[2];
      totalTokAll += ct[0] + ct[1] + ct[2];
      totalPfAll += cpf[0] + cpf[1] + cpf[2] + cpf[3];
    }
    if (dayT > 0) activeAll++;
    totalAll += dayT;
  }
  const pfRatio = totalTokAll ? (totalPfAll / totalTokAll).toFixed(1) : "0.0";
  const max14 = Math.max(isPf ? 500 : isTok ? 100 : 10, ...last14.map(s => s.tot));

  const W = 310, H = 74, padB = 14, padT = 5, plotH = H - padB - padT;
  const slot = W / Math.max(1, last14.length), bw = Math.max(6, Math.min(20, slot * 0.68));
  let chartSvg = "";

  if (!state.hudSmooth) {
    last14.forEach((s, i) => {
      const x = i * slot + (slot - bw) / 2;
      const segs = isPf
        ? [[s.nr, pal.no_rec], [s.wa, pal.went_against], [s.ag, pal.agreed], [s.sk, pal.skip]]
        : [[s.nr, pal.no_rec], [s.wa, pal.went_against], [s.ag, pal.agreed]];
      let acc = 0;
      segs.filter(z => z[0] > 0).forEach(([v, col]) => {
        const yb = padT + plotH - (acc / max14) * plotH;
        const yt = padT + plotH - ((acc + v) / max14) * plotH;
        chartSvg += `<rect x="${x.toFixed(1)}" y="${yt.toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(1, yb - yt).toFixed(1)}" rx="1.2" fill="${col}"/>`;
        acc += v;
      });
    });
  } else {
    const rawPts = last14.map((s, i) => [i * slot + slot / 2, padT + plotH - (s.tot / max14) * plotH]);
    const smVals = rollingMean(last14.map(s => s.tot), 4);
    const smPts = smVals.map((v, i) => [i * slot + slot / 2, padT + plotH - (v / max14) * plotH]);
    const rawD = rawPts.map((p, i) => `${i ? "L" : "M"} ${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join(" ");
    const smD = monotoneSplinePath(smPts);
    const areaD = `${smD} L ${smPts[smPts.length - 1][0].toFixed(1)} ${padT + plotH} L ${smPts[0][0].toFixed(1)} ${padT + plotH} Z`;
    chartSvg += `<path d="${areaD}" fill="${isPf ? 'rgba(14,165,164,0.16)' : 'rgba(26,115,232,0.16)'}"/>`;
    chartSvg += `<path d="${rawD}" fill="none" stroke="${isPf ? 'rgba(14,165,164,0.28)' : 'rgba(26,115,232,0.28)'}" stroke-width="1.2" stroke-dasharray="2,2"/>`;
    chartSvg += `<path d="${smD}" fill="none" stroke="${strokeCol}" stroke-width="2.2" stroke-linecap="round"/>`;
  }

  last14.forEach((s, i) => {
    const cx = i * slot + slot / 2;
    if (i === 0) chartSvg += `<text x="2" y="${H - 1}" text-anchor="start" font-size="8.5" fill="var(--sub)">${fmtDate(s.d)}</text>`;
    else if (i === Math.floor(last14.length / 2) && last14.length > 4) chartSvg += `<text x="${cx.toFixed(1)}" y="${H - 1}" text-anchor="middle" font-size="8.5" fill="var(--sub)">${fmtDate(s.d)}</text>`;
    else if (i === last14.length - 1 && last14.length > 1) chartSvg += `<text x="${W - 2}" y="${H - 1}" text-anchor="end" font-size="8.5" fill="var(--sub)">${fmtDate(s.d)}</text>`;
    chartSvg += `<rect class="hud-hit" data-i="${i}" x="${(i * slot).toFixed(1)}" y="0" width="${slot.toFixed(1)}" height="${H}" fill="transparent"/>`;
  });

  const pills = DATA.agents.map(a => {
    let totA = 0;
    for (const d of DATA.days) { const c = src[d][a]; totA += c[0] + c[1] + c[2] + (isPf ? c[3] : 0); }
    const tdA = isPf ? ((t.prefill_by_agent && t.prefill_by_agent[a]) || 0)
      : isTok ? ((t.tokens_by_agent && t.tokens_by_agent[a]) || 0)
      : (t.by_agent[a] || 0);
    return `<div class="hud-pill">
      <div class="hud-pill-name"><span class="dot" style="background:${AGENT_COLORS[a]};width:6px;height:6px;flex-shrink:0"></span>${AGENT_SHORT[a]}</div>
      <div class="hud-pill-val">${isTok ? fmtCompact(tdA) : tdA}<span class="hud-pill-sub">${fmtCompact(totA)} tot</span></div>
    </div>`;
  }).join("");

  const todayBig = isPf ? fmtCompact(t.prefill || 0) : isTok ? fmtCompact(t.tokens || 0) : String(t.eff);
  const todayLbl = isPf ? `prefill · ${fmtCompact(t.tokens || 0)} dec`
    : isTok ? `decode · ${fmtCompact(t.prefill || 0)} pre`
    : `dec · ${fmtCompact(t.tokens || 0)} / ${fmtCompact(t.prefill || 0)}`;
  const mBtnLbl = isPf ? "pre" : isTok ? "dec" : "#";
  const mBtnCls = isPf ? "on-pf" : isTok ? "on" : "";

  document.getElementById("root").innerHTML = `<div class="hud">
    <div class="hud-top">
      <div class="hud-big">
        <span class="hud-num">${todayBig}</span>
        <span class="hud-lbl">${todayLbl}</span>
      </div>
      <div class="hud-btns">
        <button class="hud-btn ${mBtnCls}" id="hud-metric-btn" title="Cycle Decisions / Decode / Prefill">${mBtnLbl}</button>
        <button class="hud-btn ${state.hudSmooth ? 'on' : ''}" id="hud-chart-btn" title="Toggle Bar vs Smoothed Line">${state.hudSmooth ? '∿' : '▊'}</button>
        <button class="hud-btn" id="refresh-btn" onclick="triggerRefresh()" title="Sync transcripts">↻</button>
        <button class="hud-btn" onclick="window.open('/','_blank')" title="Open full dashboard">↗</button>
      </div>
    </div>
    <div class="hud-meta">
      <span>All: <b>${totalAll.toLocaleString()}</b> · <b>${fmtCompact(totalTokAll)}</b> dec · <b>${fmtCompact(totalPfAll)}</b> pre</span>
      <span>Pre:Dec <b>${pfRatio}:1</b></span>
    </div>
    <div class="hud-chart">
      <svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block">${chartSvg}</svg>
    </div>
    <div class="hud-agents">${pills}</div>
  </div>`;

  document.getElementById("hud-metric-btn").onclick = () => {
    const order = ["decisions", "tokens", "prefill"];
    state.hudMetric = order[(order.indexOf(state.hudMetric) + 1) % order.length];
    renderHud();
  };
  document.getElementById("hud-chart-btn").onclick = () => {
    state.hudSmooth = !state.hudSmooth;
    renderHud();
  };

  const tt = document.getElementById("tooltip");
  document.querySelectorAll(".hud-hit").forEach(el => {
    el.addEventListener("mousemove", e => {
      const s = last14[Number(el.dataset.i)];
      tt.innerHTML = `<div class="tt-date">${s.d}</div>
        <div class="tt-row"><span>Decisions</span><span>${s.cnt}</span></div>
        <div class="tt-row"><span>Decode tok</span><span>${s.tok.toLocaleString()}</span></div>
        <div class="tt-row"><span>Prefill tok</span><span>${s.pf.toLocaleString()}</span></div>`;
      tt.style.display = "block";
      tt.style.left = Math.min(window.innerWidth - 160, e.clientX + 10) + "px";
      tt.style.top = Math.max(6, e.clientY - 75) + "px";
    });
    el.addEventListener("mouseleave", () => tt.style.display = "none");
  });
}

function renderFull() {
  const { startIdx, days } = getVisibleDaysWithRange();
  const selAgents = state.agent === "ALL" ? DATA.agents : [state.agent];
  const isTok = state.metric !== "decisions";
  const isPf = state.metric === "prefill";
  const pal = isPf ? PREFILL_COLORS : DECISION_COLORS;
  const mainLineCol = isPf ? DECISION_LINE_COLORS.prefill : DECISION_LINE_COLORS.total;
  const series = buildSeries(days, state.metric, selAgents);
  const insights = computeInsights(startIdx, days);

  let sumNR = 0, sumWA = 0, sumAG = 0, sumSk = 0, activeDays = 0;
  let peakVal = 0, peakDate = "";
  let tokTotal = 0, tokCapTotal = 0, pfTotal = 0;
  for (const d of days) {
    let dayEff = 0;
    for (const a of selAgents) {
      const c = DATA.daily[d][a];
      sumNR += c[0]; sumWA += c[1]; sumAG += c[2]; sumSk += c[3];
      dayEff += c[0] + c[1] + c[2];
      const ct = (DATA.daily_tokens || DATA.daily)[d][a];
      const cp = (DATA.daily_tokens_cap || ct)[d][a];
      const cpf = (DATA.daily_prefill || ct)[d][a];
      tokTotal += ct[0] + ct[1] + ct[2];
      tokCapTotal += cp[0] + cp[1] + cp[2];
      pfTotal += cpf[0] + cpf[1] + cpf[2] + cpf[3];
    }
    if (dayEff > 0) activeDays++;
  }
  series.forEach(s => { if (s.tot > peakVal) { peakVal = s.tot; peakDate = s.d; } });

  const eff = sumNR + sumWA + sumAG;
  const raw = eff + sumSk;
  const recT = sumWA + sumAG;
  const agreePct = recT ? (100 * sumAG / recT).toFixed(1) : "—";
  const activeDecode = state.metric === "tokens_cap" ? tokCapTotal : tokTotal;
  const pfRatio = tokTotal ? (pfTotal / tokTotal).toFixed(1) : "0.0";
  const avgActDec = activeDays ? (eff / activeDays).toFixed(1) : "0.0";
  const avgActTok = activeDays ? Math.round(activeDecode / activeDays) : 0;
  const avgActPf = activeDays ? Math.round(pfTotal / activeDays) : 0;
  const avgTokPerDec = eff ? Math.round(activeDecode / eff) : 0;
  const t = DATA.today_summary;
  const yr = days[days.length - 1].slice(0, 4);

  // ===== MAIN CHART SVG =====
  const W = 980, H = 315, padL = 52, padR = 14, padT = 18, padB = 28;
  const plotW = W - padL - padR, plotH = H - padT - padB;
  const smoothWin = series.length <= 16 ? 5 : 7;
  const smoothTot = rollingMean(series.map(s => s.tot), smoothWin);

  let maxVal;
  if (state.chart === "smoothed" && state.mode === "agent") {
    maxVal = Math.max(5, ...DATA.agents.flatMap(a => rollingMean(series.map(s => s.perAgent[a] || 0), smoothWin)));
  } else if (state.chart === "smoothed") {
    maxVal = Math.max(5, ...series.map(s => s.tot), ...smoothTot);
  } else if (state.chart === "line" && state.mode === "agent") {
    maxVal = Math.max(5, ...series.flatMap(s => DATA.agents.map(a => s.perAgent[a] || 0)));
  } else {
    maxVal = Math.max(5, ...series.map(s => s.tot));
  }
  const { step: niceStep, yMax } = niceAxis(maxVal);

  const slot = plotW / Math.max(1, series.length);
  const xAt = i => padL + i * slot + slot / 2;
  const yAt = v => padT + plotH - (v / yMax) * plotH;

  let svg = `<svg class="bar-svg" viewBox="0 0 ${W} ${H}">
    <defs>
      <linearGradient id="areaGrad" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="${mainLineCol}" stop-opacity="0.22"/>
        <stop offset="100%" stop-color="${mainLineCol}" stop-opacity="0.01"/>
      </linearGradient>
    </defs>`;

  for (let yv = 0; yv <= yMax; yv += niceStep) {
    const y = yAt(yv);
    svg += `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="${yv === 0 ? 'var(--axis)' : 'var(--grid)'}" stroke-width="${yv === 0 ? 1.5 : 1}"/>`;
    svg += `<text x="2" y="${(y - 3).toFixed(1)}" font-size="11" fill="var(--sub)">${isTok ? fmtCompact(yv) : yv}</text>`;
  }

  if (state.chart === "bar") {
    const bw = Math.max(2.5, Math.min(20, slot * 0.72));
    series.forEach((s, i) => {
      const x = padL + i * slot + (slot - bw) / 2;
      const segs = state.mode === "decision"
        ? (isPf
          ? [[s.nr, pal.no_rec], [s.wa, pal.went_against], [s.ag, pal.agreed], [s.sk, pal.skip]]
          : [[s.nr, pal.no_rec], [s.wa, pal.went_against], [s.ag, pal.agreed]])
        : DATA.agents.map(a => [s.perAgent[a] || 0, AGENT_COLORS[a]]);
      let acc = 0;
      segs.filter(z => z[0] > 0).forEach(([v, col], k) => {
        const yb = yAt(acc), yt = yAt(acc + v);
        let h = yb - yt;
        if (k > 0 && h > 2) h -= 1;
        if (h > 0.3) svg += `<rect x="${x.toFixed(2)}" y="${yt.toFixed(2)}" width="${bw.toFixed(2)}" height="${h.toFixed(2)}" fill="${col}"/>`;
        acc += v;
      });
    });
  } else {
    const isSm = state.chart === "smoothed";
    if (state.mode === "decision") {
      if (isSm) {
        const rawD = series.map((s, i) => `${i ? "L" : "M"} ${xAt(i).toFixed(2)} ${yAt(s.tot).toFixed(2)}`).join(" ");
        svg += `<path d="${rawD}" fill="none" stroke="${isPf ? 'rgba(14,165,164,0.24)' : 'rgba(26,115,232,0.22)'}" stroke-width="1.3" stroke-dasharray="3,2"/>`;
      }
      const mainVals = isSm ? smoothTot : series.map(s => s.tot);
      const pts = mainVals.map((v, i) => [xAt(i), yAt(v)]);
      const mainPath = isSm ? monotoneSplinePath(pts) : pts.map((p, i) => `${i ? "L" : "M"} ${p[0].toFixed(2)} ${p[1].toFixed(2)}`).join(" ");
      const areaPath = `${mainPath} L ${pts[pts.length - 1][0].toFixed(2)} ${(padT + plotH).toFixed(2)} L ${pts[0][0].toFixed(2)} ${(padT + plotH).toFixed(2)} Z`;
      svg += `<path d="${areaPath}" fill="url(#areaGrad)"/>`;

      const waVals = isSm ? rollingMean(series.map(s => s.wa), smoothWin) : series.map(s => s.wa);
      const agVals = isSm ? rollingMean(series.map(s => s.ag), smoothWin) : series.map(s => s.ag);
      const subLines = [[waVals, DECISION_LINE_COLORS.went_against], [agVals, DECISION_LINE_COLORS.agreed]];
      if (isPf) {
        const skVals = isSm ? rollingMean(series.map(s => s.sk), smoothWin) : series.map(s => s.sk);
        subLines.push([skVals, DECISION_LINE_COLORS.skip]);
      }
      subLines.forEach(([vals, col]) => {
        const cPts = vals.map((v, i) => [xAt(i), yAt(v)]);
        const cD = isSm ? monotoneSplinePath(cPts) : cPts.map((p, i) => `${i ? "L" : "M"} ${p[0].toFixed(2)} ${p[1].toFixed(2)}`).join(" ");
        svg += `<path d="${cD}" fill="none" stroke="${col}" stroke-width="1.6" opacity="0.85" stroke-linecap="round"/>`;
      });

      svg += `<path d="${mainPath}" fill="none" stroke="${mainLineCol}" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>`;
      if (!isSm && series.length <= 35) {
        pts.forEach(p => { svg += `<circle cx="${p[0].toFixed(1)}" cy="${p[1].toFixed(1)}" r="2.7" fill="${mainLineCol}"/>`; });
      }
    } else {
      DATA.agents.forEach(a => {
        const rawV = series.map(s => s.perAgent[a] || 0);
        if (rawV.every(v => v === 0)) return;
        const vals = isSm ? rollingMean(rawV, smoothWin) : rawV;
        const pts = vals.map((v, i) => [xAt(i), yAt(v)]);
        const dPath = isSm ? monotoneSplinePath(pts) : pts.map((p, i) => `${i ? "L" : "M"} ${p[0].toFixed(2)} ${p[1].toFixed(2)}`).join(" ");
        svg += `<path d="${dPath}" fill="none" stroke="${AGENT_COLORS[a]}" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>`;
      });
    }
  }

  svg += `<line id="hover-guide" x1="0" y1="${padT}" x2="0" y2="${padT + plotH}" stroke="var(--sub)" stroke-width="1" stroke-dasharray="3,3" opacity="0"/>`;
  series.forEach((s, i) => {
    svg += `<rect class="bar-hit" data-idx="${i}" x="${(padL + i * slot).toFixed(2)}" y="${padT}" width="${slot.toFixed(2)}" height="${plotH}" fill="transparent" style="cursor:pointer"/>`;
  });

  const tickCount = Math.min(7, Math.max(2, Math.floor(series.length / 18) + 2));
  const stepIdx = Math.max(1, Math.floor((series.length - 1) / Math.max(1, tickCount - 1)));
  const ticks = [];
  for (let i = 0; i < series.length; i += stepIdx) ticks.push(i);
  if (ticks[ticks.length - 1] !== series.length - 1) {
    if (series.length - 1 - ticks[ticks.length - 1] < series.length * 0.08) ticks.pop();
    ticks.push(series.length - 1);
  }
  ticks.forEach(i => {
    svg += `<text x="${xAt(i).toFixed(1)}" y="${H - 6}" text-anchor="middle" font-size="11" fill="var(--sub)">${fmtDate(series[i].d)}</text>`;
  });
  svg += `</svg>`;

  const legendHtml = state.mode === "decision"
    ? (state.chart === "bar"
      ? `<span class="legend-item"><span class="swatch" style="background:${pal.no_rec}"></span>${isPf ? "Led to proactive decision" : "No agent recommendation"}</span>
         <span class="legend-item"><span class="swatch" style="background:${pal.went_against}"></span>Went against</span>
         <span class="legend-item"><span class="swatch" style="background:${pal.agreed}"></span>Agreed</span>
         ${isPf ? `<span class="legend-item"><span class="swatch" style="background:${pal.skip}"></span>Follow-up Q (skip)</span>` : ""}`
      : `<span class="legend-item"><span class="swatch-line" style="background:${mainLineCol}"></span>${state.chart === "smoothed" ? smoothWin + "d Smoothed Total" : "Daily Total"}</span>
         <span class="legend-item"><span class="swatch-line" style="background:${DECISION_LINE_COLORS.went_against}"></span>Went against</span>
         <span class="legend-item"><span class="swatch-line" style="background:${DECISION_LINE_COLORS.agreed}"></span>Agreed</span>
         ${isPf ? `<span class="legend-item"><span class="swatch-line" style="background:${DECISION_LINE_COLORS.skip}"></span>Follow-up Q</span>` : ""}
         ${state.chart === "smoothed" ? `<span class="legend-item"><span class="swatch-line" style="background:${isPf ? 'rgba(14,165,164,0.34)' : 'rgba(26,115,232,0.32)'}"></span>Raw daily</span>` : ''}`)
    : DATA.agents.map(a => `<span class="legend-item"><span class="${state.chart === 'bar' ? 'swatch' : 'swatch-line'}" style="background:${AGENT_COLORS[a]}"></span>${a}</span>`).join("");

  const chartNote = (state.chart === "smoothed"
    ? `${smoothWin}-day rolling average · monotone cubic spline`
    : state.chart === "line" ? "Daily trajectory" : "Daily stacked bars")
    + (isPf ? " · attributed to human reply date" : "");

  // ===== HUMAN LLM PROFILE (PREFILL vs DECODE) =====
  const pfSharePct = (pfTotal + tokTotal) ? (100 * pfTotal / (pfTotal + tokTotal)) : 0;
  const decSharePct = (pfTotal + tokTotal) ? (100 * tokTotal / (pfTotal + tokTotal)) : 0;
  const readPages = Math.round(pfTotal / 500);
  const writePages = Math.round(tokTotal / 500);

  const agentRatios = DATA.agents.map(a => {
    let aDec = 0, aPf = 0;
    for (const d of days) {
      const ct = (DATA.daily_tokens || DATA.daily)[d][a];
      const cpf = (DATA.daily_prefill || ct)[d][a];
      aDec += ct[0] + ct[1] + ct[2];
      aPf += cpf[0] + cpf[1] + cpf[2] + cpf[3];
    }
    return { a, aDec, aPf, ratio: aDec ? aPf / aDec : 0 };
  });
  const maxAgentRatio = Math.max(1, ...agentRatios.map(x => x.ratio));
  const agentRatioHtml = agentRatios.map(x => `
    <div class="ar-row">
      <div class="pill" style="font-size:11.5px"><span class="dot" style="background:${AGENT_COLORS[x.a]}"></span>${AGENT_SHORT[x.a]}</div>
      <div class="ar-track"><div class="ar-fill" style="width:${(100 * x.ratio / maxAgentRatio).toFixed(1)}%;background:${AGENT_COLORS[x.a]}"></div></div>
      <div class="ar-val"><b>${x.aDec ? x.ratio.toFixed(1) + ":1" : "—"}</b> · ${fmtCompact(x.aPf)}</div>
    </div>
  `).join("");

  // ===== INSIGHT CARD 1: DECISION DEPTH & OUTCOME DENSITY =====
  const tierHtml = insights.tiers.map(tr => {
    const pctDec = insights.totalEff ? (100 * tr.count / insights.totalEff) : 0;
    const pctTok = insights.totalTok ? (100 * tr.tokens / insights.totalTok) : 0;
    const fmtTokPct = (pctTok > 0 && pctTok < 1) ? pctTok.toFixed(1) : pctTok.toFixed(0);
    return `<div class="tier-row">
      <div class="tier-name">${tr.label}</div>
      <div class="tier-bars">
        <div class="tier-track" title="${pctDec.toFixed(1)}% of decisions"><div class="tier-fill" style="width:${pctDec.toFixed(1)}%;background:${tr.color};opacity:0.45"></div></div>
        <div class="tier-track" title="${pctTok.toFixed(1)}% of decode tokens"><div class="tier-fill" style="width:${pctTok.toFixed(1)}%;background:${tr.color}"></div></div>
      </div>
      <div class="tier-nums">${pctDec.toFixed(0)}% dec · <b>${fmtTokPct}% tok</b></div>
    </div>`;
  }).join("");

  const outcomeLabels = [
    ["Went against", 1, "#2563eb"],
    ["No rec", 0, "#1A73E8"],
    ["Agreed", 2, "#6b7280"],
    ["Skipped", 3, "#9ca3af"],
  ];
  const outcomeHtml = outcomeLabels.map(([lbl, idx, col]) => {
    const arr = insights.outcomeToks[idx];
    const pfArr = insights.outcomePf[idx];
    const med = medianOf(arr);
    const medPf = medianOf(pfArr);
    return `<div class="outcome-box">
      <div class="outcome-lbl" style="color:${col}">${lbl}</div>
      <div class="outcome-val">${med} <span style="font-size:10px;font-weight:500;color:var(--sub)">dec</span></div>
      <div class="outcome-sub">pre ${fmtCompact(medPf)} med · n=${arr.length}</div>
    </div>`;
  }).join("");

  // ===== INSIGHT CARD 2: 24-HOUR CIRCADIAN PROFILE =====
  const hrVals = insights.byHour.map(h => isPf ? h.prefill : isTok ? h.tokens : h.count);
  const maxHr = Math.max(1, ...hrVals);
  const HW = 440, HH = 128, hPadB = 18, hPlotH = HH - hPadB - 8;
  const hSlot = HW / 24, hBw = hSlot * 0.72;
  let hrSvg = `<svg viewBox="0 0 ${HW} ${HH}" style="width:100%;height:auto;display:block">`;
  for (let h = 0; h < 24; h++) {
    const v = hrVals[h];
    const bh = Math.max(v > 0 ? 2 : 0, (v / maxHr) * hPlotH);
    const x = h * hSlot + (hSlot - hBw) / 2;
    const y = 8 + hPlotH - bh;
    const isNight = (h >= 22 || h <= 3);
    const isPeak = h === insights.peakHour;
    const col = isPeak ? mainLineCol : isNight ? "#8B5CF6" : (isPf ? "#5EEAD4" : "#60A5FA");
    hrSvg += `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${hBw.toFixed(1)}" height="${bh.toFixed(1)}" rx="2" fill="${col}" opacity="${isPeak ? 1 : 0.8}"/>`;
    if (h % 3 === 0) {
      hrSvg += `<text x="${(x + hBw / 2).toFixed(1)}" y="${HH - 3}" text-anchor="middle" font-size="9.5" fill="var(--sub)">${String(h).padStart(2, "0")}</text>`;
    }
    hrSvg += `<rect class="hr-hit" data-hr="${h}" x="${(h * hSlot).toFixed(1)}" y="0" width="${hSlot.toFixed(1)}" height="${HH}" fill="transparent"/>`;
  }
  hrSvg += `</svg>`;
  const nightPct = insights.totalEff ? (100 * insights.nightCount / insights.totalEff).toFixed(1) : "0.0";

  // ===== INSIGHT CARD 3: WEEKLY RHYTHM & CHANNELS =====
  const dowVals = insights.byDow.map(d => isPf ? d.prefill : isTok ? d.tokens : d.count);
  const maxDow = Math.max(1, ...dowVals);
  const DW = 440, DH = 96, dPadB = 18, dPlotH = DH - dPadB - 10;
  const dSlot = DW / 7, dBw = dSlot * 0.56;
  let dowSvg = `<svg viewBox="0 0 ${DW} ${DH}" style="width:100%;height:auto;display:block">`;
  for (let i = 0; i < 7; i++) {
    const v = dowVals[i];
    const bh = Math.max(v > 0 ? 2 : 0, (v / maxDow) * dPlotH);
    const x = i * dSlot + (dSlot - dBw) / 2;
    const y = 10 + dPlotH - bh;
    const isWknd = i >= 5;
    dowSvg += `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${dBw.toFixed(1)}" height="${bh.toFixed(1)}" rx="3" fill="${isWknd ? '#10A37F' : mainLineCol}" opacity="0.82"/>`;
    dowSvg += `<text x="${(x + dBw / 2).toFixed(1)}" y="${DH - 3}" text-anchor="middle" font-size="10" fill="var(--sub)">${DOW_LABELS[i]}</text>`;
    dowSvg += `<rect class="dow-hit" data-dow="${i}" x="${(i * dSlot).toFixed(1)}" y="0" width="${dSlot.toFixed(1)}" height="${DH}" fill="transparent"/>`;
  }
  dowSvg += `</svg>`;

  const wkdayCnt = insights.byDow.slice(0, 5).reduce((a, b) => a + b.count, 0);
  const wkndCnt = insights.byDow.slice(5).reduce((a, b) => a + b.count, 0);
  const wkdayDays = insights.byDow.slice(0, 5).reduce((a, b) => a + b.activeDays.size, 0);
  const wkndDays = insights.byDow.slice(5).reduce((a, b) => a + b.activeDays.size, 0);

  const chanEntries = Object.entries(insights.byChan).sort((a, b) => b[1].count - a[1].count);
  const chanBarHtml = chanEntries.map(([k, v]) => {
    const pct = insights.totalEff ? (100 * v.count / insights.totalEff) : 0;
    return `<span style="width:${pct.toFixed(2)}%;background:${CHAN_COLORS[k] || '#64748B'}" title="${CHAN_LABELS[k] || k}: ${v.count}"></span>`;
  }).join("");
  const chanLegHtml = chanEntries.map(([k, v]) => {
    const pct = insights.totalEff ? (100 * v.count / insights.totalEff).toFixed(1) : "0.0";
    return `<span class="legend-item"><span class="dot" style="background:${CHAN_COLORS[k] || '#64748B'};width:7px;height:7px"></span>${CHAN_LABELS[k] || k} <b>${v.count}</b> (${pct}%)</span>`;
  }).join("");

  // ===== INSIGHT CARD 4: STREAKS, SESSIONS & BENCHMARKS =====
  const avgDecPerSess = insights.sessionCount ? (insights.totalEff / insights.sessionCount).toFixed(1) : "0.0";
  const avgTokPerSess = insights.sessionCount ? Math.round(insights.totalTok / insights.sessionCount) : 0;
  const avgPfPerSess = insights.sessionCount ? Math.round(insights.totalPrefill / insights.sessionCount) : 0;
  const multiPct = insights.activeDayCount ? Math.round(100 * insights.multiAgentDays / insights.activeDayCount) : 0;

  // ===== PER-AGENT TABLE =====
  let tRows = [], g = { raw: 0, eff: 0, nr: 0, wa: 0, ag: 0, tok: 0, pf: 0 }, gDays = new Set();
  for (const a of DATA.agents) {
    let nr = 0, wa = 0, ag = 0, sk = 0, act = 0, pk = 0, aTok = 0, aPf = 0;
    const aTokArr = [];
    for (const d of days) {
      const [c0, c1, c2, c3] = DATA.daily[d][a];
      const [t0, t1, t2] = (state.metric === "tokens_cap" ? (DATA.daily_tokens_cap || DATA.daily_tokens) : DATA.daily_tokens)[d][a];
      const [p0, p1, p2, p3] = (DATA.daily_prefill || DATA.daily_tokens)[d][a];
      nr += c0; wa += c1; ag += c2; sk += c3;
      const totA = c0 + c1 + c2;
      aTok += t0 + t1 + t2;
      aPf += p0 + p1 + p2 + p3;
      if (totA > 0) { act++; gDays.add(d); if (totA > pk) pk = totA; }
    }
    const ai = DATA.agents.indexOf(a);
    for (let i = 0; i < (DATA.events || []).length; i++) {
      const ev = DATA.events[i];
      if (ev[0] >= startIdx && ev[3] === ai && ev[4] !== 3) {
        aTokArr.push(state.metric === "tokens_cap" ? Math.min(ev[6], DATA.token_cap || 500) : ev[6]);
      }
    }
    const effA = nr + wa + ag, rawA = effA + sk, recA = wa + ag;
    g.raw += rawA; g.eff += effA; g.nr += nr; g.wa += wa; g.ag += ag; g.tok += aTok; g.pf += aPf;
    const agR = recA ? `${(100 * ag / recA).toFixed(1)}%` : "—";
    const medTokA = medianOf(aTokArr);
    const ratioA = aTok ? (aPf / aTok).toFixed(1) + ":1" : "—";
    tRows.push(`<tr>
      <td><span class="pill"><span class="dot" style="background:${AGENT_COLORS[a]}"></span>${a}</span></td>
      <td>${effA.toLocaleString()}</td>
      <td><b>${fmtCompact(aTok)}</b></td>
      <td style="color:var(--prefill);font-weight:600">${fmtCompact(aPf)}</td>
      <td>${ratioA}</td>
      <td>${effA ? medTokA : "—"}</td>
      <td>${nr.toLocaleString()}</td><td>${wa}</td><td>${ag}</td><td>${agR}</td>
      <td>${act}</td><td>${act ? (effA / act).toFixed(1) : "—"}</td>
      <td><span class="mini-bar"><span style="width:${effA ? 100 * nr / effA : 0}%;background:${DECISION_COLORS.no_rec}"></span><span style="width:${effA ? 100 * wa / effA : 0}%;background:${DECISION_COLORS.went_against}"></span><span style="width:${effA ? 100 * ag / effA : 0}%;background:${DECISION_COLORS.agreed}"></span></span></td>
    </tr>`);
  }
  const gRec = g.wa + g.ag;
  tRows.push(`<tr>
    <td>Total (All 4)</td>
    <td>${g.eff.toLocaleString()}</td>
    <td><b>${fmtCompact(g.tok)}</b></td>
    <td style="color:var(--prefill);font-weight:700">${fmtCompact(g.pf)}</td>
    <td>${g.tok ? (g.pf / g.tok).toFixed(1) + ":1" : "—"}</td>
    <td>${insights.medTok || "—"}</td>
    <td>${g.nr.toLocaleString()}</td><td>${g.wa}</td><td>${g.ag}</td><td>${gRec ? (100 * g.ag / gRec).toFixed(1) + "%" : "—"}</td>
    <td>${gDays.size}</td><td>${gDays.size ? (g.eff / gDays.size).toFixed(1) : "—"}</td><td></td>
  </tr>`);

  const recentHtml = (DATA.recent || []).slice(0, 18).map(r => {
    const tk = r.tokens || 0;
    const pf = r.prefill || 0;
    const tCls = tk > 150 ? "deep" : tk > 40 ? "sub" : "";
    return `<div class="recent-item">
      <span class="dot" style="background:${AGENT_COLORS[r.agent]};flex-shrink:0"></span>
      <span class="tag tag-${r.label}">${r.label === "no_rec" ? "No rec" : r.label === "went_against" ? "Against" : "Agreed"}</span>
      ${pf > 0 ? `<span class="pf-pill" title="Agent reply prefill read before this decision">in ${fmtCompact(pf)}</span>` : ""}
      <span class="tok-pill ${tCls}" title="Human decision decode tokens">out ${tk.toLocaleString()}</span>
      <span class="recent-txt">${r.text.replace(/</g, "&lt;")}</span>
      <span class="recent-ts">${r.ts.slice(5, 16).replace("T", " ")}</span>
    </div>`;
  }).join("") || `<div class="empty-state" style="padding:16px">No sessions detected yet. Start using Claude Code, Codex, Antigravity, or Orca and click Refresh.</div>`;

  const curTheme = document.documentElement.getAttribute("data-theme") || "light";
  const pageTitle = state.metric === "decisions"
    ? "Daily effective decisions"
    : isPf
      ? "Daily human prefill (agent replies)"
      : state.metric === "tokens_cap"
        ? "Daily human decode (≤500 cap)"
        : "Daily human decode (decision tokens)";

  const paceVal = isPf ? fmtCompact(avgActPf) : isTok ? fmtCompact(avgActTok) : avgActDec;
  const paceUnit = isPf ? " pre/d" : isTok ? " dec/d" : " /day";

  document.getElementById("root").innerHTML = `<div class="app">
    <div class="top-bar">
      <div>
        <div class="title">${pageTitle}</div>
        <div class="subtitle">${state.agent === "ALL" ? "All 4 coding agents (Desktop + CLI + Side Chats)" : state.agent} · ${fmtDate(days[0])} to ${fmtDate(days[days.length - 1])}, ${yr} · ${DATA.tz_name || "Local"} · Updated ${DATA.updated_at.slice(11, 19)}</div>
      </div>
      <div class="top-actions">
        <span class="today-badge"><span class="live-dot"></span>Today: ${t.eff} dec · ${fmtCompact(t.tokens || 0)} out · ${fmtCompact(t.prefill || 0)} in</span>
        <button class="btn" id="refresh-btn" onclick="triggerRefresh()">↻ Refresh</button>
        <button class="btn btn-primary" onclick="export4x5Png()">↓ Export 4:5 PNG</button>
        <button class="btn" onclick="toggleTheme()">${curTheme === "dark" ? "☀ Light" : "☾ Dark"}</button>
      </div>
    </div>

    <div class="controls">
      <div class="seg-group" id="metric-filter">
        <button class="seg-btn ${state.metric === 'decisions' ? 'active' : ''}" data-metric="decisions">Decisions</button>
        <button class="seg-btn ${state.metric === 'tokens' ? 'active' : ''}" data-metric="tokens">Decode (Tok)</button>
        <button class="seg-btn ${state.metric === 'tokens_cap' ? 'active' : ''}" data-metric="tokens_cap">Decode (≤500)</button>
        <button class="seg-btn ${state.metric === 'prefill' ? 'active' : ''}" data-metric="prefill">Prefill (Agent Tok)</button>
      </div>
      <div class="seg-group" id="chart-filter">
        <button class="seg-btn ${state.chart === 'bar' ? 'active' : ''}" data-chart="bar">Bar</button>
        <button class="seg-btn ${state.chart === 'line' ? 'active' : ''}" data-chart="line">Line</button>
        <button class="seg-btn ${state.chart === 'smoothed' ? 'active' : ''}" data-chart="smoothed">Smoothed</button>
      </div>
      <div class="seg-group" id="mode-filter">
        <button class="seg-btn ${state.mode === 'decision' ? 'active' : ''}" data-mode="decision">Decision Split</button>
        <button class="seg-btn ${state.mode === 'agent' ? 'active' : ''}" data-mode="agent">By Agent</button>
      </div>
      <div class="seg-group" id="agent-filter">
        ${["ALL", ...DATA.agents].map(a => `<button class="seg-btn ${state.agent === a ? 'active' : ''}" data-agent="${a}">${a === "ALL" ? "All" : AGENT_SHORT[a]}</button>`).join("")}
      </div>
      <div class="seg-group" id="range-filter">
        ${[["all", "All"], ["60", "60d"], ["30", "30d"], ["14", "14d"]].map(([v, l]) => `<button class="seg-btn ${state.range === v ? 'active' : ''}" data-range="${v}">${l}</button>`).join("")}
      </div>
    </div>

    <div class="kpis">
      <div class="kpi ${state.metric === 'decisions' ? 'highlight' : ''}">
        <div class="kpi-label">Effective decisions</div>
        <div class="kpi-val">${eff.toLocaleString()}</div>
        <div class="kpi-sub">${raw ? (100 * eff / raw).toFixed(1) : 0}% of ${raw.toLocaleString()} inputs</div>
      </div>
      <div class="kpi ${state.metric === 'tokens' || state.metric === 'tokens_cap' ? 'highlight' : ''}">
        <div class="kpi-label">${state.metric === "tokens_cap" ? "Human Decode (≤500)" : "Human Decode"}</div>
        <div class="kpi-val">${fmtCompact(activeDecode)}</div>
        <div class="kpi-sub">Med ${insights.medTok} · Avg ${avgTokPerDec} tok/dec</div>
      </div>
      <div class="kpi ${isPf ? 'highlight-pf' : ''}">
        <div class="kpi-label">Human Prefill (Agent)</div>
        <div class="kpi-val" style="color:var(--prefill)">${fmtCompact(pfTotal)}</div>
        <div class="kpi-sub">Pre:Dec <b>${pfRatio}:1</b> · Med ${fmtCompact(insights.medPrefill)}/reply</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">Daily pace (active)</div>
        <div class="kpi-val">${paceVal}<span class="kpi-unit">${paceUnit}</span></div>
        <div class="kpi-sub">${activeDays}d · Peak ${fmtMetricVal(peakVal, isTok)} (${peakDate ? fmtDate(peakDate) : "—"})</div>
      </div>
      <div class="kpi">
        <div class="kpi-label">Agreed vs. against</div>
        <div class="kpi-val">${agreePct}%</div>
        <div class="kpi-sub">${sumAG} agreed · ${sumWA} against (${recT} recs)</div>
      </div>
    </div>

    <div class="panel">
      <div class="chart-head">
        <div class="legend">${legendHtml}</div>
        <div class="chart-note">${chartNote}</div>
      </div>
      ${svg}
    </div>

    <div class="llm-banner">
      <div>
        <div class="llm-head">
          <span class="section-title" style="margin:0">Human LLM Profile: Prefill vs. Decode</span>
          <span class="section-sub">Prefill attributed to the date you read & replied</span>
        </div>
        <div class="llm-ratio-bar">
          <span style="width:${pfSharePct.toFixed(2)}%;background:#0EA5A4" title="Human Prefill (Agent Output Read): ${pfSharePct.toFixed(1)}%"></span>
          <span style="width:${decSharePct.toFixed(2)}%;background:#1A73E8" title="Human Decode (Decision Tokens Written): ${decSharePct.toFixed(1)}%"></span>
        </div>
        <div class="llm-metrics">
          <div class="llm-box">
            <div class="llm-box-lbl" style="color:var(--prefill)">Prefill (Read)</div>
            <div class="llm-box-val">${fmtCompact(pfTotal)}</div>
            <div class="llm-box-sub">~${readPages.toLocaleString()} book pages · ${insights.pfTurns.toLocaleString()} turns</div>
          </div>
          <div class="llm-box">
            <div class="llm-box-lbl" style="color:var(--accent)">Decode (Written)</div>
            <div class="llm-box-val">${fmtCompact(tokTotal)}</div>
            <div class="llm-box-sub">~${writePages.toLocaleString()} book pages · ${eff.toLocaleString()} dec</div>
          </div>
          <div class="llm-box">
            <div class="llm-box-lbl">Prefill : Decode</div>
            <div class="llm-box-val">${pfRatio} : 1</div>
            <div class="llm-box-sub">Med ${fmtCompact(insights.medPrefill)} in → ${insights.medTok} out</div>
          </div>
        </div>
      </div>
      <div>
        <div class="llm-head">
          <span class="section-title" style="margin:0">Prefill : Decode by Agent</span>
          <span class="section-sub">Higher = more agent output read per token you write</span>
        </div>
        <div class="agent-ratio-list">${agentRatioHtml}</div>
      </div>
    </div>

    <div class="insights-grid">
      <div class="insight-card">
        <div class="section-title">
          <span>Decision Depth & Thought Density</span>
          <span class="section-sub">Top bar = % decisions · Bottom bar = % decode tokens</span>
        </div>
        ${tierHtml}
        <div class="outcome-strip">${outcomeHtml}</div>
      </div>

      <div class="insight-card">
        <div class="section-title">
          <span>24-Hour Circadian Rhythm (${DATA.tz_name || "Local"})</span>
          <span class="section-sub">${isPf ? "Prefill by reply hour" : isTok ? "Decode by hour" : "Decisions by hour"} · Purple = 22:00–04:00</span>
        </div>
        ${hrSvg}
        <div class="mini-chips">
          <span class="chip">Peak hour: <b>${String(insights.peakHour).padStart(2, "0")}:00</b> (${insights.byHour[insights.peakHour].count} dec)</span>
          <span class="chip">Late-night (22–04): <b>${nightPct}%</b></span>
          <span class="chip">Deepest hour: <b>${String(insights.deepestHour).padStart(2, "0")}:00</b> (${Math.round(insights.deepestAvg)} tok/dec)</span>
        </div>
      </div>

      <div class="insight-card">
        <div class="section-title">
          <span>Weekly Rhythm & Input Channels</span>
          <span class="section-sub">Weekday ${wkdayDays ? (wkdayCnt / wkdayDays).toFixed(1) : "0"}/d · Weekend ${wkndDays ? (wkndCnt / wkndDays).toFixed(1) : "0"}/d</span>
        </div>
        ${dowSvg}
        <div>
          <div style="font-size:11px;color:var(--sub);margin-bottom:5px;font-weight:500">Channel mix (${insights.totalEff.toLocaleString()} effective decisions)</div>
          <div class="chan-bar">${chanBarHtml}</div>
          <div class="chan-legend" style="margin-top:7px">${chanLegHtml}</div>
        </div>
      </div>

      <div class="insight-card">
        <div class="section-title">
          <span>Streaks, Sessions & Extremes</span>
          <span class="section-sub">Behavioral highlights in selected scope</span>
        </div>
        <div class="stat-tiles">
          <div class="stat-tile">
            <div class="stat-tile-lbl">Active streak</div>
            <div class="stat-tile-val">${insights.bestStreak}d <span style="font-size:11.5px;font-weight:500;color:var(--sub)">best · ${insights.curStreak}d now</span></div>
            <div class="stat-tile-sub">${insights.bestStart ? fmtDate(insights.bestStart) + " – " + fmtDate(insights.bestEnd) : "—"}</div>
          </div>
          <div class="stat-tile">
            <div class="stat-tile-lbl">Sessions & depth</div>
            <div class="stat-tile-val">${insights.sessionCount.toLocaleString()} <span style="font-size:11.5px;font-weight:500;color:var(--sub)">sessions</span></div>
            <div class="stat-tile-sub">Avg ${avgDecPerSess} dec · ${fmtCompact(avgTokPerSess)} out · ${fmtCompact(avgPfPerSess)} in</div>
          </div>
          <div class="stat-tile">
            <div class="stat-tile-lbl">Multi-agent synergy</div>
            <div class="stat-tile-val">${insights.multiAgentDays} <span style="font-size:11.5px;font-weight:500;color:var(--sub)">days (${multiPct}%)</span></div>
            <div class="stat-tile-sub">Used ≥2 coding agents on the same day</div>
          </div>
          <div class="stat-tile">
            <div class="stat-tile-lbl">Single-turn records</div>
            <div class="stat-tile-val">${fmtCompact(insights.maxPrefill.tokens)} <span style="font-size:11.5px;font-weight:500;color:var(--sub)">max prefill</span></div>
            <div class="stat-tile-sub">Max decode: ${fmtCompact(insights.maxPrompt.tokens)} (${insights.maxPrompt.agent || "—"})</div>
          </div>
        </div>
      </div>
    </div>

    <div class="panel">
      <div class="section-title"><span>Per-Agent Breakdown</span><span class="section-sub">Includes Desktop, CLI, Popups, /goal & Side Chats</span></div>
      <div class="table-wrap" style="margin-top:8px"><table>
        <thead><tr><th>Agent</th><th>Decisions</th><th>Decode</th><th>Prefill</th><th>Pre:Dec</th><th>Med dec</th><th>No Rec</th><th>Against</th><th>Agreed</th><th>Agree %</th><th>Days</th><th>Avg/d</th><th>Split</th></tr></thead>
        <tbody>${tRows.join("")}</tbody>
      </table></div>
    </div>

    <div class="panel">
      <div class="section-title"><span>Latest Effective Decisions</span><span class="section-sub">in = Agent prefill read before reply · out = Human decision decode</span></div>
      <div class="recent-list" style="margin-top:8px">${recentHtml}</div>
    </div>
  </div>`;

  document.querySelectorAll("#metric-filter .seg-btn").forEach(b => b.onclick = () => { state.metric = b.dataset.metric; render(); });
  document.querySelectorAll("#chart-filter .seg-btn").forEach(b => b.onclick = () => { state.chart = b.dataset.chart; render(); });
  document.querySelectorAll("#mode-filter .seg-btn").forEach(b => b.onclick = () => { state.mode = b.dataset.mode; render(); });
  document.querySelectorAll("#agent-filter .seg-btn").forEach(b => b.onclick = () => { state.agent = b.dataset.agent; render(); });
  document.querySelectorAll("#range-filter .seg-btn").forEach(b => b.onclick = () => { state.range = b.dataset.range; render(); });

  const tt = document.getElementById("tooltip");
  const guide = document.getElementById("hover-guide");
  document.querySelectorAll(".bar-hit").forEach(el => {
    el.addEventListener("mousemove", e => {
      const idx = Number(el.dataset.idx);
      const s = series[idx];
      if (guide) {
        const gx = xAt(idx).toFixed(1);
        guide.setAttribute("x1", gx); guide.setAttribute("x2", gx); guide.setAttribute("opacity", "0.5");
      }
      const dayRatio = s.tokTot ? (s.pfTot / s.tokTot).toFixed(1) + ":1" : "—";
      const aRows = DATA.agents.filter(a => (s.perAgent[a] || 0) > 0).map(a =>
        `<div class="tt-row"><span><span class="dot" style="background:${AGENT_COLORS[a]};margin-right:5px"></span>${a}</span><span>${isTok ? s.perAgent[a].toLocaleString() + ' tok' : s.perAgent[a]}</span></div>`
      ).join("");
      const maRow = state.chart === "smoothed"
        ? `<div class="tt-row"><span>${smoothWin}d smoothed</span><span>${isTok ? Math.round(smoothTot[idx]).toLocaleString() + ' tok' : smoothTot[idx].toFixed(1)}</span></div>`
        : "";
      tt.innerHTML = `<div class="tt-date">${s.d}</div>
        <div class="tt-row"><span>Decisions</span><span><b>${s.cntTot}</b></span></div>
        <div class="tt-row"><span>Human Decode</span><span><b>${s.tokTot.toLocaleString()} tok</b></span></div>
        <div class="tt-row"><span>Human Prefill</span><span style="color:#5eead4"><b>${s.pfTot.toLocaleString()} tok</b></span></div>
        <div class="tt-row" style="opacity:0.8"><span>Prefill : Decode</span><span>${dayRatio}</span></div>
        ${maRow}
        <div class="tt-div"></div>
        <div class="tt-row"><span>No rec</span><span>${isTok ? s.nr.toLocaleString() : s.nr}</span></div>
        <div class="tt-row"><span>Went against</span><span>${isTok ? s.wa.toLocaleString() : s.wa}</span></div>
        <div class="tt-row"><span>Agreed</span><span>${isTok ? s.ag.toLocaleString() : s.ag}</span></div>
        ${isPf ? `<div class="tt-row" style="opacity:0.8"><span>Follow-up Q (skip)</span><span>${s.sk.toLocaleString()}</span></div>` : ""}
        ${aRows ? '<div class="tt-div"></div>' + aRows : ''}`;
      tt.style.display = "block";
      tt.style.left = Math.min(window.innerWidth - 230, e.clientX + 14) + "px";
      tt.style.top = Math.max(8, e.clientY - 145) + "px";
    });
    el.addEventListener("mouseleave", () => {
      tt.style.display = "none";
      if (guide) guide.setAttribute("opacity", "0");
    });
  });

  document.querySelectorAll(".hr-hit").forEach(el => {
    el.addEventListener("mousemove", e => {
      const h = Number(el.dataset.hr);
      const b = insights.byHour[h];
      tt.innerHTML = `<div class="tt-date">${String(h).padStart(2, "0")}:00 – ${String((h + 1) % 24).padStart(2, "0")}:00</div>
        <div class="tt-row"><span>Decisions</span><span>${b.count.toLocaleString()}</span></div>
        <div class="tt-row"><span>Decode tok</span><span>${b.tokens.toLocaleString()}</span></div>
        <div class="tt-row"><span>Prefill tok</span><span>${b.prefill.toLocaleString()}</span></div>`;
      tt.style.display = "block";
      tt.style.left = Math.min(window.innerWidth - 210, e.clientX + 12) + "px";
      tt.style.top = Math.max(8, e.clientY - 85) + "px";
    });
    el.addEventListener("mouseleave", () => tt.style.display = "none");
  });

  document.querySelectorAll(".dow-hit").forEach(el => {
    el.addEventListener("mousemove", e => {
      const i = Number(el.dataset.dow);
      const b = insights.byDow[i];
      const ad = b.activeDays.size;
      tt.innerHTML = `<div class="tt-date">${DOW_LABELS[i]} (${ad} active days)</div>
        <div class="tt-row"><span>Decisions</span><span>${b.count.toLocaleString()} (${ad ? (b.count / ad).toFixed(1) : 0}/d)</span></div>
        <div class="tt-row"><span>Decode tok</span><span>${b.tokens.toLocaleString()}</span></div>
        <div class="tt-row"><span>Prefill tok</span><span>${b.prefill.toLocaleString()}</span></div>`;
      tt.style.display = "block";
      tt.style.left = Math.min(window.innerWidth - 210, e.clientX + 12) + "px";
      tt.style.top = Math.max(8, e.clientY - 85) + "px";
    });
    el.addEventListener("mouseleave", () => tt.style.display = "none");
  });
}

function toggleTheme() {
  const cur = document.documentElement.getAttribute("data-theme") || "light";
  const nxt = cur === "dark" ? "light" : "dark";
  localStorage.setItem("hud_theme", nxt);
  applyTheme(nxt);
  render();
}

function render() {
  if (!DATA) return;
  if (IS_HUD) renderHud();
  else renderFull();
}

fetchStats();
setInterval(fetchStats, 60000);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send(self, code, body, content_type="text/html; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send(200, HTML_PAGE, "text/html; charset=utf-8")
        elif path == "/api/stats":
            with STATE_LOCK:
                stats = CACHED_STATS
            if stats is None:
                stats = build_stats(load_cached_records_fast())
            self._send(200, json.dumps(stats, ensure_ascii=False), "application/json; charset=utf-8")
        elif path == "/health":
            self._send(200, '{"ok":true}', "application/json")
        else:
            self._send(404, "Not found", "text/plain")

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/refresh":
            stats = do_refresh()
            self._send(200, json.dumps(stats, ensure_ascii=False), "application/json; charset=utf-8")
        else:
            self._send(404, "Not found", "text/plain")


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    global CACHED_STATS
    CACHED_STATS = build_stats(load_cached_records_fast())
    threading.Thread(target=do_refresh, daemon=True).start()
    threading.Thread(target=background_loop, daemon=True).start()
    httpd = ReusableThreadingHTTPServer((HOST, PORT), Handler)
    print(f"AgentDecisionsHUD listening on http://{HOST}:{PORT}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
