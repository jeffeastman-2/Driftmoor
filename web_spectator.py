"""Driftmoor web spectator — a big-screen, browsable view of a running scene.

Phase 1 of the web UI (read-only): tails a run's checkpoint directory and serves
a single page with the live fog-of-war map beside a streaming narration log — no
engine changes, no Telegram. Point it at a run while it plays (the map and log
update live) or after (full history).

    python web_spectator.py [CHECKPOINT_DIR] [--port 8080]

CHECKPOINT_DIR defaults to the most recent run under runtime/state/. The map it
shows is the ``<scene>_map.html`` that scene_runner regenerates each turn.
"""
from __future__ import annotations

import argparse
import asyncio
import glob
import json
import os
from pathlib import Path

from aiohttp import web

CHECKPOINT_DIR = web.AppKey("checkpoint_dir", Path)
CONTROLS_HTML = web.AppKey("controls_html", str)


def _latest_run() -> Path | None:
    dirs = [Path(p) for p in glob.glob("runtime/state/*/*") if Path(p).is_dir()]
    dirs = [d for d in dirs if list(d.glob("day1_*.json"))]
    if not dirs:
        return None
    return max(dirs, key=os.path.getmtime)


def _compact_decision(row: dict, snapshot: dict) -> list[str]:
    """Presentation only: summarize recorded outcomes, never rerun a controller."""
    actor = row['actor']
    command, result = row.get('command', {}), row.get('result', {})
    action = command.get('action', result.get('action', '—'))
    status = result.get('status', '—').replace('_', ' ')
    if action == 'move':
        heading = result.get('body_heading_deg', command.get('heading_deg'))
        status = f"{result.get('distance_ft', 0):.1f} ft" + (f" · {heading:.0f}°" if heading is not None else '') + (f" · {status}" if status != 'moved' else '')
    elif action == 'attack':
        status += f" · {result.get('damage', 0)} damage"
    events = [e.get('event', e.get('type', '')).replace('_', ' ') for e in row.get('lifecycle_events', [])]
    if any(events):
        status += ' · ' + ', '.join(filter(None, events))
    hunger = snapshot.get('ecology_hunger', {}).get(actor)
    return [str(snapshot.get('ecology_hp', {}).get(actor, '—')),
            f'{hunger:.0%}' if hunger is not None else '—',
            str(row.get('goal', '—')).replace('_', ' '), action.replace('_', ' '), status]


def _turn_entries(checkpoint_dir: Path) -> list[dict]:
    """All turns so far as {turn, lines:[{cid, prose, spoken}]}, sorted by turn."""
    out: list[dict] = []
    for f in checkpoint_dir.glob("day1_*.json"):
        if f.stem.endswith("transcript"):
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        turn = int(data.get("turn", 0))
        lines = []
        decisions = {r['actor']: r for r in data.get('ecology_decisions', [])}
        for cr in data.get("character_results", []):
            prose = ((cr.get("narration") or {}).get("prose") or "").strip()
            spoken = ((cr.get("output") or {}).get("spoken") or "").strip()
            if spoken.lower() in {"", "(none)", "(silent)", "(silence)"}:
                spoken = ""
            if prose or spoken:
                lines.append({"cid": cr.get("character_id", "?"),
                              "name": cr.get("character_name") or cr.get("character_id", "?").replace("_", " ").title(),
                              "prose": prose, "spoken": spoken,
                              "cells": _compact_decision(decisions[cr["character_id"]], data) if cr.get("character_id") in decisions else None})
        if lines:
            out.append({"turn": turn, "lines": lines})
    out.sort(key=lambda e: e["turn"])
    return out


async def handle_index(request: web.Request) -> web.Response:
    scene = request.app[CHECKPOINT_DIR].name.replace("_", " ").title()
    return web.Response(text=_PAGE.replace("__TITLE__", scene).replace("__CONTROLS__", request.app.get(CONTROLS_HTML, "")),
                        content_type="text/html")


async def handle_map(request: web.Request) -> web.Response:
    d = request.app[CHECKPOINT_DIR]
    candidates = sorted(d.glob("*_map.html"))
    if not candidates:
        return web.Response(text="<p>No map yet — waiting for the first turn…</p>",
                            content_type="text/html")
    return web.Response(text=candidates[0].read_text(encoding="utf-8"),
                        content_type="text/html")


async def handle_events(request: web.Request) -> web.StreamResponse:
    """Server-Sent Events: replay history, then stream new turns as they land."""
    resp = web.StreamResponse(headers={
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
    })
    await resp.prepare(request)
    d = request.app[CHECKPOINT_DIR]
    sent: set[int] = set()
    try:
        while True:
            for entry in _turn_entries(d):
                if entry["turn"] in sent:
                    continue
                sent.add(entry["turn"])
                await resp.write(f"data: {json.dumps(entry)}\n\n".encode())
            await resp.write(b": keep-alive\n\n")  # comment frame to detect drop
            await asyncio.sleep(1.5)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    return resp


