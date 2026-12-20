"""HUD local de ``live-run``: estado, esqueleto, brazo, episodios, FPS y suspensión.

* ``LiveHudConsumer`` es un consumidor de JosVision (solo API pública) que mantiene el
  último estado y los episodios abiertos/cerrados.
* ``HtmlHudServer`` sirve, SOLO en 127.0.0.1, una página con canvas y un JSON de estado
  (sin recursos remotos, sin dependencias).
* ``render_overlay`` dibuja sobre un fotograma con ``cv2`` inyectado (perezoso).
"""
from __future__ import annotations

import copy
import json
import threading
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from josvision import Consumer, Degradation, Observation, SampleContext, JOINTS

SKELETON_EDGES = (
    ("nose", "left_eye"), ("nose", "right_eye"),
    ("left_eye", "left_ear"), ("right_eye", "right_ear"),
    ("left_shoulder", "right_shoulder"),
    ("left_shoulder", "left_elbow"), ("left_elbow", "left_wrist"),
    ("right_shoulder", "right_elbow"), ("right_elbow", "right_wrist"),
    ("left_shoulder", "left_hip"), ("right_shoulder", "right_hip"),
    ("left_hip", "right_hip"),
    ("left_hip", "left_knee"), ("left_knee", "left_ankle"),
    ("right_hip", "right_knee"), ("right_knee", "right_ankle"),
)


