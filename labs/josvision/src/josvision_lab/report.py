"""Informe HTML autocontenido de una ejecución (sin servidor, sin red, sin dependencias remotas).

Los datos viajan en ``<script type="application/json" id="jv-data">``: así una comprobación
automática puede verificar que el informe representa las muestras y los resultados guardados.
"""
from __future__ import annotations

import html
import json
import os

from josvision import RunReader

LINKS = ("left_shoulder", "left_elbow", "left_wrist", "right_shoulder", "right_elbow", "right_wrist")


def collect(run_dir: str) -> dict:
    rd = RunReader(run_dir)
    samples, ticks = [], []
    for it in rd.iter_samples():
        if hasattr(it, "obs_id"):
            j = it.joints()
            samples.append({"i": it.obs_id, "t": it.t_origin_us, "r": it.t_recv_us, "s": it.status,
                            "k": it.clock, "w": it.frame_size[0] if it.frame_size else 1, "h": it.frame_size[1] if it.frame_size else 1,
                            "j": {n: [v.x, v.y, 1 if v.visible else 0, round(v.q, 3)] for n, v in j.items()}})
        else:
            ticks.append(it.t_us)
    events = [e.to_dict() for e in rd.iter_events()]
    cons = {}
    cdir = os.path.join(run_dir, "consumers")
    if os.path.isdir(cdir):
        for n in sorted(os.listdir(cdir)):
            with open(os.path.join(cdir, n), encoding="utf-8") as fh:
                cons[n[:-5]] = json.load(fh)
    return {"run_id": rd.manifest["run_id"], "mode": rd.manifest.get("mode"), "ttl_us": rd.manifest["config"]["ttl_us"],
            "clock": rd.manifest.get("clock"), "origin": rd.manifest["source"]["origin"], "samples": samples,
            "ticks": ticks, "events": events, "consumers": cons}


