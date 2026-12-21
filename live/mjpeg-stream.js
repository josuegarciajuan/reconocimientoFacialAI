#!/usr/bin/env node
/*
 * RF Live — servidor MJPEG (RTSP → navegador) para la sección "En Directo" del panel.
 *
 * COR-03/COR-04: el runtime de JosVision (LAT-01) consume el stream MJPEG CONTINUO
 * `/live?id=<camara>` con UNA conexion HTTP persistente por sesion (sin peticion por
 * fotograma). `/live/latest` (long-poll `after=<seq>`) queda solo como snapshot
 * para diagnostico/compatibilidad; nunca se usa en la ruta principal de LAT-01.
 *
 * Sustituye al iframe de ipcamlive.com (alias sin configurar -> no cargaba).
 * Para cada cámara lanza UN solo `ffmpeg` (RTSP sobre TCP) y sirve el resultado
 * como multipart/x-mixed-replace (MJPEG) a TODOS los espectadores a la vez.
 *
 * F5 (rendimiento): antes cada espectador lanzaba su propio ffmpeg (decodificación
 * RTSP completa por pestaña/cliente) -> con varias pestañas abiertas el coste se
 * multiplicaba. Ahora hay un único ffmpeg por cámara con fan-out a N clientes; el
 * proceso se mantiene IDLE_MS tras quedarse sin espectadores (tolera reconexiones)
 * y se mata al agotarse. La salida por cliente es idéntica.
 *
 * Uso:
 *   node live/mjpeg-stream.js
 *
 * Variables de entorno (opcionales):
 *   LIVE_PORT        puerto de escucha            (def: 8084, solo 127.0.0.1)
 *   RF_WS_URL        endpoint ws.php para listar cámaras (def: 127.0.0.1:8090)
 *   RF_LIVE_TOKEN    secreto HMAC para validar el token del panel (si vacío, sin auth)
 *   LIVE_FFMPEG      binario ffmpeg                (def: ffmpeg)
 *   LIVE_FPS         fps del stream                (def: 5)
 *   LIVE_SCALE       escala (ffmpeg -vf)           (def: 640:-2)
 *   LIVE_QUALITY     calidad JPEG (-q:v)           (def: 6)
 *   LIVE_IDLE_MS     ms que se mantiene el ffmpeg sin espectadores (def: 5000)
 *   LIVE_LATEST_FPS  fps del modo último fotograma (def: 25)
 *   LIVE_LATEST_SCALE escala del modo último fotograma (def: 640:-2)
 *   LIVE_LATEST_QUALITY calidad JPEG del modo último fotograma (def: 5)
 *   LIVE_LATEST_IDLE_MS ms que se mantiene el ffmpeg de último fotograma (def: 5000)
 *
 * Nota de seguridad: no se registran las URL RTSP (contienen credenciales); solo
 * el id de cámara y códigos de salida.
 */

const http = require("http");
const https = require("https");
const { spawn } = require("child_process");
const { createHash, createHmac, timingSafeEqual } = require("crypto");

const PORT = parseInt(process.env.LIVE_PORT || "8084", 10);
const HOST = "127.0.0.1"; // solo local; Apache expone el flujo vía proxy
const WS_URL =
  process.env.RF_WS_URL ||
  "http://127.0.0.1:8090/reconocimientoFacial/ws.php";