class LiveHudConsumer(Consumer):
    """Consumidor de estado para el HUD (no decide reglas de juego)."""

    needs = ("observations", "arm.metrics", "arm.episodes")

    def __init__(self, name: str = "live-hud", ttl_us: int = 300_000, pong=None):
        self.name = name
        self.ttl_us = int(ttl_us)
        self.pong = pong
        self.last_obs: Optional[Observation] = None
        self.last_arm = None
        self.last_degraded: Optional[dict] = None
        self.open_episodes: "OrderedDict[str, dict]" = OrderedDict()
        self.closed_episodes: list = []
        self.event_log: list = []
        self.samples = 0
        self.first_t_us: Optional[int] = None
        self.last_t_us: Optional[int] = None
        self.state_changes: list = []

    def on_sample(self, obs: Observation, ctx: SampleContext) -> None:
        self.last_obs = obs
        self.last_arm = ctx.arm
        self.samples += 1
        if self.first_t_us is None:
            self.first_t_us = obs.t_recv_us if obs.t_recv_us is not None else obs.t_origin_us
        self.last_t_us = obs.t_recv_us if obs.t_recv_us is not None else obs.t_origin_us

    def on_event(self, event) -> None:
        rec = {"event_id": event.event_id, "type": event.type, "phase": event.phase,
               "side": event.attrs.get("side"), "at_us": event.at_us,
               "start_us": event.start_us, "end_us": event.end_us,
               "closure_reason": event.closure_reason}
        self.event_log.append(rec)
        if len(self.event_log) > 200:
            self.event_log = self.event_log[-200:]
        if event.phase == "confirmed":
            self.open_episodes[event.event_id] = rec
        else:
            self.open_episodes.pop(event.event_id, None)
            self.closed_episodes.append(rec)

    def on_degraded(self, notice: Degradation) -> None:
        self.last_degraded = {"at_us": notice.at_us, "reason": notice.reason,
                              "capability": notice.capability, "detail": notice.detail}

    def result(self) -> dict:
        return {
            "consumer": self.name, "samples": self.samples,
            "episodes_open": list(self.open_episodes.values()),
            "episodes_closed": self.closed_episodes,
            "events": self.event_log,
            "scope": "live_hud_state_only",
        }

    def _side_info(self, m) -> dict:
        if m is None:
            return {"usable": False, "reason": "no_metrics", "phase": "idle", "cls": "unknown",
                    "h_rel": None, "wrist_speed_rel_s": None}
        return {"usable": bool(m.usable), "reason": m.reason, "phase": m.phase, "cls": m.cls,
                "h_rel": None if m.h_rel is None else round(float(m.h_rel), 4),
                "wrist_speed_rel_s": (None if m.wrist_speed_rel_s is None
                                      else round(float(m.wrist_speed_rel_s), 4))}

    def snapshot(self, now_us: int, source=None, fps: Optional[float] = None,
                 mailboxes=None) -> dict:
        obs = self.last_obs
        arm = self.last_arm
        age_us = None if obs is None else int(now_us) - int(obs.t_origin_us)
        suspended, reason = False, ""
        if obs is None:
            suspended, reason = True, "no_samples"
        elif obs.status != "ok":
            suspended = True
            reason = (obs.provenance.get("scene_reason") if obs.provenance else "") or obs.status
        elif age_us is not None and age_us > self.ttl_us:
            suspended, reason = True, "expired"
        elif self.last_degraded and self.last_degraded.get("reason") in ("expired", "stale_on_arrival"):
            suspended, reason = True, self.last_degraded["reason"]
        joints = {}
        if obs is not None and obs.status != "no_subject":
            for n, j in obs.joints().items():
                joints[n] = [None if j.x is None else round(j.x, 5),
                             None if j.y is None else round(j.y, 5),
                             1 if j.visible else 0, round(float(j.q), 3)]
        side_l = self._side_info(getattr(arm, "left", None))
        side_r = self._side_info(getattr(arm, "right", None))
        if suspended is False and arm is not None and arm.scale is None:
            # sin escala fiable no se evalúan brazos, pero el dato no está caducado
            pass
        snap = {
            "t_us": int(now_us),
            "obs": None if obs is None else {
                "obs_id": obs.obs_id, "status": obs.status,
                "reason": (obs.provenance.get("scene_reason") if obs.provenance else "") or "",
                "t_origin_us": obs.t_origin_us, "t_err_us": obs.t_err_us,
                "t_recv_us": obs.t_recv_us, "age_us": age_us,
                "quality": obs.quality, "frozen": bool(obs.provenance.get("frozen")) if obs.provenance else False,
            },
            "frame_size": list(obs.frame_size) if obs is not None and obs.frame_size else None,
            "joints": joints,
            "arm": {
                "scale": None if arm is None or arm.scale is None else round(float(arm.scale), 4),
                "scale_reason": "" if arm is None else arm.scale_reason,
                "left": side_l, "right": side_r,
                "motion_rel_s": None if arm is None or arm.motion_rel_s is None else round(float(arm.motion_rel_s), 4),
            },
            "episodes_open": list(self.open_episodes.values()),
            "episodes_closed": len(self.closed_episodes),
            "recent_events": self.event_log[-6:],
            "suspended": suspended, "suspend_reason": reason,
            "fps": None if fps is None else round(float(fps), 2),
            "samples": self.samples,
            "last_degraded": self.last_degraded,
        }
        if source is not None:
            snap["counters"] = {
                "frames_read": getattr(source, "frames_read", None),
                "frames_emitted": getattr(source, "frames_emitted", None),
                "frozen_frames": getattr(source, "frozen_frames", None),
                "reconnections": getattr(source, "reconnections", None),
                "inference_calls": getattr(source, "inference_calls", None),
                "silent_ticks": getattr(source, "silent_ticks", None),
            }
        if self.pong is not None:
            snap["paddle"] = {
                "filter": getattr(self.pong.filt, "name", "unknown"),
                "state": self.pong.state, "reason": self.pong.reason,
                "pos": self.pong.paddle_pos,
            }
        if mailboxes is not None:
            snap["mailboxes"] = {
                n: {"offered": c["offered"], "dropped": c["dropped"], "pending": c["pending"],
                    "episodes_rejected": c["episodes_rejected"]}
                for n, c in mailboxes.summary().items()
            }
        return snap


