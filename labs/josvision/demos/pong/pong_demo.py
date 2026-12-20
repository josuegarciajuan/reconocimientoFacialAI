#!/usr/bin/env python3
"""LAB02.3 · Demostración Human Pong (sin identidad, solo la mano).

Pantalla mínima local: una pala controlada por la muñeca de un voluntario, con filtros
OPCIONALES aplicados en el CONSUMIDOR (el núcleo entrega la medición). Indicador de
suspensión visible; si no hay dato fiable la pala se detiene con motivo (no conserva el
último valor). No implementa reglas completas de Human Pong ni marcador (eso es JosPlay).

Uso sintético (sin cámara ni datos reales):
    PYTHONPATH=packages/josvision/src:labs/josvision/src \
        python3 labs/josvision/demos/pong/pong_demo.py --out /tmp/opencode/pong.html --filter ema
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from josvision import Consumer, Degradation, Observation, SampleContext, Session, VirtualClock

from josvision_lab.consumers import PaddleConsumer
from josvision_lab.lab02.filters import DirectFilter, EmaFilter, OneEuroFilter
from josvision_lab.lab02.pong import FilteredPaddleConsumer, make_filter
from josvision_lab.runner import make_session
from josvision_lab.scenarios import CATALOG
from josvision_lab.synthetic import SyntheticArmSource


def run_demo(filter_name: str = "direct", scenario: str = "T01") -> dict:
    filt = make_filter(filter_name)
    consumer = FilteredPaddleConsumer(filt, side="right", name="paddle")
    session = make_session("lab02-pong", [consumer], profile="lab.minimal", capabilities=("observations",))
    added = session.add_consumer(consumer)
    if not added.available:
        raise RuntimeError(f"no se pudo registrar el consumidor: {added.reason}")
    source = SyntheticArmSource(CATALOG[scenario]())
    session.run(source)
    return {"filter": filter_name, "scenario": scenario, "consumer": consumer.result()}


HTML = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<title>Human Pong · LAB02.3 (SINTÉTICO)</title>
<style>
body{font:14px system-ui,sans-serif;background:#101418;color:#e6e6e6;margin:16px}
.badge{background:#b8860b;color:#000;padding:3px 8px;border-radius:4px;font-weight:700}
canvas{background:#1b222a;border:1px solid #333;display:block;margin:8px 0}
.mut{color:#8a949e}
</style></head><body>
<h2>Human Pong · pala por muñeca <span class="badge">DATOS SINTÉTICOS · LAB02.3</span></h2>
<p class="mut">Filtro: <b id="filter"></b> · Sin dato fiable la pala se detiene y muestra el motivo.</p>
<div>Suspensión: <b id="sus"></b> · t=<span id="t"></span></div>
<canvas id="c" width="480" height="320"></canvas>
<script id="jv-data" type="application/json">@@DATA@@</script>
<script>
const D=JSON.parse(document.getElementById('jv-data').textContent);
const c=document.getElementById('c'),g=c.getContext('2d');
const recs=D.consumer.records;
document.getElementById('filter').textContent=D.filter;
let i=0;
function draw(){
  const r=recs[i]||recs[recs.length-1];
  g.fillStyle='#1b222a';g.fillRect(0,0,c.width,c.height);
  g.fillStyle='#8a949e';g.fillText('t='+(r.t_in_us/1000).toFixed(0)+' ms',8,16);
  if(r.state==='active'&&r.filtered!=null){
    const y=40+r.filtered*(c.height-80);
    g.fillStyle='#6fd06f';g.fillRect(40,y-18,14,36);
    g.fillStyle='#e6e6e6';g.beginPath();g.arc(340,y,7,0,Math.PI*2);g.fill();
    document.getElementById('sus').textContent='no';
  } else {
    document.getElementById('sus').textContent='SÍ ('+(r.reason||'')+')';
  }
  document.getElementById('t').textContent=(r.t_in_us/1000).toFixed(0)+' ms';
}
document.addEventListener('keydown',e=>{if(e.key==='ArrowRight'){i=Math.min(recs.length-1,i+1);draw();}
 if(e.key==='ArrowLeft'){i=Math.max(0,i-1);draw();}});
draw();
</script></body></html>
"""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Human Pong LAB02.3 (sintético)")
    ap.add_argument("--filter", choices=["direct", "ema", "one_euro"], default="ema")
    ap.add_argument("--scenario", default="T01", choices=sorted(CATALOG))
    ap.add_argument("--out", help="escribe un HTML autocontenido en esta ruta")
    ap.add_argument("--compare", action="store_true", help="mide los 3 filtros sobre el escenario")
    a = ap.parse_args(argv)
    if a.compare:
        out = {f: run_demo(f, a.scenario) for f in ("direct", "ema", "one_euro")}
        print(json.dumps({"scenario": a.scenario, "results": {
            k: {"samples_used": v["consumer"]["samples_used"],
                "final_state": v["consumer"]["final_state"]} for k, v in out.items()}}, ensure_ascii=False))
        return 0
    res = run_demo(a.filter, a.scenario)
    if a.out:
        os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
        html = HTML.replace("@@DATA@@", json.dumps(res, ensure_ascii=False))
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write(html)
        print(json.dumps({"ok": True, "out": a.out, "filter": a.filter,
                          "samples_used": res["consumer"]["samples_used"]}))
    else:
        print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