const SECRET = process.env.RF_LIVE_TOKEN || process.env.LIVE_SECRET || "";
const FFMPEG = process.env.LIVE_FFMPEG || "ffmpeg";
const FPS = parseInt(process.env.LIVE_FPS || "5", 10);
const SCALE = process.env.LIVE_SCALE || "640:-2";
const QUALITY = process.env.LIVE_QUALITY || "6";
const LATEST_FPS = Math.max(1, parseInt(process.env.LIVE_LATEST_FPS || "25", 10) || 25);
const LATEST_SCALE = process.env.LIVE_LATEST_SCALE || SCALE;
const LATEST_QUALITY = process.env.LIVE_LATEST_QUALITY || "5";
const LATEST_IDLE_MS = parseInt(process.env.LIVE_LATEST_IDLE_MS || "5000", 10);
// Sondas del modo «ultimo fotograma» para camaras camaraip (bridge MJPEG/JPEG):
// se lee la instantanea del bridge SIN lanzar ffmpeg ni recodificar (RT-00/19.5).
const LATEST_POLL_MS = Math.max(20, parseInt(process.env.LIVE_LATEST_POLL_MS || "60", 10) || 60);
const LATEST_POLL_TIMEOUT_MS = parseInt(process.env.LIVE_LATEST_POLL_TIMEOUT_MS || "1500", 10);
const REFRESH_MS = parseInt(process.env.LIVE_REFRESH_MS || "10000", 10);
const IDLE_MS = parseInt(process.env.LIVE_IDLE_MS || "5000", 10);
const TOKEN_WINDOW_S = 300; // validez del token: 5 min (2 ventanas por holgura)
const MAX_BUFFER = 5 * 1024 * 1024; // descarte de un frame incompleto gigante
const MAX_CLIENT_BACKLOG = 1024 * 1024; // backpressure por cliente

const cameras = new Map(); // id -> fila de ws.php (camaras)
const streams = new Map(); // id -> { proc, subs:Set<res>, buf, idle }
const camaraipStores = new Map(); // "latest:<id>" -> sondeo de camaraip
const streamGenerations = new Map(); // key -> generacion creciente
let lastRefresh = null;

function nextGeneration(key) {
  const g = (streamGenerations.get(key) || 0) + 1;
  streamGenerations.set(key, g);
  return g;
}

function log(...args) {
  const ts = new Date().toISOString();
  console.error(`[live ${ts}]`, ...args);
}

/* ------------------------------------------------------------------ */
/* Caché de cámaras (misma fuente que capturador.php: ws.php)          */
/* ------------------------------------------------------------------ */

function refreshCameras() {
  const url =
    `${WS_URL}?accion=consultar&tabla=camaras` +
    `&condicion=${encodeURIComponent("sistema=0 and encendida=1")}` +
    `&orden=${encodeURIComponent("id asc")}`;
  http
    .get(url, (res) => {
      let body = "";
      res.setEncoding("utf8");
      res.on("data", (c) => (body += c));
      res.on("end", () => {
        try {
          const data = JSON.parse(body);
          if (data.cod === "200" && Array.isArray(data.valores)) {
            cameras.clear();
            for (const c of data.valores) {
              cameras.set(String(c.id), c);
            }
            lastRefresh = new Date();
            log(`caché de cámaras: ${cameras.size}`);
          }
        } catch (e) {
          log(`error parseando ws.php: ${e.message}`);
        }
      });
    })
    .on("error", (e) => log(`error consultando ws.php: ${e.message}`));
}

/* ------------------------------------------------------------------ */
/* Token HMAC (válido ~5 min) — evita que el flujo se consuma sin      */
/* pasar por el panel autenticado.                                     */
/* ------------------------------------------------------------------ */

function tokenValido(id, token) {
  if (!SECRET) return true; // sin secreto configurado: modo compatible
  if (!token) return false;
  const ahora = Math.floor(Date.now() / 1000);
  const ventana = Math.floor(ahora / TOKEN_WINDOW_S);
  for (const w of [ventana, ventana - 1]) {
    const esperado = createHmac("sha256", SECRET)
      .update(`live:${id}:${w}`)
      .digest("hex");
    try {
      const a = Buffer.from(token, "utf8");
      const b = Buffer.from(esperado, "utf8");
      if (a.length === b.length && timingSafeEqual(a, b)) return true;
    } catch (_) {
      /* token malformado */
    }
  }
  return false;
}

/* ------------------------------------------------------------------ */
/* Stream MJPEG compartido por cámara                                  */
/* ------------------------------------------------------------------ */

function urlDeLaCamara(cam) {
  const desdeServer = (cam.url_desdeserver || "").trim();
  return desdeServer !== "" ? desdeServer : (cam.url_conexion || "").trim();
}

/**
 * ¿Es una cámara del bridge camaraip? Para esas URLs el bridge ya entrega
 * MJPEG; no hace falta lanzar ffmpeg ni reencode/upscale (causa de lag).
 */