_PAGE = """<!doctype html><html><head><meta charset='utf-8'>
<title>__TITLE__ — Driftmoor</title><style>
:root{color-scheme:dark;}
html,body{height:100%;}
body{display:flex;flex-direction:column;overflow:hidden;margin:0;font-family:ui-sans-serif,system-ui,sans-serif;background:#0e0e12;color:#e6e6e6;}
header{flex-shrink:0;padding:8px 14px;font-size:15px;font-weight:700;border-bottom:1px solid #2a2a33;}
.cols{display:flex;flex:1;min-height:0;}
.log{flex:1;min-height:0;overflow-y:auto;padding:10px 14px;border-right:1px solid #2a2a33;}
.map{flex:1.3;}
.map iframe{width:100%;height:100%;border:0;background:#0e0e12;}
.turn{margin:0 0 14px;}
.turn h3{margin:0 0 4px;font-size:12px;color:#8a8a99;letter-spacing:.05em;text-transform:uppercase;}
.line{margin:0 0 7px;font-size:14px;line-height:1.45;}
.cid{font-weight:700;color:#9ecbff;}
.turn table{border-collapse:collapse;width:100%;font-size:12px;white-space:nowrap;}
.turn th,.turn td{padding:5px 7px;text-align:left;border-bottom:1px solid #292933;}
.turn th{color:#9999ab;font-size:11px;font-weight:500;}
.turn tbody tr:hover{background:#20202b;}
.creature{background:none;border:0;padding:0;color:#9ecbff;font:inherit;cursor:pointer;text-decoration:underline;text-decoration-style:dotted;}
dialog{max-width:650px;background:#191923;color:#e6e6e6;border:1px solid #555568;border-radius:8px;}
dialog p{line-height:1.6;white-space:pre-wrap;}
dialog::backdrop{background:#0008;}
.spoken{color:#cfe8c0;font-style:italic;}
</style></head><body>
<header>__TITLE__ — live spectator __CONTROLS__</header>
<div class='cols'>
  <div class='log' id='log'></div>
  <div class='map'><iframe id='mapframe' src='/map'></iframe></div>
</div>
<dialog id='detail'><h3 id='detailname'></h3><p id='detailtext'></p><form method='dialog'><button>Close</button></form></dialog>
<script>
const log=document.getElementById('log');
function esc(s){const d=document.createElement('div');d.textContent=s;return d.innerHTML;}
const es=new EventSource('/events');
es.onmessage=e=>{
  // Capture the reader's position BEFORE a tall new turn changes scrollHeight.
  const followLatest=log.scrollHeight-log.scrollTop-log.clientHeight<120;
  const t=JSON.parse(e.data);
  const div=document.createElement('div');div.className='turn';
  let html='<h3>Turn '+t.turn+'</h3>';
  let visibleLines=0;
  const compact=t.lines.some(l=>l.cells);
  if(compact)html+='<table><thead><tr><th>Creature ⓘ</th><th>HP</th><th>Hunger</th><th>Goal</th><th>Action</th><th>Result</th></tr></thead><tbody>';
  const details=[];
  for(const l of t.lines){
    const focus=window.spectatorFocus;
    if(window.spectatorIncludes ? !window.spectatorIncludes(l.cid) : (focus && !(Array.isArray(focus)?focus.includes(l.cid):l.cid===focus)))continue;
    visibleLines++;
    if(compact && l.cells){
      const i=details.push(l)-1;
      html+='<tr><td><button class="creature" data-detail="'+i+'" title="Read full turn explanation">'+esc(l.name||l.cid)+'</button></td>'+l.cells.map(c=>'<td>'+esc(String(c))+'</td>').join('')+'</tr>';
      continue;
    }
    if(l.spoken){html+='<p class="line"><span class="cid">'+esc(l.name||l.cid)+'</span>: <span class="spoken">“'+esc(l.spoken)+'”</span></p>';}
    if(l.prose){html+='<p class="line">'+esc(l.prose)+'</p>';}
  }
  if(!visibleLines)return;
  if(compact)html+='</tbody></table>';
  div.innerHTML=html;
  div.querySelectorAll('[data-detail]').forEach(button=>button.onclick=()=>{
    const l=details[Number(button.dataset.detail)];
    document.getElementById('detailname').textContent=(l.name||l.cid)+' · Turn '+t.turn;
    document.getElementById('detailtext').textContent=[l.prose,l.spoken].filter(Boolean).join('\\n');
    document.getElementById('detail').showModal();
  });
  log.appendChild(div);
  if(followLatest)log.scrollTop=log.scrollHeight;
};
// The map follows new turns via its own live-refresh (it reloads only while
// parked on the latest turn), so we don't force-reload the iframe here — that
// would reset the slider and interrupt Play / scrubbing through past turns.
</script>
</body></html>"""


def create_app(checkpoint_dir: Path, *, controls_html: str = "") -> web.Application:
    """Reusable spectator for normal scene runs and offline simulation adapters."""
    app = web.Application()
    app[CHECKPOINT_DIR] = Path(checkpoint_dir)
    app[CONTROLS_HTML] = controls_html
    app.add_routes([web.get("/",handle_index),web.get("/map",handle_map),web.get("/events",handle_events)])
    return app


def main():
    ap = argparse.ArgumentParser(description="Driftmoor web spectator")
    ap.add_argument("checkpoint_dir", nargs="?", default=None,
                    help="run dir under runtime/state/<run>/<scene> (default: latest)")
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args()

    d = Path(args.checkpoint_dir) if args.checkpoint_dir else _latest_run()
    if d is None or not d.exists():
        raise SystemExit("No checkpoint dir found. Pass one, or run a scene first.")

    app = create_app(d)
    print(f"Spectating {d}")
    print(f"Open http://localhost:{args.port}/")
    web.run_app(app, host="0.0.0.0", port=args.port, print=None)


if __name__ == "__main__":
    main()
