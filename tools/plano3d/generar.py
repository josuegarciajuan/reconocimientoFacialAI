#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generador del plano 3D de un local (Fase 2026-12-07).

Entrada:
  * texto libre escrito por el usuario explicando el croquis,
  * la imagen del plano/croquis activo,
  * el inventario de cámaras (id de BD, nombre, posición en px del plano),
  * (opcional) el snapshot JPEG de cada cámara.

Salida:
  * `plano3d_<local>.json` con la maqueta en METROS que consume el visor,
  * `plano3d_<local>.estado.json` con el progreso (lo lee la pestaña Plano).

El trabajo se hace en dos pasos con el VLM local (Ollama):
  1. descripción del croquis y de lo que ve cada cámara (qwen2.5vl);
  2. maqueta JSON estricta a partir de esas descripciones + el texto del usuario
     (modelo de texto, por defecto qwen3.5).

Se lanza en segundo plano desde el panel; nunca bloquea la petición web.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import sys
import time
import traceback
from typing import Any, Dict, List, Optional

import requests

try:
    from PIL import Image
except Exception:  # pragma: no cover
    Image = None  # type: ignore

DEF_BASE = os.environ.get("RF_VLM_BASE_URL", "http://localhost:11434")
DEF_VLM = os.environ.get("RF_VLM_MODEL", "qwen2.5vl:3b")
DEF_TXT = os.environ.get("RF_PLANO3D_MODEL", "qwen3.5:9b")

IMG_MAX = int(os.environ.get("RF_PLANO3D_IMG_MAX", "1024"))
SNAP_MAX = int(os.environ.get("RF_PLANO3D_SNAP_MAX", "640"))
VLM_TIMEOUT = int(os.environ.get("RF_PLANO3D_VLM_TIMEOUT", "900"))
TXT_TIMEOUT = int(os.environ.get("RF_PLANO3D_TXT_TIMEOUT", "2400"))
# Ollama tiende a elegir 1-2 hilos en máquinas virtuales y se queda en ~0,1 tok/s.
# Forzar los hilos del host multiplica el rendimiento (medido: x20).
HILOS = int(os.environ.get("RF_PLANO3D_THREADS", str(min(8, os.cpu_count() or 4))))


# ---------------------------------------------------------------------------
# estado
# ---------------------------------------------------------------------------
class Estado:
    def __init__(self, path: Optional[str], pid: int):
        self.path = path
        self.data: Dict[str, Any] = {
            "estado": "generando",
            "paso": "inicio",
            "progreso": 0,
            "mensaje": "",
            "pid": pid,
            "inicio": int(time.time()),
            "fin": 0,
        }
        self.escribir()

    def escribir(self) -> None:
        if not self.path:
            return
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, ensure_ascii=False)
            os.replace(tmp, self.path)
        except Exception:
            pass

    def paso(self, nombre: str, progreso: int, mensaje: str = "") -> None:
        self.data["paso"] = nombre
        self.data["progreso"] = int(progreso)
        if mensaje:
            self.data["mensaje"] = mensaje
        self.escribir()

    def fin(self, estado: str, mensaje: str = "") -> None:
        self.data["estado"] = estado
        self.data["progreso"] = 100 if estado == "listo" else self.data.get("progreso", 0)
        self.data["mensaje"] = mensaje
        self.data["fin"] = int(time.time())
        self.escribir()


# ---------------------------------------------------------------------------
# imágenes
# ---------------------------------------------------------------------------
def _b64(path: str, max_side: int) -> str:
    """Base64 de la imagen, redimensionada para no disparar los tokens del VLM."""
    raw = open(path, "rb").read()
    if Image is None:
        return base64.b64encode(raw).decode()
    try:
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        im.thumbnail((max_side, max_side), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=82, optimize=True)
        return base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return base64.b64encode(raw).decode()


def _dim(path: str) -> tuple:
    if Image is None:
        return (0, 0)
    try:
        with Image.open(path) as im:
            return im.size
    except Exception:
        return (0, 0)


