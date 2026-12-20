#!/usr/bin/env python3
"""Comprobación del plan JosVision. Fuente canónica del inventario: docs/josvision/estado.json.

Detecta: identificadores duplicados, dependencias inexistentes o cíclicas, enlaces internos rotos,
requisitos sin prueba o sin fase, subfases sin ficha (y fichas huérfanas), campos obligatorios
ausentes en las fichas, estados "verificado" sin evidencia existente, fases futuras marcadas como
superadas y fichas que son plantillas repetidas con otros nombres (similitud léxica).

Uso: python check_plan.py [--root <raíz del repo>]   (código de salida 0 = sin errores)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

ESTADOS = {"planificado", "en_curso", "bloqueado", "implementado_sin_verificar", "verificado"}
CAMPOS = ["Finalidad", "Requisitos JV", "Dependencias", "Entradas y datos", "Alcance", "Integración",
          "Implementación", "Comportamiento", "Pruebas", "Métricas", "Entregables", "Cierre"]
DOCS = ["README.md", "auditoria.md", "arquitectura.md", "contratos.md", "plan.md", "validacion.md",
        "operacion.md", "aceptacion.md", "guia-autores.md", "estado.json", "reanudar.md"]


def slug(h: str) -> str:
    h = re.sub(r"[`*_]", "", h.strip().lower())
    h = re.sub(r"[^\w\- ·.]", "", h, flags=re.UNICODE)
    h = h.replace("·", "").replace(".", "")
    return re.sub(r"\s", "-", re.sub(r"\s+", " ", h.strip()))


def tokens(text: str) -> set:
    return set(w for w in re.findall(r"[a-záéíóúñü0-9_.]{4,}", text.lower()))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")))
    a = ap.parse_args()
    root = a.root
    base = os.path.join(root, "docs", "josvision")
    errs: list = []
    E = errs.append

    for d in DOCS:
        if not os.path.exists(os.path.join(base, d)):
            E(f"falta docs/josvision/{d}")
    try:
        st = json.load(open(os.path.join(base, "estado.json"), encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "errors": [f"estado.json ilegible: {exc}"]}))
        return 1

    fases = st["fases"]; subs = st["subfases"]; reqs = st["requisitos"]
    ids = [x["id"] for x in fases] + [x["id"] for x in subs] + [x["id"] for x in reqs]
    for i in sorted(set(i for i in ids if ids.count(i) > 1)):
        E(f"identificador duplicado: {i}")
    exp = st.get("esperado", {})
    if len(fases) != exp.get("fases") or len(subs) != exp.get("subfases"):
        E(f"inventario {len(fases)} fases/{len(subs)} subfases != esperado {exp}")
    sid = {s["id"]: s for s in subs}
    fid = {f["id"] for f in fases}

    for f in fases:
        for s in f["subfases"]:
            if s not in sid or sid[s]["fase"] != f["id"]:
                E(f"fase {f['id']}: subfase {s} inexistente o de otra fase")
    for s in subs:
        if s["fase"] not in fid:
            E(f"{s['id']}: fase {s['fase']} inexistente")
        if s["estado"] not in ESTADOS:
            E(f"{s['id']}: estado inválido {s['estado']!r}")
        for d in s["depende_de"]:
            if d not in sid:
                E(f"{s['id']}: dependencia inexistente {d}")
        for r in s["requisitos"]:
            if r not in {x['id'] for x in reqs}:
                E(f"{s['id']}: requisito inexistente {r}")
        if s["estado"] == "verificado":
            if not s.get("evidencia"):
                E(f"{s['id']}: verificado sin evidencia")
            for ev in s.get("evidencia", []):
                if not os.path.exists(os.path.join(root, ev)):
                    E(f"{s['id']}: evidencia inexistente {ev}")
            if not s["fase"] == "LAB00":
                E(f"{s['id']}: solo LAB00 puede estar verificada en esta ejecución")
        if s["id"] != "LAB00.0" and not s["estado"] == "verificado" and s["fase"] == "LAB00" and st.get("lab00_cerrado"):
            E(f"{s['id']}: LAB00 cerrado pero subfase no verificada")

    # ciclos
    color: dict = {}
    def dfs(n, stack):
        if color.get(n) == 2:
            return
        if color.get(n) == 1:
            E("dependencias cíclicas: " + " -> ".join(stack + [n]))
            return
        color[n] = 1
        for d in sid[n]["depende_de"]:
            if d in sid:
                dfs(d, stack + [n])
        color[n] = 2
    for n in sid:
        dfs(n, [])

    # requisitos
    for r in reqs:
        used = [s["id"] for s in subs if r["id"] in s["requisitos"]]
        if not used:
            E(f"{r['id']}: ninguna subfase lo cubre")
        if not r.get("pruebas"):
            E(f"{r['id']}: sin pruebas")
        if not r.get("metricas"):
            E(f"{r['id']}: sin métricas")
        for p in r.get("pruebas", []):
            if p.get("estado") == "ejecutada" and not os.path.exists(os.path.join(root, p["ruta"])):
                E(f"{r['id']}: prueba ejecutada inexistente {p['ruta']}")

    # fichas
    ficha_text: dict = {}
    heads: set = set()
    for f in fases:
        path = os.path.join(base, f["ficha"])
        if not os.path.exists(path):
            E(f"fase {f['id']}: falta ficha {f['ficha']}")
            continue
        txt = open(path, encoding="utf-8").read()
        if "## Reversión y reanudación (fase)" not in txt:
            E(f"{f['ficha']}: falta sección 'Reversión y reanudación (fase)'")
        parts = re.split(r"(?m)^### ", txt)[1:]
        for p in parts:
            hid = p.split(" ", 1)[0]
            heads.add(hid)
            ficha_text[hid] = p
    for s in subs:
        if s["id"] not in ficha_text:
            E(f"{s['id']}: subfase prometida sin ficha")
            continue
        body = ficha_text[s["id"]]
        for c in CAMPOS:
            if not re.search(r"\*\*" + re.escape(c) + r"[.:]?\*\*", body):
                E(f"{s['id']}: ficha sin campo '{c}'")
    for h in heads - set(sid):
        E(f"ficha huérfana sin subfase: {h}")

    # plantillas repetidas: comparar campos libres entre subfases
    def field(body, name):
        m = re.search(r"\*\*" + re.escape(name) + r"[.:]?\*\*(.*?)(?=\n\*\*|\Z)", body, re.S)
        return tokens(m.group(1)) if m else set()
    keys = list(ficha_text)
    for fld in ("Finalidad", "Alcance", "Pruebas", "Implementación"):
        toks = {k: field(ficha_text[k], fld) for k in keys}
        for i, x in enumerate(keys):
            for y in keys[i + 1:]:
                A, B = toks[x], toks[y]
                if len(A) > 12 and len(B) > 12 and len(A & B) / len(A | B) > 0.7:
                    E(f"fichas casi idénticas en '{fld}': {x} ~ {y}")

    # enlaces internos
    anchors: dict = {}
    mds = []
    for dp, _, names in os.walk(base):
        for n in names:
            if n.endswith(".md"):
                mds.append(os.path.join(dp, n))
    for p in mds:
        _t = open(p, encoding="utf-8").read()
        anchors[p] = {slug(m.group(1)) for m in re.finditer(r"(?m)^#{1,6}\s+(.+)$", _t)}
        anchors[p] |= set(re.findall(r'<a id="([^"]+)"></a>', _t))
    extra = [os.path.join(root, "README.md"), os.path.join(root, "docs", "specs", "01-requisitos.md")]
    for p in mds + [e for e in extra if os.path.exists(e)]:
        txt = re.sub(r"```.*?```", "", open(p, encoding="utf-8").read(), flags=re.S)
        for m in re.finditer(r"\[[^\]]*\]\(([^)\s]+)\)", txt):
            link = m.group(1)
            if re.match(r"[a-z]+://", link) or link.startswith("mailto:"):
                continue
            path, _, frag = link.partition("#")
            tgt = os.path.normpath(os.path.join(os.path.dirname(p), path)) if path else p
            if path and not os.path.exists(tgt):
                E(f"{os.path.relpath(p, root)}: enlace roto {link}")
            elif frag and tgt.endswith(".md") and tgt in anchors and frag not in anchors[tgt]:
                E(f"{os.path.relpath(p, root)}: ancla inexistente {link}")

    nxt = st.get("siguiente", {})
    if nxt.get("iniciada") is not False:
        E("siguiente.iniciada debe ser false")
    if nxt.get("subfase") not in sid:
        E("siguiente.subfase inexistente")
    print(json.dumps({"ok": not errs, "errors": errs, "phases": len(fases), "subphases": len(subs),
                      "requirements": len(reqs), "fichas": len(ficha_text)}, ensure_ascii=False))
    return 0 if not errs else 1


if __name__ == "__main__":
    sys.exit(main())