TEMPLATE = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<title>@@TITLE@@</title>
<style>
body{font:14px system-ui,sans-serif;margin:16px;background:#101418;color:#e6e6e6}
.badge{background:#b8860b;color:#000;padding:4px 10px;border-radius:4px;font-weight:700}
canvas{background:#1b222a;border:1px solid #333;display:block;margin:8px 0}
.row{display:flex;gap:16px;flex-wrap:wrap}.card{background:#161c22;padding:10px;border-radius:6px;min-width:260px}
button{font-size:14px;padding:4px 12px;margin-right:4px}
table{border-collapse:collapse}td,th{padding:2px 8px;border-bottom:1px solid #2a323a;text-align:right}
.ok{color:#6fd06f}.bad{color:#ff8a65}.mut{color:#8a949e}
</style></head><body>
<h2>@@TITLE@@ <span class="badge" id="jv-badge">DATOS SINTÉTICOS</span></h2>
<p class="mut">Ejecución <code id="jv-run"></code> · modo <span id="jv-mode"></span> · reloj <span id="jv-clock"></span>. Lo que ves es evidencia del SOFTWARE; no mide ninguna cámara ni modelo.</p>
<div>
<button id="jv-play">▶ Reproducir</button><button id="jv-pause">⏸ Pausa</button>
<button id="jv-back">◀ −1 muestra</button><button id="jv-fwd">+1 muestra ▶</button>
<input type="range" id="jv-slider" min="0" max="0" value="0" style="width:420px">
<span id="jv-time"></span></div>
<div class="row">
<div class="card"><b>Brazos (vista anatómica, espejo de presentación NO aplicado)</b>
<canvas id="jv-canvas" width="360" height="360"></canvas></div>
<div class="card"><b>Muestra inspeccionada</b>
<table id="jv-inspect"></table></div>
<div class="card"><b>Pala y quietud</b>
<div id="jv-paddle"></div><div id="jv-still"></div><div id="jv-state"></div></div></div>
<div class="card" style="margin-top:12px"><b>Línea temporal</b> (episodios: azul = confirmado/abierto, hueco = incompleto)
<canvas id="jv-timeline" width="900" height="120"></canvas>
<table id="jv-events"></table></div>
<script type="application/json" id="jv-data">@@DATA@@</script>
<script>
(function(){
var D=JSON.parse(document.getElementById('jv-data').textContent);
var S=D.samples,idx=0,timer=null;
var LINKS=[["left_shoulder","left_elbow"],["left_elbow","left_wrist"],["right_shoulder","right_elbow"],["right_elbow","right_wrist"],["left_shoulder","right_shoulder"]];
document.getElementById('jv-run').textContent=D.run_id;document.getElementById('jv-mode').textContent=D.mode;
document.getElementById('jv-clock').textContent=D.clock;
var sl=document.getElementById('jv-slider');sl.max=Math.max(0,S.length-1);
function stateAt(list,t,key){var cur=null;for(var i=0;i<list.length;i++){if(list[i][0]<=t)cur=list[i];else break;}return cur;}
function draw(){
 var s=S[idx];if(!s)return;sl.value=idx;
 document.getElementById('jv-time').textContent=' t='+s.t+' µs ('+(s.t/1000)+' ms) · '+(idx+1)+'/'+S.length;
 var c=document.getElementById('jv-canvas').getContext('2d');c.clearRect(0,0,360,360);
 var px=function(n){var j=s.j[n];if(!j||!j[2])return null;return [j[0]*360,j[1]*360];};
 c.strokeStyle='#7aa2f7';c.lineWidth=3;
 LINKS.forEach(function(l){var a=px(l[0]),b=px(l[1]);if(a&&b){c.beginPath();c.moveTo(a[0],a[1]);c.lineTo(b[0],b[1]);c.stroke();}});
 Object.keys(s.j).forEach(function(n){var p=px(n);if(!p){return;}c.fillStyle=s.j[n][3]<0.5?'#ff8a65':'#e6e6e6';c.beginPath();c.arc(p[0],p[1],5,0,7);c.fill();});
 var pad=stateAt(D.consumers.paddle?D.consumers.paddle.trajectory:[],s.t);
 if(pad){c.fillStyle='#6fd06f';c.fillRect(340,pad[1]*360-20,10,40);}
 var tb='<tr><th>punto</th><th>x</th><th>y</th><th>visible</th><th>q</th></tr>';
 Object.keys(s.j).forEach(function(n){var j=s.j[n];tb+='<tr><td>'+n+'</td><td>'+(j[0]===null?'—':j[0])+'</td><td>'+(j[1]===null?'—':j[1])+'</td><td>'+(j[2]?'sí':'<span class="bad">no</span>')+'</td><td>'+j[3]+'</td></tr>';});
 tb+='<tr><td>obs_id</td><td colspan=4>'+s.i+'</td></tr><tr><td>origen µs / reloj</td><td colspan=4>'+s.t+' / '+s.k+'</td></tr><tr><td>recepción µs</td><td colspan=4>'+(s.r===null?'—':s.r)+'</td></tr><tr><td>estado</td><td colspan=4>'+s.s+'</td></tr>';
 document.getElementById('jv-inspect').innerHTML=tb;
 var ch=D.consumers.paddle?D.consumers.paddle.state_changes:[];var st='—';ch.forEach(function(x){if(x[0]<=s.t)st=x[1]+(x[2]?' ('+x[2]+')':'');});
 document.getElementById('jv-paddle').innerHTML='Pala: <b>'+st+'</b>'+(pad?' · posición '+pad[1]:'');
 var ch2=D.consumers.stillness?D.consumers.stillness.state_changes:[];var st2='—';ch2.forEach(function(x){if(x[0]<=s.t)st2=x[1]+(x[2]?' ('+x[2]+')':'');});
 document.getElementById('jv-still').innerHTML='Quietud de brazos: <b>'+st2+'</b>';
 var open=[];D.events.forEach(function(e){if(e.at_us<=s.t){if(e.phase==='confirmed')open.push(e.type+':'+e.attrs.side);else{var k=e.type+':'+e.attrs.side;var i=open.indexOf(k);if(i>=0)open.splice(i,1);}}});
 document.getElementById('jv-state').innerHTML='Episodios abiertos: <b>'+(open.join(', ')||'ninguno')+'</b>';
 timeline();
}
function timeline(){
 var c=document.getElementById('jv-timeline').getContext('2d');c.clearRect(0,0,900,120);
 if(!S.length)return;var t0=S[0].t,t1=S[S.length-1].t||1,k=880/Math.max(1,(t1-t0));
 var rows={};D.events.forEach(function(e){var key=e.event_id;rows[key]=rows[key]||{e:e};if(e.phase==='confirmed')rows[key].c=e;else rows[key].x=e;});
 var y=14;Object.keys(rows).forEach(function(id){var r=rows[id],a=r.c||r.x;var st=a.start_us,en=r.x&&r.x.end_us!==null?r.x.end_us:(r.x?r.x.last_observed_us:t1);
  c.fillStyle=(r.x&&!r.x.end_observed)?'#ff8a65':'#7aa2f7';c.fillRect(10+(st-t0)*k,y,Math.max(2,(en-st)*k),10);
  c.fillStyle='#e6e6e6';c.font='10px sans-serif';c.fillText(a.type+' '+a.attrs.side,12+(st-t0)*k,y+9);y+=14;});
 c.strokeStyle='#6fd06f';var x=10+(S[idx].t-t0)*k;c.beginPath();c.moveTo(x,0);c.lineTo(x,120);c.stroke();
}
var ev='<tr><th>tipo</th><th>lado</th><th>fase</th><th>confirmado µs</th><th>inicio µs</th><th>fin µs</th><th>cierre</th><th>inicio obs.</th><th>fin obs.</th></tr>';
D.events.forEach(function(e){ev+='<tr><td>'+e.type+'</td><td>'+e.attrs.side+'</td><td>'+e.phase+'</td><td>'+e.at_us+'</td><td>'+e.start_us+'</td><td>'+(e.end_us===null?'—':e.end_us)+'</td><td>'+(e.closure_reason||'—')+'</td><td>'+(e.start_observed?'sí':'no')+'</td><td>'+(e.end_observed?'sí':'no')+'</td></tr>';});
document.getElementById('jv-events').innerHTML=ev;
function go(i){idx=Math.max(0,Math.min(S.length-1,i));draw();}
document.getElementById('jv-play').onclick=function(){if(timer)return;timer=setInterval(function(){if(idx>=S.length-1){clearInterval(timer);timer=null;return;}go(idx+1);},50);};
document.getElementById('jv-pause').onclick=function(){clearInterval(timer);timer=null;};
document.getElementById('jv-back').onclick=function(){go(idx-1);};
document.getElementById('jv-fwd').onclick=function(){go(idx+1);};
sl.oninput=function(){go(parseInt(sl.value,10));};
window.jvGoto=function(tUs){for(var i=0;i<S.length;i++){if(S[i].t>=tUs){go(i);return i;}}go(S.length-1);return S.length-1;};
draw();
})();
</script></body></html>
"""


def render(run_dir: str, title: str) -> str:
    data = collect(run_dir)
    payload = json.dumps(data, separators=(",", ":"), allow_nan=False).replace("</", "<\\/")
    return TEMPLATE.replace("@@TITLE@@", html.escape(title)).replace("@@DATA@@", payload)


def write_report(run_dir: str, title: str = "Informe JosVision") -> str:
    path = os.path.join(run_dir, "report.html")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(render(run_dir, title))
    os.replace(tmp, path)
    return path


def extract_data(html_text: str) -> dict:
    """Recupera el JSON embebido (usado por la comprobación automatizada del informe)."""
    a = html_text.index('id="jv-data">') + len('id="jv-data">')
    b = html_text.index("</script>", a)
    return json.loads(html_text[a:b].replace("<\\/", "</"))