# ---------------------------------------------------------------------------
# ollama
# ---------------------------------------------------------------------------
def chat(base: str, model: str, prompt: str, images: Optional[List[str]],
         timeout: int, json_mode: bool = False, num_predict: int = 900,
         temperature: float = 0.0, num_ctx: int = 8192,
         provider: str = "ollama", key: str = "", base_openai: str = "") -> str:
    if provider == "openai":
        return chat_openai(base_openai or "https://api.openai.com/v1", key, model,
                           prompt, images, timeout, json_mode, num_predict, temperature)
    payload: Dict[str, Any] = {
        "model": model,
        "stream": False,
        "options": {"temperature": temperature, "num_predict": num_predict,
                    "num_ctx": num_ctx, "num_thread": HILOS},
        "messages": [{"role": "user", "content": prompt}],
    }
    if images:
        payload["messages"][0]["images"] = images
    if json_mode:
        payload["format"] = "json"
    r = requests.post(base.rstrip("/") + "/api/chat", json=payload, timeout=timeout)
    r.raise_for_status()
    return (r.json().get("message") or {}).get("content", "") or ""



def _leer_env(ruta: str) -> Dict[str, str]:
    datos: Dict[str, str] = {}
    try:
        for linea in open(ruta, encoding="utf-8", errors="ignore"):
            linea = linea.strip()
            if not linea or linea.startswith("#") or "=" not in linea:
                continue
            k, v = linea.split("=", 1)
            datos[k.strip()] = v.strip().strip('"').strip("'")
    except Exception:
        pass
    return datos


def _env_proyecto() -> Dict[str, str]:
    base = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    return _leer_env(os.path.join(base, ".env"))


