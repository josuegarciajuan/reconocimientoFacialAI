"""Servidor local de la UI de laboratorio en ``/rf/lab`` (solo 127.0.0.1, sin dependencias).

Rutas:
  GET  /rf/lab                 página de la UI (HTML autocontenido)
  GET  /rf/lab/api/status      definición de comprobaciones, trabajos y entorno
  POST /rf/lab/api/run         {"check": "<id>"} lanza una comprobación en segundo plano
  GET  /rf/lab/api/job/<id>    estado/resultado de un trabajo

No sirve archivos del repositorio ni abre puertos fuera de loopback.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .checks import (CHECKS, OUT_ROOT_DEFAULT, check_defs_public, find_repo_root)

PREFIX = "/rf/lab"


class JobManager:
    def __init__(self, ctx: dict):
        self.ctx = ctx
        self.checks = {c["id"]: c for c in CHECKS}
        self._lock = threading.Lock()
        self._jobs: dict = {}
        self._order: list = []

    def start(self, check_id: str):
        chk = self.checks.get(check_id)
        if chk is None:
            raise KeyError(check_id)
        with self._lock:
            for jid in self._order:
                j = self._jobs[jid]
                if j["check"] == check_id and j["status"] == "running":
                    return dict(j)
            jid = "job-" + uuid.uuid4().hex[:10]
            job = {"id": jid, "check": check_id, "title": chk["title"],
                   "status": "running", "started_unix": time.time(), "finished_unix": None,
                   "summary": None, "log": ""}
            self._jobs[jid] = job
            self._order.append(jid)
            threading.Thread(target=self._worker, args=(jid, chk), daemon=True,
                             name=f"jv-job-{check_id}").start()
            return dict(job)

    def _worker(self, jid: str, chk: dict):
        try:
            res = chk["run"](self.ctx)
            status = res.get("status", "failed")
            summary = res.get("summary")
            log = res.get("log", "")
        except Exception as exc:  # noqa: BLE001
            status, summary, log = "failed", {"error": f"{type(exc).__name__}: {exc}"}, ""
        with self._lock:
            j = self._jobs[jid]
            j.update(status=status, summary=summary, log=log, finished_unix=time.time())

    def get(self, jid: str):
        with self._lock:
            j = self._jobs.get(jid)
            return dict(j) if j else None

    def jobs(self):
        with self._lock:
            return [dict(self._jobs[jid]) for jid in reversed(self._order)][:50]

    def latest_by_check(self):
        out = {}
        with self._lock:
            for jid in reversed(self._order):
                j = self._jobs[jid]
                out.setdefault(j["check"], dict(j))
        return out

    def running(self):
        with self._lock:
            return any(self._jobs[j]["status"] == "running" for j in self._jobs)


HTML = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<title>JosVision · Laboratorio</title>
<style>
:root{color-scheme:dark}
body{font:14px system-ui,sans-serif;background:#0f1318;color:#e6e6e6;margin:18px}
h1{font-size:20px;margin:0 0 4px}.mut{color:#8a949e}.badge{background:#2b6cb0;color:#fff;padding:2px 8px;border-radius:4px;font-weight:600;font-size:12px}
.card{background:#161c22;border:1px solid #26303a;border-radius:8px;padding:12px 14px;margin:10px 0}
.card h3{margin:0 0 4px;font-size:15px}
button{background:#2b6cb0;color:#fff;border:0;border-radius:5px;padding:6px 12px;cursor:pointer;font-size:13px}
button:disabled{background:#39424c;cursor:not-allowed}
.row{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
.st{padding:2px 8px;border-radius:4px;font-weight:700;font-size:12px}
.passed{background:#155724;color:#8ff0a4}.failed{background:#7a1f1f;color:#ffb3b3}
.skipped{background:#5c4a12;color:#ffe08a}.running{background:#1f4d7a;color:#b3d9ff}
pre{background:#0d1117;border:1px solid #26303a;border-radius:6px;padding:8px;overflow:auto;max-height:280px;font-size:12px;margin:8px 0 0}
details{margin-top:6px} summary{cursor:pointer;color:#9fb3c8}
.top{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:10px}
.env{font-size:12px;color:#9fb3c8}
</style></head><body>
<div class="top">
  <div><h1>JosVision · Laboratorio <span class="badge">solo 127.0.0.1 · /rf/lab</span></h1>
  <div class="mut">Ejecuta las comprobaciones de software (sintéticas) y muestra si se superan. Nada físico se declara verificado con datos sintéticos.</div></div>
  <div><button id="runall">▶ Ejecutar todo</button></div>
</div>
<div class="env" id="env"></div>
<div id="checks"></div>
<div class="card"><h3>Resultados recientes</h3><div id="jobs" class="mut">—</div></div>
<script>
const LABEL={passed:'PASA',failed:'FALLA',skipped:'OMITIDA',running:'EN CURSO'};
let state=null;
function el(id){return document.getElementById(id);}
function esc(s){return String(s==null?'':s).replace(/[&<>]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;'}[c];});}
function fmtTime(u){return u?new Date(u*1000).toLocaleTimeString():'—';}
function render(){
  if(!state)return;
  const latest={};(state.jobs||[]).forEach(function(j){if(!latest[j.check])latest[j.check]=j;});
  el('env').textContent='python: '+state.env.python+' · repo: '+(state.env.repo_root||'no detectado')+
    ' · modelo: '+(state.env.model||'no configurado (puerta 1 PENDIENTE: modo sintético)')+
    ' · cámara: '+state.env.camera+' · salidas: '+state.env.out_root;
  let h='';
  state.checks.forEach(function(c){
    const j=latest[c.id];
    const st=j?j.status:'';
    const disabled=(j&&j.status==='running')||(!c.needs_model? false : !state.env.model);
    h+='<div class="card"><div class="row"><div><h3>'+esc(c.title)+' <span class="mut" style="font-weight:400">· '+esc(c.id)+'</span></h3>'+
       '<div class="mut">'+esc(c.description)+'</div></div>'+
       '<div style="display:flex;gap:8px;align-items:center">'+
       (st?'<span class="st '+st+'">'+LABEL[st]+'</span>':'<span class="mut">sin ejecutar</span>')+
       '<button data-check="'+esc(c.id)+'" '+(disabled?'disabled':'')+'>Ejecutar</button></div></div>';
    if(j&&j.summary) h+='<pre>'+esc(JSON.stringify(j.summary,null,2))+'</pre>';
    if(j&&j.log) h+='<details><summary>salida ('+esc(j.status)+', '+fmtTime(j.finished_unix||j.started_unix)+')</summary><pre>'+esc(j.log)+'</pre></details>';
    h+='</div>';
  });
  el('checks').innerHTML=h;
  document.querySelectorAll('button[data-check]').forEach(function(b){
    b.onclick=function(){run(b.getAttribute('data-check'));};
  });
  const jobs=(state.jobs||[]);
  el('jobs').innerHTML=jobs.length?jobs.slice(0,25).map(function(j){
    return '<div>'+esc(fmtTime(j.started_unix))+' · '+esc(j.title)+' → <span class="st '+j.status+'">'+LABEL[j.status]+'</span></div>';
  }).join(''):'—';
}
async function refresh(){
  try{const r=await fetch('/rf/lab/api/status',{cache:'no-store'});state=await r.json();render();}catch(e){
    el('env').textContent='sin conexión con el servidor de laboratorio: '+e;
  }
  setTimeout(refresh, (state&&(state.jobs||[]).some(function(j){return j.status==='running';}))?700:2500);
}
async function run(id){
  await fetch('/rf/lab/api/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({check:id})});
  refreshSoon();
}
async function runAll(){
  const btn=el('runall');btn.disabled=true;
  for(const c of state.checks){
    if(c.needs_model&&!state.env.model) continue;
    await fetch('/rf/lab/api/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({check:c.id})});
    // esperar a que termine antes de lanzar la siguiente (secuencial)
    for(let k=0;k<3600;k++){
      const r=await fetch('/rf/lab/api/status',{cache:'no-store'});const s=await r.json();state=s;render();
      if(!s.jobs.some(function(j){return j.check===c.id&&j.status==='running';})) break;
      await new Promise(function(res){setTimeout(res,500);});
    }
  }
  btn.disabled=false;refreshSoon();
}
let t=null;function refreshSoon(){if(t)clearTimeout(t);t=setTimeout(refresh,150);}
refresh();
</script></body></html>"""


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self):
        srv = self.server.labui
        path = self.path.split("?", 1)[0]
        if path in (PREFIX, PREFIX + "/"):
            self._send(200, HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path == PREFIX + "/api/status":
            self._json(200, {"checks": check_defs_public(), "jobs": srv.jobs.jobs(),
                             "env": {"python": sys.executable,
                                     "repo_root": srv.ctx.get("repo_root"),
                                     "model": srv.ctx.get("model"),
                                     "camera": srv.ctx.get("camera"),
                                     "profile": srv.ctx.get("profile"),
                                     "out_root": srv.ctx.get("out_root"),
                                     "url": srv.url}})
        elif path.startswith(PREFIX + "/api/job/"):
            jid = path[len(PREFIX + "/api/job/"):]
            job = srv.jobs.get(jid)
            if job is None:
                self._json(404, {"error": "trabajo no encontrado"})
            else:
                self._json(200, job)
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self):
        srv = self.server.labui
        path = self.path.split("?", 1)[0]
        if path != PREFIX + "/api/run":
            self._json(404, {"error": "ruta no encontrada"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n > 0 else b"{}"
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            self._json(400, {"error": "cuerpo JSON inválido"})
            return
        check_id = body.get("check")
        try:
            job = srv.jobs.start(str(check_id))
        except KeyError:
            self._json(404, {"error": f"comprobación desconocida: {check_id}"})
            return
        self._json(200, {"job": job})


class LabUiServer:
    """Servidor de la UI local. ``port=0`` usa puerto efímero (útil en pruebas)."""

    def __init__(self, *, host: str = "127.0.0.1", port: int = 8790, model: str | None = None,
                 camera: str = "0", profile: str = "labs/josvision/profiles/lab01.json",
                 out_root: str = OUT_ROOT_DEFAULT, repo_root: str | None = None,
                 duration_s: float = 10.0):
        if host != "127.0.0.1":
            raise ValueError("la UI de laboratorio solo puede escuchar en 127.0.0.1")
        self.ctx = {
            "python": sys.executable,
            "repo_root": repo_root if repo_root is not None else find_repo_root(),
            "out_root": out_root,
            "model": model,
            "camera": camera,
            "profile": profile,
            "duration_s": duration_s,
        }
        self.jobs = JobManager(self.ctx)
        self._httpd = ThreadingHTTPServer((host, int(port)), _Handler)
        self._httpd.daemon_threads = True
        self._httpd.labui = self
        self.host = self._httpd.server_address[0]
        self.port = self._httpd.server_address[1]
        self.url = f"http://{self.host}:{self.port}{PREFIX}"
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        name="jv-labui", daemon=True)
        self._thread.start()
        return self

    def serve_forever(self):
        self._httpd.serve_forever()

    def stop(self):
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        finally:
            if self._thread and self._thread.is_alive():
                self._thread.join(timeout=2.0)


def build_server(**kwargs) -> LabUiServer:
    return LabUiServer(**kwargs)


def cmd_labui(args) -> int:
    try:
        srv = LabUiServer(host=args.host, port=args.port, model=args.model,
                          camera=args.camera, profile=args.profile,
                          out_root=args.out_root, repo_root=args.repo_root,
                          duration_s=args.duration_s)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 2
    info = {"ok": True, "url": srv.url, "host": srv.host, "port": srv.port,
            "path": PREFIX, "model": srv.ctx.get("model"),
            "camera": srv.ctx.get("camera"), "out_root": srv.ctx.get("out_root"),
            "repo_root": srv.ctx.get("repo_root"),
            "nota": "solo 127.0.0.1; detener con Ctrl+C. Si miras desde otro equipo: ssh -L %d:127.0.0.1:%d <host>" % (srv.port, srv.port)}
    print(json.dumps(info, ensure_ascii=False), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
    return 0