def _fmt_h(v):
    return "—" if v is None else f"{v:+.2f}"


def format_lines(snap: dict) -> list:
    """Líneas de texto para el HUD (ventana OpenCV, consola o HTML)."""
    arm = snap.get("arm", {})
    l, r = arm.get("left", {}), arm.get("right", {})
    fps = "—" if snap.get("fps") is None else f"{snap['fps']:.1f}"
    age = "—"
    if snap.get("obs") and snap["obs"].get("age_us") is not None:
        age = f"{snap['obs']['age_us'] / 1000.0:.0f} ms"
    open_eps = ", ".join(f"{e['type']}:{e['side']}" for e in snap.get("episodes_open", [])) or "ninguno"
    lines = [
        f"FPS: {fps}  |  edad del dato: {age}",
        f"Brazo IZQ: {l.get('phase')} ({l.get('cls')}, h={_fmt_h(l.get('h_rel'))})"
        + ("" if l.get("usable") else f" [no usable: {l.get('reason')}]"),
        f"Brazo DER: {r.get('phase')} ({r.get('cls')}, h={_fmt_h(r.get('h_rel'))})"
        + ("" if r.get("usable") else f" [no usable: {r.get('reason')}]"),
        f"Episodios abiertos: {open_eps}",
    ]
    if snap.get("suspended"):
        lines.append(f"ESTADO: SUSPENDIDO ({snap.get('suspend_reason')})")
    else:
        lines.append("ESTADO: OK")
    if snap.get("paddle"):
        p = snap["paddle"]
        pos = "—" if p.get("pos") is None else f"{p['pos']:.2f}"
        lines.append(f"Pala [{p.get('filter')}]: {p.get('state')} pos={pos}"
                     + (f" ({p.get('reason')})" if p.get("reason") else ""))
    if snap.get("mailboxes"):
        parts = [f"{n}(drop={m.get('dropped')},pend={m.get('pending')})"
                 for n, m in snap["mailboxes"].items()]
        lines.append("Buzones: " + ", ".join(parts))
    return lines


def render_overlay(cv2, image, snap: dict, *, min_q: float = 0.5):
    """Dibuja esqueleto, puntos y texto sobre una copia del fotograma (``cv2`` inyectado)."""
    out = copy.deepcopy(image)
    size = snap.get("frame_size")
    if not size:
        h, w = getattr(image, "shape", (480, 640))[:2]
        size = [w, h]
    w, h = int(size[0]), int(size[1])
    joints = snap.get("joints", {})

    def pt(name):
        j = joints.get(name)
        if not j or not j[2] or j[0] is None or j[1] is None:
            return None
        return int(round(j[0] * w)), int(round(j[1] * h))

    for a, b in SKELETON_EDGES:
        pa, pb = pt(a), pt(b)
        ja, jb = joints.get(a), joints.get(b)
        if pa and pb and ja and jb and ja[3] >= min_q and jb[3] >= min_q:
            cv2.line(out, pa, pb, (0, 200, 0), 2)
    for name in JOINTS:
        p = pt(name)
        if p:
            color = (0, 200, 0) if joints[name][3] >= min_q else (0, 0, 255)
            cv2.circle(out, p, 4, color, -1)
    lines = format_lines(snap)
    for i, text in enumerate(lines):
        y = 22 + i * 20
        cv2.rectangle(out, (4, y - 15), (min(w - 4, 14 + len(text) * 8), y + 5), (0, 0, 0), -1)
        cv2.putText(out, text, (8, y), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (235, 235, 235), 1, cv2.LINE_AA)
    return out


