/* JosVision · banco de pose del navegador (/rf/lab).
 *
 * Reglas PURAS (sin DOM) que comparten la interfaz y las pruebas en node.
 * Los puntos vienen de MediaPipe Pose (33 puntos). Los lados son ANATÓMICOS:
 * `left_*` de MediaPipe es el lado izquierdo de la persona; con la imagen en
 * espejo se ve a la derecha de la pantalla y sigue siendo IZQ.
 *
 * Las reglas de escena replican la ficha de pose del proyecto
 * (docs/josvision/modelos/mediapipe-pose.md): no_subject, multiple_persons,
 * low_quality (q media < 0.5) y body_cut (alto visible < 30 % o un punto
 * visible toca el borde con tolerancia del 2 %).
 */
(function (root, factory) {
  var api = factory();
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.JVBench = api;
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  var MIN_VISIBILITY = 0.5;
  var MIN_BODY_HEIGHT = 0.30;
  var BORDER_TOLERANCE = 0.02;

  // Índices de MediaPipe Pose (33 puntos).
  var JOINTS = {
    nose: 0, left_eye: 2, right_eye: 5, left_ear: 7, right_ear: 8,
    left_shoulder: 11, right_shoulder: 12,
    left_elbow: 13, right_elbow: 14,
    left_wrist: 15, right_wrist: 16,
    left_hip: 23, right_hip: 24,
    left_knee: 25, right_knee: 26,
    left_ankle: 27, right_ankle: 28
  };
  var CORE = [];
  Object.keys(JOINTS).forEach(function (k) { CORE.push(JOINTS[k]); });
  CORE.sort(function (a, b) { return a - b; });

  // Lados anatómicos de los 33 puntos (los centrales quedan fuera = "center").
  var LEFT_POINTS = [1, 2, 3, 7, 9, 11, 13, 15, 17, 19, 21, 23, 25, 27, 29, 31];
  var RIGHT_POINTS = [4, 5, 6, 8, 10, 12, 14, 16, 18, 20, 22, 24, 26, 28, 30, 32];

  // Brazos, hombros, caderas y piernas para dibujar el esqueleto.
  var SKELETON = [
    [11, 12], [11, 13], [13, 15], [12, 14], [14, 16],
    [11, 23], [12, 24], [23, 24],
    [23, 25], [25, 27], [24, 26], [26, 28]
  ];

  function sideOf(index) {
    if (LEFT_POINTS.indexOf(index) >= 0) return "left";
    if (RIGHT_POINTS.indexOf(index) >= 0) return "right";
    return "center";
  }

  function sideLabel(index) {
    var s = sideOf(index);
    return s === "left" ? "IZQ" : (s === "right" ? "DER" : "");
  }

  // Un punto es fiable cuando existe y su visibilidad alcanza q (0..1).
  function reliable(point, q) {
    if (!point) return false;
    var min = typeof q === "number" ? q : MIN_VISIBILITY;
    return typeof point.visibility === "number" ? point.visibility >= min : true;
  }

  function poseList(poses) {
    return (poses || []).filter(function (p) { return Array.isArray(p) && p.length; });
  }

  function round3(v) { return Math.round(v * 1000) / 1000; }

  /* Clasifica la escena observada. Devuelve siempre {status, reason, persons}.
   * status: "ok" | "degraded" | "no_subject"; reason: null o el motivo estable. */
  function classifyScene(poses, opts) {
    opts = opts || {};
    var q = typeof opts.minVisibility === "number" ? opts.minVisibility : MIN_VISIBILITY;
    var minHeight = typeof opts.minBodyHeight === "number" ? opts.minBodyHeight : MIN_BODY_HEIGHT;
    var tol = typeof opts.borderTolerance === "number" ? opts.borderTolerance : BORDER_TOLERANCE;
    var list = poseList(poses);
    if (!list.length) return { status: "no_subject", reason: "no_subject", persons: 0 };
    if (list.length > 1) return { status: "degraded", reason: "multiple_persons", persons: list.length };

    var pose = list[0];
    var core = [];
    CORE.forEach(function (i) { if (pose[i]) core.push(pose[i]); });
    var vis = core.filter(function (p) { return reliable(p, q); });

    var sum = 0;
    core.forEach(function (p) { sum += typeof p.visibility === "number" ? p.visibility : 1; });
    var meanQ = core.length ? sum / core.length : 0;
    // Una persona detectada sin puntos fiables (o con calidad media < q) no se
    // evalúa como escena válida: low_quality, nunca coordenadas inventadas.
    if (!vis.length || meanQ < q) {
      return { status: "degraded", reason: "low_quality", persons: 1, mean_visibility: round3(meanQ) };
    }

    var minY = Infinity, maxY = -Infinity, touches = false;
    vis.forEach(function (p) {
      if (p.y < minY) minY = p.y;
      if (p.y > maxY) maxY = p.y;
      if (p.x <= tol || p.x >= 1 - tol || p.y <= tol || p.y >= 1 - tol) touches = true;
    });
    var height = maxY - minY;
    if (height < minHeight || touches) {
      return { status: "degraded", reason: "body_cut", persons: 1,
               height: round3(height), touches_border: touches, mean_visibility: round3(meanQ) };
    }
    return { status: "ok", reason: null, persons: 1, height: round3(height),
             mean_visibility: round3(meanQ) };
  }

  // Recuento de puntos fiables de los 17 articulaciones del cuerpo.
  function reliableCount(pose, q) {
    var n = 0;
    if (!Array.isArray(pose)) return { reliable: 0, total: CORE.length };
    CORE.forEach(function (i) { if (reliable(pose[i], q)) n += 1; });
    return { reliable: n, total: CORE.length };
  }

  // ------------------------------------------------------------ sintético
  // Esqueleto determinista para probar el banco sin cámara. 33 puntos.
  function emptyPose() {
    var pose = [];
    for (var i = 0; i < 33; i += 1) pose.push({ x: 0.5, y: 0.5, z: 0, visibility: 0, presence: 0 });
    return pose;
  }

  var STAND = {
    0: [0.50, 0.12], 1: [0.49, 0.11], 2: [0.48, 0.11], 3: [0.47, 0.12],
    4: [0.51, 0.11], 5: [0.52, 0.11], 6: [0.53, 0.12], 7: [0.45, 0.13], 8: [0.55, 0.13],
    9: [0.49, 0.14], 10: [0.51, 0.14],
    11: [0.42, 0.22], 12: [0.58, 0.22],
    13: [0.39, 0.36], 14: [0.61, 0.36],
    15: [0.37, 0.50], 16: [0.63, 0.50],
    23: [0.44, 0.55], 24: [0.56, 0.55],
    25: [0.44, 0.73], 26: [0.56, 0.73],
    27: [0.44, 0.92], 28: [0.56, 0.92]
  };

  function poseFrom(points, visibility, dx) {
    var pose = emptyPose();
    var vis = typeof visibility === "number" ? visibility : 0.95;
    var shift = typeof dx === "number" ? dx : 0;
    Object.keys(points).forEach(function (k) {
      var xy = points[k];
      var i = Number(k);
      var x = xy[0] + shift;
      pose[i] = { x: Math.round(x * 1000) / 1000, y: xy[1], z: 0, visibility: vis, presence: vis };
    });
    return pose;
  }

  function clonePoints(points) {
    var copy = {};
    Object.keys(points).forEach(function (k) { copy[k] = [points[k][0], points[k][1]]; });
    return copy;
  }

  function withRaisedArm(side) {
    var p = clonePoints(STAND);
    if (side === "right") {          // brazo DERECHO anatómico de la persona
      p[14] = [0.66, 0.22];
      p[16] = [0.64, 0.07];
    } else {                         // brazo IZQUIERDO anatómico
      p[13] = [0.34, 0.22];
      p[15] = [0.36, 0.07];
    }
    return p;
  }

  /* Escena sintética por segundos (bucle de 7 s). Devuelve {poses, note}. */
  function syntheticFrame(tSeconds) {
    var t = ((Number(tSeconds) % 7) + 7) % 7;
    if (t < 1) return { poses: [poseFrom(STAND)], note: "De pie, brazos abajo (escena válida)" };
    if (t < 2) return { poses: [poseFrom(withRaisedArm("right"))],
                        note: "Brazo DERECHO levantado (en espejo se ve a la izquierda de la pantalla)" };
    if (t < 3) return { poses: [poseFrom(withRaisedArm("left"))],
                        note: "Brazo IZQUIERDO levantado (en espejo se ve a la derecha de la pantalla)" };
    if (t < 4) return { poses: [], note: "Nadie en el encuadre (no_subject)" };
    if (t < 5) return { poses: [poseFrom(STAND, 0.95, 0), poseFrom(STAND, 0.95, 0)],
                        note: "Dos personas (multiple_persons)" };
    if (t < 6) {
      var cut = clonePoints(STAND);
      Object.keys(cut).forEach(function (k) {
        cut[k] = [0.5 + (cut[k][0] - 0.5) * 0.2, 0.5 + (cut[k][1] - 0.5) * 0.2];
      });
      return { poses: [poseFrom(cut)], note: "Persona muy lejos: cuerpo < 30 % del alto (body_cut)" };
    }
    return { poses: [poseFrom(STAND, 0.2)], note: "Puntos de muy baja confianza (low_quality)" };
  }

  // ------------------------------------------------------- catálogo de cámaras
  // Reglas puras del selector del banco visual: dos instancias (RF/Ojos) pueden
  // repetir id de cámara; la clave interna incluye siempre la instancia.
  function cameraKey(source, id) {
    return String(source) + ":" + String(id);
  }

  function cameraLabel(cam) {
    if (!cam) return "";
    var name = String(cam.name || ("Cámara " + cam.id));
    return name + " — cámara " + String(cam.id);
  }

  /* Normaliza la respuesta de /admin/api_camaras_lab.php. Descarta filas sin
   * id o con URL que no sea un stream MJPEG relativo del propio servidor:
   * nunca se aceptan URLs absolutas ni credenciales. */
  function normalizeCameras(source, payload) {
    var out = [];
    var seen = {};
    if (!payload || !Array.isArray(payload.cameras)) return out;
    payload.cameras.forEach(function (c) {
      if (!c || typeof c !== "object") return;
      var id = String(c.id == null ? "" : c.id).trim();
      if (!id || seen[id]) return;
      var url = String(c.live_url || "");
      if (!/^\/(?:[^?#]*\/)?live\?(?:[^#]*)$/.test(url)) return;
      seen[id] = true;
      var name = String(c.name == null ? "" : c.name).trim() || ("Cámara " + id);
      out.push({
        source: String(source),
        instance: String(payload.instance || source),
        id: id,
        name: name,
        live_url: url,
        key: cameraKey(source, id)
      });
    });
    return out;
  }

  return {
    MIN_VISIBILITY: MIN_VISIBILITY,
    MIN_BODY_HEIGHT: MIN_BODY_HEIGHT,
    BORDER_TOLERANCE: BORDER_TOLERANCE,
    JOINTS: JOINTS,
    CORE: CORE,
    SKELETON: SKELETON,
    sideOf: sideOf,
    sideLabel: sideLabel,
    reliable: reliable,
    classifyScene: classifyScene,
    reliableCount: reliableCount,
    syntheticFrame: syntheticFrame,
    cameraKey: cameraKey,
    cameraLabel: cameraLabel,
    normalizeCameras: normalizeCameras
  };
});