function esCamaraip(url) {
  try {
    const u = new URL(url);
    return /^https?:$/.test(u.protocol) && /^\/camaraip\/(stream|latest\.jpg)/.test(u.pathname);
  } catch (_) {
    return false;
  }
}

/**
 * Proxy directo del MJPEG del bridge. El bridge ya hace fan-out y descarta
 * frames si el cliente va lento; pipe() aplica backpressure sin acumular.
 */
function proxyCamaraip(req, res, url) {
  res.writeHead(200, {
    "Content-Type": "multipart/x-mixed-replace; boundary=frame",
    "Cache-Control": "no-store, no-cache, must-revalidate",
    Pragma: "no-cache",
    "X-Accel-Buffering": "no",
    Connection: "close",
  });

  const transport = /^https:/i.test(url) ? https : http;
  const upstream = transport.get(url, (up) => {
    if (up.statusCode !== 200) {
      log(`camaraip upstream status=${up.statusCode}`);
      up.resume();
      res.end();
      return;
    }
    up.pipe(res);
  });
  upstream.on("error", (err) => {
    log(`camaraip upstream error: ${err.message}`);
    try { res.end(); } catch (_) {}
  });
  const cerrar = () => {
    try { upstream.destroy(); } catch (_) {}
    try { res.end(); } catch (_) {}
  };
  req.on("close", cerrar);
  res.on("close", () => {
    try { upstream.destroy(); } catch (_) {}
  });
}

function frameMjpeg(frame) {
  const header = Buffer.from(
    `--frame\r\nContent-Type: image/jpeg\r\nContent-Length: ${frame.length}\r\n\r\n`
  );
  return Buffer.concat([header, frame, Buffer.from("\r\n")]);
}

const SOI = Buffer.from([0xff, 0xd8]);
const EOI = Buffer.from([0xff, 0xd9]);

/** Reparte un frame JPEG a todos los espectadores (con backpressure por cliente). */
function fanout(st, frame) {
  const now = Date.now();
  // El modo «último fotograma» conserva SIEMPRE solo el más reciente. Los
  // fotogramas intermedios se sustituyen aquí y nunca llegan a encolarse.
  const seq = st.sourceSeq + 1;
  st.sourceSeq = seq;
  st.seq = seq;
  st.latest = { seq, at: now, frame, generation: st.generation || 1, same: false };
  if (st.waiters && st.waiters.size) {
    const waiters = [...st.waiters];
    st.waiters.clear();
    for (const wake of waiters) wake();
  }
  if (st.subs.size === 0) return;
  const packet = frameMjpeg(frame);
  for (const res of st.subs) {
    if (res.writable && res.writableLength < MAX_CLIENT_BACKLOG) {
      try {
        res.write(packet);
      } catch (_) {
        /* el cliente se fue: su handler close lo limpiará */
      }
    }
  }
}

/** Cierra el stream y termina a todos los espectadores (proceso muerto). */
function teardown(id, code) {
  const st = streams.get(id);
  if (!st) return;
  streams.delete(id);
  if (st.idle) clearTimeout(st.idle);
  if (st.waiters && st.waiters.size) {
    for (const wake of [...st.waiters]) wake();
    st.waiters.clear();
  }
  for (const res of st.subs) {
    try {
      res.end();
    } catch (_) {}
  }
  st.subs.clear();
  if (code !== undefined && code !== 0) {
    log(`ffmpeg id=${id} salió con código ${code}`);
  }
}

function killStream(id) {
  const st = streams.get(id);
  if (!st) return;
  streams.delete(id);
  if (st.idle) clearTimeout(st.idle);
  try {
    st.proc.kill("SIGKILL");
  } catch (_) {}
}