HUD_HTML = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<title>JosVision · live-run HUD</title>
<style>
body{font:14px system-ui,sans-serif;background:#101418;color:#e6e6e6;margin:16px}
.badge{background:#b8860b;color:#000;padding:3px 8px;border-radius:4px;font-weight:700}
.bad{color:#ff8a65}.ok{color:#6fd06f}.mut{color:#8a949e}
canvas{background:#1b222a;border:1px solid #333;display:block;margin:8px 0}
pre{background:#161c22;padding:10px;border-radius:6px;white-space:pre-wrap}
</style></head><body>
<h2>JosVision · demo en vivo <span class="badge" id="jv-badge">EN VIVO · LOCAL</span></h2>
<p class="mut">Solo 127.0.0.1 · sin recursos remotos. Esqueleto, brazo, episodios, FPS, edad y suspensión.</p>
<canvas id="c" width="640" height="480"></canvas>
<div id="info"></div>
<pre id="lines"></pre>
<script>
const LINKS=[["nose","left_eye"],["nose","right_eye"],["left_eye","left_ear"],["right_eye","right_ear"],
["left_shoulder","right_shoulder"],["left_shoulder","left_elbow"],["left_elbow","left_wrist"],
["right_shoulder","right_elbow"],["right_elbow","right_wrist"],["left_shoulder","left_hip"],
["right_shoulder","right_hip"],["left_hip","right_hip"],["left_hip","left_knee"],["left_knee","left_ankle"],
["left_hip","right_hip"],["right_hip","right_knee"],["right_knee","right_ankle"]];
const ed = document.getElementById('lines');
function draw(cv, snap){
  const c=cv.getContext('2d'); const W=cv.width,H=cv.height; c.clearRect(0,0,W,H);
  const fs=snap.frame_size||[640,480]; const sx=W/fs[0], sy=H/fs[1];
  const P=function(n){const j=(snap.joints||{})[n]; if(!j||!j[2]||j[0]===null)return null; return [j[0]*fs[0]*sx,j[1]*fs[1]*sy];};
  c.strokeStyle='#7aa2f7'; c.lineWidth=3;
  LINKS.forEach(function(l){const a=P(l[0]),b=P(l[1]); if(a&&b){c.beginPath();c.moveTo(a[0],a[1]);c.lineTo(b[0],b[1]);c.stroke();}});
  Object.keys(snap.joints||{}).forEach(function(n){const p=P(n); if(!p)return; const j=snap.joints[n];
    c.fillStyle=j[3]<0.5?'#ff8a65':'#e6e6e6'; c.beginPath(); c.arc(p[0],p[1],4,0,7); c.fill();});
  const pd=snap.paddle;
  if(pd&&pd.state==='active'&&pd.pos!=null){const y=40+pd.pos*(H-80); c.fillStyle='#6fd06f'; c.fillRect(20,y-20,12,40);}
}
function lines(snap){
  const arm=snap.arm||{}; const l=arm.left||{}, r=arm.right||{};
  const f=function(v){return v==null?'—':(v>=0?'+':'')+v.toFixed(2);};
  const age=(snap.obs&&snap.obs.age_us!=null)?Math.round(snap.obs.age_us/1000)+' ms':'—';
  const fps=snap.fps==null?'—':snap.fps.toFixed(1);
  const open=(snap.episodes_open||[]).map(function(e){return e.type+':'+e.side;}).join(', ')||'ninguno';
  const out=['FPS: '+fps+'  |  edad del dato: '+age,
    'Brazo IZQ: '+l.phase+' ('+l.cls+', h='+f(l.h_rel)+')'+(l.usable?'':' [no usable: '+l.reason+']'),
    'Brazo DER: '+r.phase+' ('+r.cls+', h='+f(r.h_rel)+')'+(r.usable?'':' [no usable: '+r.reason+']'),
    'Episodios abiertos: '+open,
    'ESTADO: '+(snap.suspended?('SUSPENDIDO ('+snap.suspend_reason+')'):'OK')];
  if(snap.paddle){const p=snap.paddle; out.push('Pala ['+p.filter+']: '+p.state+(p.pos!=null?' pos='+p.pos.toFixed(2):'')+(p.reason?' ('+p.reason+')':''));}
  if(snap.mailboxes){const parts=Object.keys(snap.mailboxes).map(function(n){const m=snap.mailboxes[n];return n+'(drop='+m.dropped+',pend='+m.pending+')';});out.push('Buzones: '+parts.join(', '));}
  return out;
}
async function poll(){
  try{
    const r=await fetch('/state',{cache:'no-store'}); const snap=await r.json();
    draw(document.getElementById('c'), snap); ed.textContent=lines(snap).join('\\n');
    document.getElementById('info').textContent='muestras='+snap.samples+' · obs='+(snap.obs?snap.obs.obs_id:'—');
    document.body.classList.toggle('bad', !!snap.suspended);
  }catch(e){ ed.textContent='sin conexión con live-run ('+e+')'; }
  setTimeout(poll, 200);
}
poll();
</script></body></html>
"""


class _HudHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silencio
        return

    def _send(self, code, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        srv = self.server.hud_server
        if self.path in ("/", "/index.html"):
            self._send(200, HUD_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif self.path == "/state":
            snap = srv.current()
            self._send(200, json.dumps(snap, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")


class HtmlHudServer:
    """Servidor local del HUD en 127.0.0.1 (puerto 0 = efímero). Cierra con ``close()``."""

    def __init__(self, port: int = 8765, host: str = "127.0.0.1"):
        if host != "127.0.0.1":
            raise ValueError("el HUD local solo puede escuchar en 127.0.0.1")
        self._lock = threading.Lock()
        self._snap = {"samples": 0, "suspended": True, "suspend_reason": "waiting"}
        self._httpd = ThreadingHTTPServer((host, int(port)), _HudHandler)
        self._httpd.daemon_threads = True
        self._httpd.hud_server = self
        self.host, self.port = self._httpd.server_address[0], self._httpd.server_address[1]
        self.url = f"http://{self.host}:{self.port}/"
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="jv-hud-http", daemon=True)
        self._thread.start()

    def update(self, snap: dict) -> None:
        with self._lock:
            self._snap = snap

    def current(self) -> dict:
        with self._lock:
            return dict(self._snap)

    def close(self) -> None:
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        finally:
            if self._thread.is_alive():
                self._thread.join(timeout=2.0)


def write_static_hud(path: str, snapshots: list, summary: Optional[dict] = None,
                     title: str = "live-run (SINTÉTICO)") -> str:
    """Escribe un HTML autocontenido con una lista de instantáneas (para modo ``--synthetic``)."""
    import os
    data = {"title": title, "snapshots": snapshots, "summary": summary or {}}
    page = """<!doctype html><html lang="es"><head><meta charset="utf-8"><title>@@TITLE@@</title>
<style>body{font:14px system-ui,sans-serif;background:#101418;color:#e6e6e6;margin:16px}
.badge{background:#b8860b;color:#000;padding:3px 8px;border-radius:4px;font-weight:700}
canvas{background:#1b222a;border:1px solid #333;display:block;margin:8px 0}pre{background:#161c22;padding:10px}</style>
</head><body><h2>@@TITLE@@ <span class="badge">DATOS SINTÉTICOS</span></h2>
<input type="range" id="sl" min="0" max="0" value="0" style="width:520px">
<button id="play">▶</button><span id="t"></span>
<canvas id="c" width="640" height="480"></canvas><pre id="lines"></pre>
<script type="application/json" id="jv-data">@@DATA@@</script>
<script>
const D=JSON.parse(document.getElementById('jv-data').textContent);
const S=D.snapshots; const LINKS=[["nose","left_eye"],["nose","right_eye"],["left_eye","left_ear"],["right_eye","right_ear"],
["left_shoulder","right_shoulder"],["left_shoulder","left_elbow"],["left_elbow","left_wrist"],
["right_shoulder","right_elbow"],["right_elbow","right_wrist"],["left_shoulder","left_hip"],
["right_shoulder","right_hip"],["left_hip","right_hip"],["left_hip","left_knee"],["left_knee","left_ankle"],
["right_hip","right_knee"],["right_knee","right_ankle"]];
const sl=document.getElementById('sl'); sl.max=Math.max(0,S.length-1); let i=0,timer=null;
function draw(){
 const snap=S[i]; if(!snap)return; sl.value=i;
 const cv=document.getElementById('c'),c=cv.getContext('2d');const W=cv.width,H=cv.height;c.clearRect(0,0,W,H);
 const fs=snap.frame_size||[640,480];const sx=W/fs[0],sy=H/fs[1];
 const P=function(n){const j=(snap.joints||{})[n];if(!j||!j[2]||j[0]===null)return null;return [j[0]*fs[0]*sx,j[1]*fs[1]*sy];};
 c.strokeStyle='#7aa2f7';c.lineWidth=3;
 LINKS.forEach(function(l){const a=P(l[0]),b=P(l[1]);if(a&&b){c.beginPath();c.moveTo(a[0],a[1]);c.lineTo(b[0],b[1]);c.stroke();}});
 Object.keys(snap.joints||{}).forEach(function(n){const p=P(n);if(!p)return;const j=snap.joints[n];c.fillStyle=j[3]<0.5?'#ff8a65':'#e6e6e6';c.beginPath();c.arc(p[0],p[1],4,0,7);c.fill();});
 const pd=snap.paddle;if(pd&&pd.state==='active'&&pd.pos!=null){const y=40+pd.pos*(H-80);c.fillStyle='#6fd06f';c.fillRect(20,y-20,12,40);}
 const arm=snap.arm||{},l=arm.left||{},r=arm.right||{};
 const f=function(v){return v==null?'—':(v>=0?'+':'')+v.toFixed(2);};
 const age=(snap.obs&&snap.obs.age_us!=null)?Math.round(snap.obs.age_us/1000)+' ms':'—';
 const open=(snap.episodes_open||[]).map(function(e){return e.type+':'+e.side;}).join(', ')||'ninguno';
 const out=['FPS: '+(snap.fps==null?'—':snap.fps.toFixed(1))+'  |  edad del dato: '+age,
 'Brazo IZQ: '+l.phase+' ('+l.cls+', h='+f(l.h_rel)+')'+(l.usable?'':' [no usable: '+l.reason+']'),
 'Brazo DER: '+r.phase+' ('+r.cls+', h='+f(r.h_rel)+')'+(r.usable?'':' [no usable: '+r.reason+']'),
 'Episodios abiertos: '+open,'ESTADO: '+(snap.suspended?('SUSPENDIDO ('+snap.suspend_reason+')'):'OK')];
 if(snap.paddle){const p=snap.paddle;out.push('Pala ['+p.filter+']: '+p.state+(p.pos!=null?' pos='+p.pos.toFixed(2):'')+(p.reason?' ('+p.reason+')':''));}
 if(snap.mailboxes){const parts=Object.keys(snap.mailboxes).map(function(n){const m=snap.mailboxes[n];return n+'(drop='+m.dropped+',pend='+m.pending+')';});out.push('Buzones: '+parts.join(', '));}
 document.getElementById('lines').textContent=out.join('\\n');
 document.getElementById('t').textContent=' t='+snap.t_us+' µs · '+(i+1)+'/'+S.length;
}
sl.oninput=function(){i=parseInt(sl.value,10);draw();};
document.getElementById('play').onclick=function(){if(timer){clearInterval(timer);timer=null;return;}timer=setInterval(function(){if(i>=S.length-1){clearInterval(timer);timer=null;return;}i++;draw();},120);};
draw();
</script></body></html>"""
    text = page.replace("@@TITLE@@", title).replace("@@DATA@@", json.dumps(data, ensure_ascii=False))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path