def chat_openai(base: str, key: str, model: str, prompt: str,
                images: Optional[List[str]], timeout: int, json_mode: bool,
                num_predict: int, temperature: float = 0.0) -> str:
    """Endpoint compatible con OpenAI (api.openai.com o cualquier pasarela)."""
    contenido: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
    for b64 in (images or []):
        contenido.append({"type": "image_url",
                          "image_url": {"url": "data:image/jpeg;base64," + b64}})
    payload: Dict[str, Any] = {
        "model": model,
        "temperature": temperature,
        "max_tokens": num_predict,
        "messages": [{"role": "user", "content": contenido}],
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    r = requests.post(base.rstrip("/") + "/chat/completions",
                      headers={"Authorization": "Bearer " + key},
                      json=payload, timeout=timeout)
    r.raise_for_status()
    d = r.json()
    return (d.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""

def _json_de(texto: str) -> Optional[dict]:
    """Extrae el primer objeto JSON de una respuesta (a veces viene con texto)."""
    texto = (texto or "").strip()
    if not texto:
        return None
    try:
        d = json.loads(texto)
        return d if isinstance(d, dict) else None
    except Exception:
        pass
    # Bloque ```json ... ```
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", texto, re.S)
    if m:
        try:
            return json.loads(m.group(1))
        except Exception:
            pass
    # Primer objeto balanceado.
    ini = texto.find("{")
    if ini < 0:
        return None
    prof = 0
    for i in range(ini, len(texto)):
        if texto[i] == "{":
            prof += 1
        elif texto[i] == "}":
            prof -= 1
            if prof == 0:
                try:
                    return json.loads(texto[ini:i + 1])
                except Exception:
                    return None
    return None


# ---------------------------------------------------------------------------
# prompts
# ---------------------------------------------------------------------------
PROMPT_CROQUIS = """Eres un arquitecto tecnico. Analiza el croquis de oficina de la imagen
(foto de papel cuadriculado, hecho a mano) y describelo con precision para
poder reconstruirlo en 3D. Responde en espanol, en texto plano, sin listas
enormes. Incluye:
1. Forma general del local y proporciones (ancho x fondo aproximados).
2. Cada sala con su codigo y su posicion (arriba-izquierda, etc.).
3. Donde estan las mesas y cuantas sillas tiene cada una.
4. Armarios, fotocopiadora, mostrador, cafetera, estanterias.
5. Escaleras: forma, orientacion y si conectan con una planta inferior.
6. Banos, puertas y la entrada principal.
7. Cada triangulo rosa con su numero y hacia donde apunta la parte ancha.
Se maximo 350 palabras."""

PROMPT_VISTA = """Describe en una sola frase (maximo 25 palabras, espanol) que zona
de una oficina se ve en esta imagen de camara de vigilancia: muebles, puerta,
pasillo, escalera, sala... No describas personas ni datos personales."""

PROMPT_MAQUETA = """Eres un delineante. A partir de las descripciones de un croquis de
oficina y de lo que ve cada camara, escribe la maqueta 3D del local en JSON.

Devuelve SOLO JSON con esta forma exacta (metros, numeros, sin comentarios):
{{
  "nombre": "texto",
  "plantas": [
    {{
      "id": 0,
      "nombre": "texto",
      "cota": 0,
      "alto": 2.7,
      "contorno": [[0,0],[20,0],[20,14],[0,14]],
      "huecos": [[[12,4],[14,4],[14,9],[12,9]]],
      "salas": [{{"codigo":"SA","nombre":"Archivo","contorno":[[0,0],[4,0],[4,4],[0,4]]}}],
      "muros": [{{"x1":0,"z1":0,"x2":20,"z2":0,"alto":2.7,"grosor":0.14}}],
      "puertas": [{{"x":10,"z":0,"ancho":0.9,"eje":"x"}}],
      "escaleras": [{{"x0":12,"z0":4,"x1":14,"z1":9,"cota_ini":0,"cota_fin":2.7,"peldaños":14,"sube":"n"}}],
      "mobiliario": [
        {{"tipo":"mesa","x":6,"z":8,"w":1.6,"d":0.8,"alto":0.74,"giro":0,
          "sillas":[{{"x":6,"z":7.2,"giro":0}},{{"x":6,"z":8.8,"giro":180}}]}},
        {{"tipo":"armario","x":0.4,"z":5,"w":0.6,"d":2.0,"alto":2.0,"giro":0}},
        {{"tipo":"fotocopiadora","x":15,"z":1,"w":0.8,"d":0.7,"alto":1.1,"giro":0}},
        {{"tipo":"mostrador","x":14,"z":5,"w":2.4,"d":0.8,"alto":1.05,"giro":0}},
        {{"tipo":"cafetera","x":17,"z":10,"w":0.5,"d":0.5,"alto":1.4,"giro":0}}
      ],
      "camaras": [
        {{"id":20,"num":1,"nombre":"Archivo","x":2,"z":0.3,"alto":2.4,"rumbo":135,"fov":68,"alcance":8}}
      ]
    }}
  ]
}}

Reglas:
- Coordenadas: x crece hacia la derecha y z hacia abajo, igual que en el croquis.
- rumbo de cada camara en grados: 0 = +x (derecha), 90 = +z (abajo), 180 = -x, 270 = -z.
- "huecos": poligonos SIN forjado (hueco de escalera, patios o zonas que no existen).
- En "escaleras", "sube" es la direccion de subida: n (hacia menos z), s, e u o.
  Los peldaños son rectos y paralelos a los lados del rectangulo.
- Las coordenadas de las "sillas" son ABSOLUTAS (las mismas unidades que su mesa).
- Los tabiques interiores suelen ser de 1.5 m de alto; las fachadas de 2.7 m.
- Los ids de camara son OBLIGATORIOS y deben ser exactamente los de la lista dada.
- Todas las salas del croquis deben aparecer; los muros deben cerrar el local.
- Si el croquis tiene dos plantas (una zona marcada aparte que se ve desde una
  camara), crea dos entradas en "plantas" con cotas 0 y 2.7 y su escalera.
- Usa medidas realistas de oficina (mesa 1.6x0.8, puerta 0.9, techo 2.7).
- SÉ COMPACTO: el JSON completo debe caber en ~2000 tokens. Resume el mobiliario
  (una entrada por tipo de zona, no una por silla) y no dupliques muros.

TEXTO DEL USUARIO:
---
{texto}
---

DESCRIPCION DEL CROQUIS (vision):
---
{croquis}
---

CAMARAS (id de base de datos | numero en el croquis | nombre | posicion px en el plano | lo que ve):
{camaras}
"""



def _num(v, d=0.0):
    try:
        return float(v)
    except Exception:
        return float(d)


def _punto(p):
    if not isinstance(p, (list, tuple)) or len(p) < 2:
        return None
    return [round(_num(p[0]), 3), round(_num(p[1]), 3)]


def sanear_maqueta(maq: dict) -> dict:
    """Deja la maqueta en la forma mínima que acepta plano3d_validar() de PHP.

    Un LLM puede olvidar el contorno del forjado o devolver listas como null;
    aquí se completan con lo que haya (cajas envolventes) para no perder el
    trabajo de varios minutos.
    """
    plantas = [p for p in (maq.get("plantas") or []) if isinstance(p, dict)]
    for i, pl in enumerate(plantas):
        pl["id"] = int(_num(pl.get("id"), i))
        pl["nombre"] = str(pl.get("nombre") or ("Planta %d" % pl["id"]))
        pl["cota"] = round(_num(pl.get("cota"), 0.0), 3)
        pl["alto"] = round(min(12.0, max(1.8, _num(pl.get("alto"), 2.7))), 3)
        for k in ("salas", "muros", "puertas", "escaleras", "mobiliario", "camaras"):
            if not isinstance(pl.get(k), list):
                pl[k] = []
        pl["salas"] = [s for s in pl["salas"] if isinstance(s, dict)]
        pl["muros"] = [m for m in pl["muros"] if isinstance(m, dict)]
        pl["mobiliario"] = [m for m in pl["mobiliario"] if isinstance(m, dict)]
        pl["camaras"] = [c for c in pl["camaras"] if isinstance(c, dict)]

        contorno = []
        for p in (pl.get("contorno") or []):
            pt = _punto(p)
            if pt:
                contorno.append(pt)
        if len(contorno) < 3:
            xs, zs = [], []
            for s in pl["salas"]:
                for p in (s.get("contorno") or []):
                    pt = _punto(p)
                    if pt:
                        xs.append(pt[0]); zs.append(pt[1])
            for m in pl["muros"]:
                xs += [_num(m.get("x1")), _num(m.get("x2"))]
                zs += [_num(m.get("z1")), _num(m.get("z2"))]
            if xs and zs:
                contorno = [[min(xs), min(zs)], [max(xs), min(zs)],
                            [max(xs), max(zs)], [min(xs), max(zs)]]
            else:
                contorno = [[0, 0], [20, 0], [20, 14], [0, 14]]
        pl["contorno"] = contorno
    maq["plantas"] = plantas
    return maq


# ---------------------------------------------------------------------------
# principal
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--local", type=int, required=True)
    ap.add_argument("--texto-file", required=True)
    ap.add_argument("--plano-file", required=True)
    ap.add_argument("--camaras-json", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--estado-file", default="")
    ap.add_argument("--snapshots-dir", default="")
    ap.add_argument("--base", default=DEF_BASE)
    ap.add_argument("--vlm", default=DEF_VLM)
    ap.add_argument("--texto-model", default=DEF_TXT)
    ap.add_argument("--provider", default="auto", choices=["auto", "ollama", "openai"])
    ap.add_argument("--base-openai", default="")
    ap.add_argument("--sin-vlm", action="store_true")
    ap.add_argument("--sin-snapshots", action="store_true")
    args = ap.parse_args()

    est = Estado(args.estado_file or None, os.getpid())

    # Proveedor: si hay clave de OpenAI válida en .env se usa esa vía (mucho más
    # rápida); si no, el VLM local de Ollama.
    env = _env_proyecto()
    clave = env.get("RF_LLM_API_KEY", "").strip()
    modelo_llm = env.get("RF_LLM_MODEL", "").strip()
    provider = args.provider
    if provider == "auto":
        provider = "openai" if clave else "ollama"
    if provider == "openai":
        args.texto_model = modelo_llm or args.texto_model
        if not args.texto_model.startswith("gpt"):
            args.vlm = args.vlm  # el modelo de visión lo decide el mismo proveedor
    base_openai = args.base_openai or env.get("RF_LLM_BASE_URL", "") or "https://api.openai.com/v1"

    estado_prov = {"provider": provider}

    def _chat(model: str, prompt: str, images=(), timeout=600, json_mode=False,
              num_predict=900, num_ctx=8192) -> str:
        if estado_prov["provider"] == "openai":
            vlm = env.get("RF_LLM_VLM_MODEL", "") or modelo_llm or "gpt-4o-mini"
            try:
                return chat("", vlm if images else model, prompt, list(images), timeout,
                            json_mode=json_mode, num_predict=num_predict,
                            provider="openai", key=clave, base_openai=base_openai)
            except requests.HTTPError as exc:
                code = getattr(exc.response, "status_code", 0)
                if code in (401, 403, 404, 429):
                    # Clave o modelo no válidos: se sigue con el VLM local.
                    estado_prov["provider"] = "ollama"
                    est.data["mensaje"] = ("Aviso: el proveedor LLM remoto rechazó la "
                                           "petición (%s); usando el VLM local." % code)
                    est.escribir()
                else:
                    raise
        return chat(args.base, model, prompt, list(images), timeout,
                    json_mode=json_mode, num_predict=num_predict, num_ctx=num_ctx)

    try:
        texto = open(args.texto_file, encoding="utf-8", errors="ignore").read().strip() \
            if os.path.isfile(args.texto_file) else ""
        cams = json.load(open(args.camaras_json, encoding="utf-8")) \
            if os.path.isfile(args.camaras_json) else []
        if not isinstance(cams, list):
            cams = []

        plano_img = _b64(args.plano_file, IMG_MAX) if os.path.isfile(args.plano_file) else ""
        ancho_px, alto_px = _dim(args.plano_file) if os.path.isfile(args.plano_file) else (0, 0)

        usar_vlm = (not args.sin_vlm) and bool(plano_img)
        desc_croquis = ""

        # Caché de la descripción del croquis: el VLM local es lento (minutos por
        # imagen), así que solo se recalcula si el plano cambia.
        desc_cache = args.out + ".desc.txt"
        plano_hash = ""
        if plano_img:
            plano_hash = hashlib.sha1(plano_img.encode("utf-8")).hexdigest()
        if plano_hash and os.path.isfile(desc_cache):
            try:
                lineas = open(desc_cache, encoding="utf-8").read().split("\n", 1)
                if lineas and lineas[0].strip() == plano_hash and len(lineas) > 1:
                    desc_croquis = lineas[1].strip()
            except Exception:
                desc_croquis = ""

        if usar_vlm and not desc_croquis:
            est.paso("croquis", 10, "Analizando el croquis con el modelo de visión…")
            try:
                desc_croquis = _chat(args.vlm, PROMPT_CROQUIS, [plano_img],
                                     timeout=VLM_TIMEOUT, num_predict=600, num_ctx=6144)
                if plano_hash and desc_croquis:
                    try:
                        with open(desc_cache, "w", encoding="utf-8") as fh:
                            fh.write(plano_hash + "\n" + desc_croquis)
                    except Exception:
                        pass
            except Exception as exc:  # pragma: no cover
                desc_croquis = ""
                est.data["mensaje"] = "Aviso: el modelo de visión falló (%s)." % exc

        # Descripción de lo que ve cada cámara (cacheada por id + mtime).
        vistas: Dict[int, str] = {}
        vistas_cache_path = args.out + ".vistas.json"
        vistas_cache: Dict[str, str] = {}
        if os.path.isfile(vistas_cache_path):
            try:
                muestra = json.load(open(vistas_cache_path, encoding="utf-8"))
                if isinstance(muestra, dict):
                    vistas_cache = {str(k): str(v) for k, v in muestra.items()}
            except Exception:
                vistas_cache = {}
        if (not args.sin_snapshots) and args.snapshots_dir and os.path.isdir(args.snapshots_dir) and usar_vlm:
            total = max(1, len(cams))
            for i, c in enumerate(cams):
                cid = int(c.get("id") or 0)
                if cid <= 0:
                    continue
                jpg = os.path.join(args.snapshots_dir, str(cid) + ".jpg")
                if not os.path.isfile(jpg) or os.path.getsize(jpg) < 1024:
                    continue
                clave = "%d:%d" % (cid, int(os.path.getmtime(jpg)))
                if clave in vistas_cache and vistas_cache[clave]:
                    vistas[cid] = vistas_cache[clave]
                    continue
                est.paso("camaras", 15 + int(30 * i / total),
                         "Leyendo la cámara %s (%d/%d)…" % (c.get("nombre") or cid, i + 1, total))
                try:
                    vistas[cid] = _chat(args.vlm, PROMPT_VISTA,
                                        [_b64(jpg, SNAP_MAX)], timeout=VLM_TIMEOUT,
                                        num_predict=70, num_ctx=4096).strip().replace("\n", " ")
                    if vistas[cid]:
                        vistas_cache[clave] = vistas[cid]
                        try:
                            json.dump(vistas_cache, open(vistas_cache_path, "w", encoding="utf-8"),
                                      ensure_ascii=False, indent=1)
                        except Exception:
                            pass
                except Exception:
                    vistas[cid] = ""

        # Inventario para el prompt.
        lineas = []
        for c in cams:
            cid = int(c.get("id") or 0)
            lineas.append("%d | %s | %s | px(%s,%s) | %s" % (
                cid,
                c.get("num") or "-",
                c.get("nombre") or "",
                c.get("x_px") if c.get("x_px") is not None else "?",
                c.get("y_px") if c.get("y_px") is not None else "?",
                (vistas.get(cid) or "sin imagen")[:160],
            ))
        prompt = PROMPT_MAQUETA.format(
            texto=texto or "(sin texto: dedúcelo solo del croquis)",
            croquis=desc_croquis or "(sin descripción de visión)",
            camaras="\n".join(lineas) or "(sin cámaras)",
        )

        est.paso("maqueta", 55, "Componiendo la maqueta 3D…")
        maqueta = None
        for intento in range(2):
            try:
                raw = _chat(args.texto_model, prompt, None,
                            timeout=TXT_TIMEOUT, json_mode=True, num_predict=2400,
                            num_ctx=8192)
                maqueta = _json_de(raw)
            except Exception as exc:
                est.data["mensaje"] = "Error del modelo de texto: %s" % exc
                maqueta = None
            if maqueta and isinstance(maqueta.get("plantas"), list) and maqueta["plantas"]:
                break
            if intento == 0:
                est.paso("maqueta", 70, "Respuesta incompleta; reintentando…")
                prompt = prompt + "\n\nDEVUELVE SOLO EL JSON. Nada de explicaciones."

        if not maqueta or not isinstance(maqueta.get("plantas"), list) or not maqueta["plantas"]:
            est.fin("error", "El modelo no devolvió una maqueta JSON válida. Prueba a detallar más el texto.")
            return 2

        # Completar metadatos y asegurar que no falta ninguna cámara.
        est.paso("normalizando", 85, "Ajustando la maqueta…")
        maqueta = sanear_maqueta(maqueta)
        if not maqueta.get("plantas"):
            est.fin("error", "La respuesta del modelo no contenía plantas utilizables.")
            return 2
        maqueta["version"] = 1
        maqueta["local_id"] = int(args.local)
        maqueta["unidades"] = "m"
        maqueta["nombre"] = str(maqueta.get("nombre") or ("Local %d" % args.local))
        maqueta["plano2d"] = {
            "archivo": os.path.basename(args.plano_file),
            "ancho": ancho_px,
            "alto": alto_px,
        }
        maqueta["fuente"] = {
            "tipo": "llm",
            "texto": texto[:4000],
            "descripcion": desc_croquis[:4000],
            "modelo": "%s:%s + %s" % (provider, args.vlm, args.texto_model),
        }
        maqueta["escala_px_m"] = float(maqueta.get("escala_px_m") or 0.0) or 0.0125

        # Cámaras: añadir las que falten en la primera planta con su px.
        planta0 = maqueta["plantas"][0]
        planta0.setdefault("camaras", [])
        presentes = {int(c.get("id") or 0) for c in planta0["camaras"] if isinstance(c, dict)}
        for c in cams:
            cid = int(c.get("id") or 0)
            if cid <= 0 or cid in presentes:
                continue
            planta0["camaras"].append({
                "id": cid,
                "num": int(c.get("num") or 0),
                "nombre": c.get("nombre") or "",
                "x": 0.0, "z": 0.0, "alto": 2.4, "rumbo": 0, "fov": 68, "alcance": 8.0,
                "plano_px": [int(c.get("x_px") or 0), int(c.get("y_px") or 0)],
            })
        for c in planta0["camaras"]:
            if not isinstance(c, dict):
                continue
            cid = int(c.get("id") or 0)
            if vistas.get(cid):
                c["vista"] = vistas[cid][:600]

        tmp = args.out + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(maqueta, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, args.out)

        est.fin("listo", "Maqueta 3D generada. Revísala y ajústala si hace falta.")
        return 0

    except Exception as exc:  # pragma: no cover
        est.fin("error", "Fallo inesperado: %s" % exc)
        sys.stderr.write(traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