/** Lanza (o reutiliza) el ffmpeg de una cámara y devuelve su entrada de stream. */
function getStream(id, url, opts = {}) {
  let st = streams.get(id);
  if (st) return st;

  const latestMode = opts.latest === true;
  // `-rtsp_transport` solo aplica a RTSP; las cámaras UVC/ESP32 del bridge
  // camaraip se sirven como MJPEG HTTP y ffmpeg rechaza esa opción.
  const inputArgs = /^rtsp:/i.test(url) ? ["-rtsp_transport", "tcp"] : [];
  // El modo último fotograma desactiva búferes de entrada/decodificación y
  // produce a cadencia suficiente para gestos rápidos; el MJPEG del panel
  // conserva su cadencia y coste actuales.
  const lowLatency = latestMode
    ? ["-fflags", "nobuffer", "-flags", "low_delay", "-analyzeduration", "1000000"]
    : [];
  const outFps = latestMode ? LATEST_FPS : FPS;
  const outScale = latestMode ? LATEST_SCALE : SCALE;
  const outQuality = latestMode ? LATEST_QUALITY : QUALITY;
  const args = [
    ...inputArgs,
    ...lowLatency,
    "-loglevel", "error",
    "-i", url,
    "-vf", `fps=${outFps},scale=${outScale}`,
    "-q:v", String(outQuality),
    "-f", "mjpeg",
    "-",
  ];
  const ff = spawn(FFMPEG, args, { stdio: ["ignore", "pipe", "ignore"] });
  st = { proc: ff, subs: new Set(), buf: Buffer.alloc(0), idle: null,
         latest: null, sourceSeq: 0, seq: 0, waiters: new Set(), latestMode,
         generation: nextGeneration(id) };
  streams.set(id, st);

  ff.stdout.on("data", (chunk) => {
    st.buf = Buffer.concat([st.buf, chunk]);
    for (;;) {
      const ini = st.buf.indexOf(SOI);
      if (ini === -1) {
        st.buf = Buffer.alloc(0); // basura previa al primer JPEG
        break;
      }
      if (ini > 0) st.buf = st.buf.subarray(ini);
      const fin = st.buf.indexOf(EOI, 2);
      if (fin === -1) {
        if (st.buf.length > MAX_BUFFER) st.buf = Buffer.alloc(0);
        break;
      }
      const frame = st.buf.subarray(0, fin + 2);
      st.buf = st.buf.subarray(fin + 2);
      fanout(st, frame);
    }
  });

  ff.on("error", (e) => {
    log(`ffmpeg id=${id} error: ${e.message}`);
    teardown(id);
  });
  ff.on("close", (code) => teardown(id, code));
  return st;
}

function handleLive(req, res) {
  const u = new URL(req.url, `http://${HOST}:${PORT}`);
  const id = u.searchParams.get("id");
  const token = u.searchParams.get("token");

  if (!id) {
    res.writeHead(400, { "Content-Type": "text/plain" });
    res.end("id requerido");
    return;
  }
  if (!tokenValido(id, token)) {
    res.writeHead(403, { "Content-Type": "text/plain" });
    res.end("token inválido");
    return;
  }

  const cam = cameras.get(String(id));
  if (!cam) {
    res.writeHead(404, { "Content-Type": "text/plain" });
    res.end("cámara no disponible");
    return;
  }
  const url = urlDeLaCamara(cam);
  if (!url) {
    res.writeHead(404, { "Content-Type": "text/plain" });
    res.end("cámara sin URL de conexión");
    return;
  }

  // camaraip: proxy directo, sin ffmpeg ni reencode.
  if (esCamaraip(url)) {
    return proxyCamaraip(req, res, url);
  }

  res.writeHead(200, {
    "Content-Type": "multipart/x-mixed-replace; boundary=frame",
    "Cache-Control": "no-store, no-cache, must-revalidate",
    Pragma: "no-cache",
    "X-Accel-Buffering": "no", // desactiva buffering de proxy
  });

  const st = getStream(String(id), url);
  // Si el stream estaba en periodo de gracia, cancelar el cierre.
  if (st.idle) {
    clearTimeout(st.idle);
    st.idle = null;
  }
  st.subs.add(res);

  let cerrado = false;
  const cerrar = () => {
    if (cerrado) return;
    cerrado = true;
    st.subs.delete(res);
    try {
      res.end();
    } catch (_) {}
    // último espectador: mantener ffmpeg IDLE_MS por si vuelve a conectarse
    if (st.subs.size === 0 && streams.get(String(id)) === st) {
      st.idle = setTimeout(() => killStream(String(id)), IDLE_MS);
    }
  };
  res.on("close", cerrar);
  req.on("close", cerrar);
}

