"""El comprobador del plan debe detectar los defectos que promete detectar (en una copia temporal)."""
import json
import os
import shutil
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
TOOL = os.path.join(HERE, "..", "tools", "check_plan.py")


@pytest.fixture()
def sandbox(tmp_path):
    dst = tmp_path / "docs" / "josvision"
    shutil.copytree(os.path.join(ROOT, "docs", "josvision"), dst)
    os.makedirs(dst / "evidencia", exist_ok=True)
    if not (dst / "evidencia" / "lab00-resumen.json").exists():
        (dst / "evidencia" / "lab00-resumen.json").write_text("{}")
    os.symlink(os.path.join(ROOT, "docs", "adr"), tmp_path / "docs" / "adr")
    for d in ("labs", "packages"):
        os.symlink(os.path.join(ROOT, d), tmp_path / d)
    return tmp_path


def run(root):
    p = subprocess.run([sys.executable, TOOL, "--root", str(root)], capture_output=True, text=True)
    return p.returncode, json.loads(p.stdout)


def mutate(root, fn):
    path = root / "docs" / "josvision" / "estado.json"
    d = json.loads(path.read_text())
    fn(d)
    path.write_text(json.dumps(d))


def test_baseline_is_clean(sandbox):
    code, out = run(sandbox)
    assert code == 0 and out["ok"], out["errors"]
    # inventario canónico vigente: 15 fases LAB/VAL + fase RT (RT-00..RT-12) = 16/69
    assert (out["phases"], out["subphases"], out["fichas"]) == (16, 69, 69)


@pytest.mark.parametrize("name,fn,needle", [
    ("id duplicado", lambda d: d["subfases"].append(dict(d["subfases"][0])), "duplicado"),
    ("dependencia inexistente", lambda d: d["subfases"][3]["depende_de"].append("NOPE.9"), "dependencia inexistente"),
    ("ciclo", lambda d: d["subfases"][0]["depende_de"].append("LAB00.7"), "cíclicas"),
    ("superada sin evidencia", lambda d: next(s for s in d["subfases"] if s["id"] == "LAB02.1").update(estado="verificado", evidencia=[]), "verificado sin evidencia"),
    ("requisito sin prueba", lambda d: d["requisitos"][0].update(pruebas=[]), "sin pruebas"),
    ("requisito sin subfase", lambda d: [s.update(requisitos=[r for r in s["requisitos"] if r != "JV-09"]) for s in d["subfases"]], "ninguna subfase"),
    ("siguiente iniciada", lambda d: d["siguiente"].update(iniciada=True), "siguiente.iniciada"),
])
def test_state_defects_detected(sandbox, name, fn, needle):
    mutate(sandbox, fn)
    code, out = run(sandbox)
    assert code == 1 and any(needle in e for e in out["errors"]), (name, out["errors"])


def test_missing_ficha_broken_link_and_template_detected(sandbox):
    f = sandbox / "docs" / "josvision" / "fases" / "LAB02.md"
    t = f.read_text()
    f.write_text(t.replace("### LAB02.4 · Medición física", "### LAB02.4X · Medición física"))
    code, out = run(sandbox)
    assert any("LAB02.4: subfase prometida sin ficha" in e for e in out["errors"])
    f.write_text(t + "\n[roto](no-existe.md)\n")
    code, out = run(sandbox)
    assert any("enlace roto no-existe.md" in e for e in out["errors"])
    # plantilla repetida con otros nombres
    g = sandbox / "docs" / "josvision" / "fases" / "LAB03.md"
    txt = g.read_text()
    a = txt.index("**Alcance.**", txt.index("### LAB03.1")); b = txt.index("\n", a)
    alc = txt[a:b]
    c = txt.index("**Alcance.**", txt.index("### LAB03.2")); d = txt.index("\n", c)
    g.write_text(txt[:c] + alc + txt[d:])
    f.write_text(t)
    code, out = run(sandbox)
    assert any("casi idénticas" in e and "Alcance" in e for e in out["errors"])
