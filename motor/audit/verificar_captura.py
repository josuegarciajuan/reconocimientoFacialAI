"""Tablero de verificación de captura (solo lectura).

Uso:
    python -m motor.audit.verificar_captura [--ruta R] [--json]
        [--personas-esperadas 9] [--referencia 2026-12-21]

Responde de un vistazo:
  1. ¿Está desplegado? (git local/origin, unidades, flags efectivos del proceso)
  2. ¿Está estable? (servicios, reinicios, SEGV, health, governor)
  3. ¿Se captura? (caras detectadas, resultados, personas con estancia hoy
     frente a la referencia y a las personas esperadas)
  4. ¿Se pierden caras? (outcome_gap, lock_timeout)
No escribe nada en el motor ni en la base de datos.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time

PROYECTO_DEF = "/root/reconocimientoFacial"
UNIDADES = ("rf-stream", "rf-stream-viavalentia", "rf-clasificador",
            "rf-photo", "rf-live")
EXPECTED = {
    "RF_AE": False, "RF_AE_ENABLED": False, "RF_RESCUE": False,
    "RF_RESCUE_FUSION": False, "RF_F4_RETRO_BUFFER": False,
    "RF_MULTISCALE_DETECT": False, "RF_HQ_HISTORY": True,
}


def _run(cmd, *, cwd=None, env=None, timeout=30):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           cwd=cwd, env=env)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception as exc:  # noqa: BLE001
        return 1, "", f"{type(exc).__name__}: {exc}"


def _env_file(ruta):
    out = {}
    try:
        with open(os.path.join(ruta, ".env"), encoding="utf-8") as fh:
            for line in fh:
                m = re.match(r"^\s*([A-Za-z_0-9]+)=(.*)$", line.strip())
                if m:
                    out[m.group(1)] = m.group(2).strip().strip('"')
    except OSError:
        pass
    return out


def _flag_bool(ef, key):
    if not isinstance(ef, dict):
        return None
    v = ef.get(key)
    if v is None and isinstance(ef.get("rescue"), dict):
        v = ef["rescue"].get(key)
    if isinstance(v, dict):
        v = v.get("value")
    if isinstance(v, bool):
        return v
    if v is None:
        return None
    return str(v).strip().lower() in ("1", "true", "yes", "on", "si", "sí")


def _mysql_tables(env_file, sql):
    user = env_file.get("RF_DB_USER", "root")
    pwd = env_file.get("RF_DB_PASS", "")
    db = env_file.get("RF_DB_NAME", "reconocimientofacial")
    host = env_file.get("RF_DB_HOST", "localhost")
    env = dict(os.environ)
    env["MYSQL_PWD"] = pwd
    r = subprocess.run(
        ["mysql", "-h", host, "-u", user, db, "-N", "-B"],
        input=sql, capture_output=True, text=True, env=env, timeout=30)
    if r.returncode != 0:
        return None, (r.stderr or "").strip()
    rows = []
    for line in (r.stdout or "").splitlines():
        rows.append(line.split("\t"))
    return rows, ""


def _status_file(ruta, name):
    p = os.path.join(ruta, "motor", "logs", name)
    try:
        with open(p, encoding="utf-8") as fh:
            d = json.load(fh)
        d["_age_s"] = round(time.time() - float(d.get("ts") or 0), 1)
        return d
    except (OSError, ValueError):
        return None


def build_report(ruta, personas_esperadas=9, referencia="2026-12-21"):
    rep = {"ts": time.time(), "ruta": ruta, "checks": {}}

    # 1. Despliegue
    rc, head, _ = _run(["git", "-C", ruta, "rev-parse", "--short", "HEAD"])
    rc2, origin, _ = _run(["git", "-C", ruta, "rev-parse", "--short",
                           "origin/main"])
    rc3, dirty, _ = _run(["git", "-C", ruta, "status", "--short", "-uno"])
    dirty_n = len([l for l in dirty.splitlines() if l.strip()])
    rep["despliegue"] = {"head": head, "origin_main": origin,
                         "tracked_modificados": dirty_n}
    rep["checks"]["despliegue"] = ("ok", head == origin and head != "")
    servicios = {}
    for u in UNIDADES:
        _, act, _ = _run(["systemctl", "is-active", u])
        _, rest, _ = _run(["systemctl", "show", u, "-p", "NRestarts",
                           "--value"])
        servicios[u] = {"activo": act == "active",
                         "reinicios": int(rest) if rest.isdigit() else None}
    rep["servicios"] = servicios
    flags = {}
    for name in ("stream_status.json", "stream_status_viavalentia.json"):
        st = _status_file(ruta, name)
        if not st:
            continue
        ef = st.get("effective_flags") or {}
        eff = {k: _flag_bool(ef, k) for k in EXPECTED}
        flags[name] = eff
    rep["flags"] = flags
    flags_ok = all(
        all(v == EXPECTED[k] for k, v in eff.items())
        for eff in flags.values()) if flags else False
    rep["checks"]["flags"] = ("ok", flags_ok)

    # 2. Estabilidad
    _, segv, _ = _run(["bash", "-lc",
                       "journalctl -u rf-stream -u rf-stream-viavalentia "
                       "--since '-1 hour' --no-pager 2>/dev/null "
                       "| grep -c 'status=11/SEGV' || true"])
    n_segv = int(segv) if segv.isdigit() else None
    rep["segv_ultima_hora"] = n_segv
    stalls = 0
    logdir = os.path.join(ruta, "motor", "logs")
    try:
        limit = time.time() - 86400
        for fn in os.listdir(logdir):
            if fn.startswith("stall_dump_") and os.path.getmtime(
                    os.path.join(logdir, fn)) >= limit:
                stalls += 1
    except OSError:
        pass
    rep["stall_dumps_24h"] = stalls
    estados = {}
    for name in ("stream_status.json", "stream_status_viavalentia.json"):
        st = _status_file(ruta, name)
        if not st:
            continue
        inf = st.get("inference") or {}
        w = inf.get("workers") or {}
        gov = (st.get("resources") or {}).get("governor") or {}
        cams = st.get("cameras") or []
        sin_frames = sum(
            1 for c in cams
            if (c.get("frame_age_s") is not None
                and float(c.get("frame_age_s") or 0) > 5.0))
        estados[name] = {
            "health": (st.get("health") or {}).get("state"),
            "health_reasons": (st.get("health") or {}).get("reasons"),
            "governor": gov.get("estado_efectivo"),
            "status_age_s": st.get("_age_s"),
            "faces": inf.get("faces"), "matches": inf.get("matches"),
            "provisional": inf.get("provisional"),
            "deferred": inf.get("deferred"),
            "discarded": inf.get("discarded"),
            "outcome_gap": inf.get("outcome_gap"),
            "admission": inf.get("admission_reasons") or {},
            "discard": (inf.get("identity") or {}).get("discard_reasons") or {},
            "defer": (inf.get("identity") or {}).get("defer_reasons") or {},
            "worker_loops": w.get("loops"),
            "heartbeat_age_s": w.get("heartbeat_age_s"),
            "cameras_sin_frames": sin_frames,
        }
    rep["estado"] = estados
    est_ok = bool(estados) and all(
        e.get("health") == "ok" for e in estados.values())
    rep["checks"]["estabilidad"] = ("ok", est_ok)

    # 3 y 4. Captura y pérdidas (BD + estado)
    env_file = _env_file(ruta)
    hoy_rows = None
    err = ""
    sql = (
        "SELECT estado, COUNT(*) FROM avistamientos "
        "WHERE local_id=1 AND ts_ini BETWEEN DATE_SUB(NOW(), INTERVAL 1 HOUR)"
        " AND NOW() GROUP BY estado;"
        "SELECT COUNT(DISTINCT persona_id), COUNT(*) FROM estancias "
        "WHERE camara_id BETWEEN 14 AND 24 "
        "AND fecha_ini BETWEEN CURDATE() AND NOW();"
        f"SELECT COUNT(DISTINCT persona_id), COUNT(*) FROM estancias "
        f"WHERE camara_id BETWEEN 14 AND 24 "
        f"AND fecha_ini BETWEEN '{referencia} 00:00:00' "
        f"AND '{referencia} 23:59:59';"
        f"SELECT COUNT(DISTINCT persona_id), COUNT(*) FROM estancias "
        f"WHERE camara_id BETWEEN 14 AND 24 "
        f"AND fecha_ini BETWEEN '{referencia} 00:00:00' "
        f"AND CONCAT('{referencia} ', HOUR(NOW()), ':59:59');"
    )
    rows, err = _mysql_tables(env_file, sql)
    if rows is not None:
        # mysql -N -B imprime todas las sentencias seguidas; reconstruimos
        # por rangos conocidos (1 + 1 + 1 + 1 filas).
        idx = 0
        ult_hora = {}
        if idx < len(rows) and len(rows[idx]) >= 2:
            ult_hora[rows[idx][0]] = int(rows[idx][1])
        rep["ultima_hora_oficina"] = ult_hora
        idx = len(rows) - 3
        try:
            hoy_p, hoy_e = int(rows[idx][0]), int(rows[idx][1])
            ref_p, ref_e = int(rows[idx + 1][0]), int(rows[idx + 1][1])
            refm_p, refm_e = int(rows[idx + 2][0]), int(rows[idx + 2][1])
        except (IndexError, ValueError):
            hoy_p = hoy_e = ref_p = ref_e = refm_p = refm_e = 0
        rep["captura"] = {
            "oficina_personas_hoy": hoy_p, "oficina_estancias_hoy": hoy_e,
            "personas_esperadas": int(personas_esperadas),
            "referencia": referencia,
            "referencia_personas_dia": ref_p,
            "referencia_personas_misma_hora": refm_p,
            "referencia_estancias_dia": ref_e,
        }
        ratio = (hoy_p / personas_esperadas) if personas_esperadas else 0.0
        rep["checks"]["captura"] = (
            "ok" if ratio >= 0.7 else "parcial" if ratio >= 0.3 else "bajo",
            ratio >= 0.7)
    else:
        rep["checks"]["captura"] = ("error", False)
        rep["db_error"] = err

    gaps = [e.get("outcome_gap") for e in estados.values()
            if e.get("outcome_gap") is not None]
    lock_to = sum(
        int((e.get("admission") or {}).get("lock_timeout", 0) or 0)
        for e in estados.values())
    rep["perdidas"] = {
        "outcome_gap": gaps,
        "lock_timeout": lock_to,
        "segv_1h": n_segv,
    }
    rep["checks"]["sin_perdidas"] = (
        "ok", (not gaps or all(g == 0 for g in gaps)) and lock_to == 0)
    rep["ok"] = all(c[1] for c in rep["checks"].values())
    return rep


def _print_human(rep):
    def mark(ok):
        return "OK " if ok else "!! "
    c = rep["checks"]
    print(f"Verificación de captura  {time.strftime('%Y-%m-%d %H:%M:%S')}")
    d = rep["despliegue"]
    print(f"[{mark(c['despliegue'][1])}] Despliegue: HEAD={d['head']} "
          f"origin/main={d['origin_main']} tracked_mod={d['tracked_modificados']}")
    for u, s in rep["servicios"].items():
        print(f"   {u}: {'active' if s['activo'] else 'INACTIVO'} "
              f"reinicios={s['reinicios']}")
    print(f"[{mark(c['flags'][1])}] Flags efectivos:")
    for f, eff in rep["flags"].items():
        print(f"   {f}: {eff}")
    print(f"[{mark(c['estabilidad'][1])}] Estabilidad: SEGV/1h="
          f"{rep.get('segv_ultima_hora')} stalls/24h={rep.get('stall_dumps_24h')}")
    for f, e in rep["estado"].items():
        print(f"   {f}: health={e['health']} gov={e['governor']} "
              f"age={e['status_age_s']}s heart={e['heartbeat_age_s']}s "
              f"camas_sin_frames={e['cameras_sin_frames']}")
        print(f"      faces={e['faces']} match={e['matches']} "
              f"prov={e['provisional']} defer={e['deferred']} "
              f"disc={e['discarded']} gap={e['outcome_gap']} "
              f"adm={e['admission']}")
        print(f"      discard={e['discard']} defer={e['defer']}")
    cap = rep.get("captura")
    if cap:
        print(f"[{c['captura'][0].upper()}] Captura oficina: "
              f"{cap['oficina_personas_hoy']} personas / "
              f"{cap['oficina_estancias_hoy']} estancias hoy "
              f"(esperadas {cap['personas_esperadas']}); "
              f"referencia {cap['referencia']}: "
              f"{cap['referencia_personas_misma_hora']} a esta hora, "
              f"{cap['referencia_personas_dia']} en el día")
    if rep.get("ultima_hora_oficina"):
        print(f"   avistamientos última hora (oficina): "
              f"{rep['ultima_hora_oficina']}")
    p = rep["perdidas"]
    print(f"[{mark(c['sin_perdidas'][1])}] Pérdidas: outcome_gap={p['outcome_gap']} "
          f"lock_timeout={p['lock_timeout']} segv_1h={p['segv_1h']}")
    print(f"RESULTADO: {'TODO OK' if rep['ok'] else 'HAY PUNTOS EN ROJO'}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ruta", default=PROYECTO_DEF)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--personas-esperadas", type=int, default=9)
    ap.add_argument("--referencia", default="2026-12-21")
    args = ap.parse_args(argv)
    rep = build_report(args.ruta, args.personas_esperadas, args.referencia)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        _print_human(rep)
    return 0 if rep.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