/* ------------------------------------------------------------------ */
/* Modo «último fotograma» para camaraip (sin ffmpeg ni recodificación) */
/* ------------------------------------------------------------------ */

/** URL de instantánea del bridge a partir de su URL MJPEG o latest.jpg. */
function camaraipSnapshotUrl(url) {
  try {
    const u = new URL(url);
    if (/^\/camaraip\/stream$/.test(u.pathname)) {
      u.pathname = u.pathname.replace(/\/stream$/, "/latest.jpg");
    }
    return u.toString();
  } catch (_) {
    return null;
  }
}

/** GET único con tiempo límite. Devuelve {status, headers, body, error}. */
function fetchOnce(url, timeoutMs) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (value) => {
      if (done) return;
      done = true;
      resolve(value);
    };
    const transport = /^https:/i.test(url) ? https : http;
    let req;
    try {
      req = transport.get(
        url,
        { headers: { Accept: "image/jpeg", "Cache-Control": "no-store", Pragma: "no-cache" } },
        (res) => {
          const chunks = [];
          let size = 0;
          res.on("data", (c) => {
            size += c.length;
            if (size <= MAX_BUFFER) chunks.push(c);
          });
          res.on("end", () =>
            finish({ status: res.statusCode, headers: res.headers, body: Buffer.concat(chunks) })
          );
          res.on("error", (e) => finish({ status: 0, error: e.message }));
        }
      );
    } catch (e) {
      finish({ status: 0, error: e.message });
      return;
    }
    req.setTimeout(timeoutMs, () => {
      try { req.destroy(); } catch (_) {}
      finish({ status: 0, error: "timeout" });
    });
    req.on("error", (e) => finish({ status: 0, error: e.message }));
  });
}

function camaraipStore(key, snapshotUrl) {
  let st = camaraipStores.get(key);
  if (st) {
    if (snapshotUrl) st.snapshotUrl = snapshotUrl;
    return st;
  }
  st = {
    kind: "camaraip",
    snapshotUrl,
    latest: null,
    seq: 0,
    generation: nextGeneration(key),
    waiters: new Set(),
    timer: null,
    idle: null,
    stopped: false,
    errors: 0,
    same: 0,
    identical: 0,
    lastHash: null,
    lastError: ""
  };
  camaraipStores.set(key, st);
  return st;
}

function camaraipWake(st) {
  const waiters = [...st.waiters];
  st.waiters.clear();
  for (const wake of waiters) {
    try { wake(); } catch (_) {}
  }
}

function camaraipStop(key) {
  const st = camaraipStores.get(key);
  if (!st) return;
  st.stopped = true;
  if (st.timer) { clearTimeout(st.timer); st.timer = null; }
  if (st.idle) { clearTimeout(st.idle); st.idle = null; }
  camaraipStores.delete(key);
  camaraipWake(st);
}

function camaraipSchedule(key, st) {
  if (st.stopped || camaraipStores.get(key) !== st) return;
  st.timer = setTimeout(() => {
    camaraipPoll(key, st).catch((e) => log(`camaraip poll id=${key}: ${e.message}`));
  }, LATEST_POLL_MS);
}

async function camaraipPoll(key, st) {
  st.timer = null;
  if (st.stopped || camaraipStores.get(key) !== st) return;
  const out = await fetchOnce(st.snapshotUrl, LATEST_POLL_TIMEOUT_MS);
  if (st.stopped || camaraipStores.get(key) !== st) return;
  const body = out.body || Buffer.alloc(0);
  const isJpeg = body.length >= 4 && body[0] === 0xff && body[1] === 0xd8;
  if (out.status === 200 && isJpeg) {
    if (st.errors > 0) {
      // Tras un fallo la conexión se considera nueva generación (secuencia nueva).
      st.generation = nextGeneration(key);
    }
    st.errors = 0;
    const hash = createHash("sha256").update(body).digest("hex");
    const same = hash === st.lastHash;
    st.lastHash = hash;
    st.same = same ? 1 : 0;
    if (same) st.identical += 1;
    st.seq += 1;
    st.latest = { seq: st.seq, at: Date.now(), frame: body, generation: st.generation, same };
    camaraipWake(st);
  } else if (out.status !== 204 && out.status !== 304) {
    st.errors += 1;
    st.lastError = out.error || `http_${out.status}`;
  }
  camaraipSchedule(key, st);
}

/**
 * Modo «último fotograma»: entrega siempre el JPEG más reciente de la cámara.
 *
 * - `after=<seq>` pide «el siguiente distinto de este» (long-poll corto).
 * - `gen=<generacion>`: si el cliente viene de otra generación (o su `after` es
 *   mayor que la secuencia actual porque el proceso se reinició) se responde de
 *   inmediato con el fotograma actual: NUNCA se queda esperando indefinidamente.
 * - Nunca se devuelve una cola: si el cliente se retrasa, el siguiente GET
 *   recibe el fotograma actual y los intermedios quedan fuera. `X-Frame-Skipped`
 *   informa de cuántos fotogramas se saltó ESTE consumidor (antes se contaban
 *   todos los producidos como «reemplazados», lo que era incorrecto).
 * - `X-Frame-Generation` distingue generaciones (reinicio de captura).
 * - `X-Frame-Same` indica bytes idénticos al anterior: puede ser una escena
 *   legítimamente inmóvil; NO se declara congelación solo por píxeles iguales.
 * - Camaraip se lee del bridge sin lanzar ffmpeg (antes se creaba un ffmpeg
 *   innecesario para una fuente que ya entrega JPEG).
 */
function handleLatest(req, res) {
  const u = new URL(req.url, `http://${HOST}:${PORT}`);
  const id = u.searchParams.get("id");
  const tk = u.searchParams.get("token");
  const afterRaw = parseInt(u.searchParams.get("after") || "0", 10);
  const after = Number.isFinite(afterRaw) && afterRaw > 0 ? afterRaw : 0;
  const genRaw = parseInt(u.searchParams.get("gen") || "0", 10);
  const clientGen = Number.isFinite(genRaw) && genRaw > 0 ? genRaw : 0;

  if (!id) {
    res.writeHead(400, { "Content-Type": "text/plain" });
    res.end("id requerido");
    return;
  }
  if (!tokenValido(id, tk)) {
    res.writeHead(403, { "Content-Type": "text/plain" });
    res.end("token inválido");
    return;
  }
  const cam = cameras.get(String(id));
  if (!cam) {
    res.writeHead(404, { "Content-Type": "text/plain" });
    res.end("cámara no disponible");
    return;
  }
  const url = urlDeLaCamara(cam);
  if (!url) {
    res.writeHead(404, { "Content-Type": "text/plain" });
    res.end("cámara sin URL de conexión");
    return;
  }

  const key = `latest:${id}`;
  const isCamaraip = esCamaraip(url);
  let st;
  if (isCamaraip) {
    st = camaraipStore(key, camaraipSnapshotUrl(url));
    if (st.idle) { clearTimeout(st.idle); st.idle = null; }
    if (!st.timer) camaraipSchedule(key, st);
  } else {
    st = getStream(key, url, { latest: true });
    if (st.idle) { clearTimeout(st.idle); st.idle = null; }
  }
  const requestStartedAt = Date.now();

  let finished = false;
  let timer = null;

  const current = () => {
    if (isCamaraip) return camaraipStores.get(key) === st;
    return streams.get(key) === st;
  };

  const scheduleIdle = () => {
    if (st.waiters.size > 0) return;
    if (!current()) return;
    if (st.idle) clearTimeout(st.idle);
    st.idle = setTimeout(() => {
      if (isCamaraip) camaraipStop(key);
      else killStream(key);
    }, LATEST_IDLE_MS);
  };

  const cleanup = () => {
    if (timer) clearTimeout(timer);
    timer = null;
    st.waiters.delete(wake);
  };

  const currentSeq = () => (isCamaraip ? st.seq : st.sourceSeq);

  const send = (latest) => {
    if (finished) return;
    finished = true;
    cleanup();
    const age = Math.max(0, Date.now() - latest.at);
    const seq = Number(currentSeq());
    const gen = latest.generation || st.generation || 1;
    const skipped = after ? Math.max(0, seq - after - 1) : 0;
    res.writeHead(200, {
      "Content-Type": "image/jpeg",
      "Content-Length": String(latest.frame.length),
      "Cache-Control": "no-store, no-cache, must-revalidate",
      Pragma: "no-cache",
      "X-Accel-Buffering": "no",
      "X-Frame-Seq": String(seq),
      "X-Frame-Generation": String(gen),
      "X-Frame-At": String(latest.at),
      "X-Frame-Age-Ms": String(age),
      "X-Wait-Ms": String(Math.max(0, Date.now() - requestStartedAt)),
      "X-Frame-Skipped": String(skipped),
      "X-Frame-Same": latest.same ? "1" : "0",
      "X-Source-Seq": String(seq),
    });
    res.end(latest.frame);
    scheduleIdle();
  };

  const armTimeout = () => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => {
      if (finished) return;
      finished = true;
      cleanup();
      if (res.writableEnded || res.destroyed) return;
      res.writeHead(204, {
        "Cache-Control": "no-store",
        "X-Frame-Unchanged": "1",
        "X-Frame-Generation": String(st.generation || 1),
      });
      res.end();
      scheduleIdle();
    }, 300);
  };

  const wants = (latest) => {
    if (!latest) return false;
    const gen = latest.generation || st.generation || 1;
    if (!after) return true;
    if (clientGen && gen !== clientGen) return true; // cliente de otra generación
    if (after > Number(currentSeq())) return true;   // secuencia reiniciada
    return latest.seq > after;
  };

  function wake() {
    if (finished) return;
    if (!current()) {
      armTimeout();
      return;
    }
    const latest = st.latest;
    if (latest && wants(latest)) send(latest);
    else armTimeout();
  }

  // Un cliente que aborta la petición no debe dejar waiters ni timers huérfanos.
  const onAbort = () => {
    if (finished) return;
    finished = true;
    cleanup();
    scheduleIdle();
  };
  req.on("close", onAbort);
  res.on("close", onAbort);

  st.waiters.add(wake);
  const first = st.latest;
  if (first && wants(first)) send(first);
  else armTimeout();
}

/* ------------------------------------------------------------------ */
/* HTTP server                                                         */
/* ------------------------------------------------------------------ */

const server = http.createServer((req, res) => {
  const u = new URL(req.url, `http://${HOST}:${PORT}`);
  if (u.pathname === "/live/latest") {
    handleLatest(req, res);
    return;
  }
  if (u.pathname === "/live") {
    handleLive(req, res);
    return;
  }
  if (u.pathname === "/status") {
    res.writeHead(200, { "Content-Type": "application/json" });
    const detalle = {};
    for (const [id, st] of streams) {
      detalle[id] = {
        espectadores: st.subs.size,
        idle: st.idle !== null,
        waiters: st.waiters ? st.waiters.size : 0,
        generation: st.generation || 1,
        seq: st.sourceSeq,
      };
    }
    const camaraip = {};
    for (const [id, st] of camaraipStores) {
      camaraip[id] = {
        waiters: st.waiters.size,
        generation: st.generation,
        seq: st.seq,
        errors: st.errors,
        same: st.same,
        identical: st.identical,
        lastError: st.lastError,
      };
    }
    res.end(
      JSON.stringify({
        ok: true,
        cameras: cameras.size,
        streams: streams.size,
        camaraip,
        lastRefresh: lastRefresh ? lastRefresh.toISOString() : null,
        ids: [...cameras.keys()],
        detalle,
      })
    );
    return;
  }
  res.writeHead(200, { "Content-Type": "text/plain" });
  res.end("RF Live MJPEG — usa /live?id=<camara_id>");
});

server.listen(PORT, HOST, () => {
  log(`escuchando en http://${HOST}:${PORT} (fan-out: 1 ffmpeg por cámara)`);
  refreshCameras();
  setInterval(refreshCameras, REFRESH_MS);
});

process.on("SIGTERM", () => {
  for (const id of [...streams.keys()]) killStream(id);
  server.close(() => process.exit(0));
});
process.on("SIGINT", () => {
  for (const id of [...streams.keys()]) killStream(id);
  server.close(() => process.exit(0));
});
