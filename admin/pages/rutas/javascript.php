<?php
/*
 * Caminos — JavaScript del reproductor de RUTAS (sesiones de actividad).
 *
 * Consume el detalle de a=6 (ruta_id) / a=7 (evidencia) y reproduce la ruta:
 *   - Vista 3D por defecto si el local tiene maqueta; si no, plano 2D + aviso.
 *   - Panel lateral de cronología con estancias (fotos + cruces anidados) y
 *     cruces; al pulsar un evento se pausa y se salta a su instante.
 *   - Play/Pausa, Reiniciar, velocidades, «ver ruta en X min», scrub, hora
 *     simulada y salto anterior/siguiente evento.
 *   - API global: abrirRuta(id), abrirRutaDeEvidencia({estancia_id}|{cruce_id}).
 */

$camino_prefix = function_exists("rf_term") ? rf_term("camino-prefix") : "Camino · ";
$camino_error = function_exists("rf_term") ? rf_term("camino-error") : "No se pudo cargar el camino: ";
$camino_persona = function_exists("rf_term") ? rf_term("camino-persona") : "Camino de la persona";
$rf_videos_habilitados = (function_exists("videos_habilitados") && videos_habilitados());
?>

<script>
(function () {
    "use strict";

    const PLANO_URL = <?= json_encode($plano_url ?? "", JSON_UNESCAPED_SLASHES); ?>;
    const CAMARAS = <?= $camaras_json ?: "[]"; ?>;
    const LINEAS_PLANO = <?= $lineas_plano_json ?: "[]"; ?>;
    const RF_CAMINO_PREFIX = <?= json_encode($camino_prefix, JSON_UNESCAPED_UNICODE); ?>;
    const RF_CAMINO_ERROR = <?= json_encode($camino_error, JSON_UNESCAPED_UNICODE); ?>;
    const RF_CAMINO_PERSONA = <?= json_encode($camino_persona, JSON_UNESCAPED_UNICODE); ?>;
    const RF_VIDEOS_HABILITADOS = <?= $rf_videos_habilitados ? "true" : "false"; ?>;

    /* Base de los endpoints del reproductor. La página se sirve en
       `/admin/index.php?page=rutas`, así que una URL relativa sin prefijo
       resolvería a `/admin/acciones_ajax.php` (404). Si se abriera el listado
       directamente en `/admin/pages/rutas/list.php` la base es la propia. */
    const RF_AJAX_RUTAS = (function () {
        const p = window.location.pathname || "";
        return p.indexOf("/pages/rutas/") >= 0 ? "acciones_ajax.php" : "pages/rutas/acciones_ajax.php";
    })();
    window.RF_AJAX_RUTAS = RF_AJAX_RUTAS;

    /* Colores del mapa 2D */
    const CAM_COLOR = "#D22829";
    const LINEA_PLANO_COLOR = "#ffed00";
    const RAYO_COLOR = "#ff9500";
    const CAMINO_COLOR = "#2596be";
    const ESTANCIA_COLOR = "#2596be";
    const CRUCE_COLOR = "#f2a93b";
    const MONIGOTE_COLOR = "#16181c";
    const MONIGOTE_RIM = "rgba(226, 232, 240, 0.72)";

    let planoImage = null;

    /* ------------------------------------------------------------------ */
    /* Búsqueda del listado                                                */
    /* ------------------------------------------------------------------ */
    function buscar() {
        const params = new URLSearchParams();
        params.set("page", "rutas");
        params.set("buscar", "1");
        ["persona_id", "camara_id", "estado", "duracion_min", "con_cruces", "desde", "hasta"].forEach(function (id) {
            const el = document.getElementById(id);
            if (!el) return;
            const val = (el.type === "checkbox") ? (el.checked ? "1" : "") : el.value;
            if (val !== "" && val !== null && val !== undefined && val !== "-") {
                params.set(id, val);
            }
        });
        location.href = "?" + params.toString();
    }

    /* ------------------------------------------------------------------ */
    /* Estado del player                                                   */
    /* ------------------------------------------------------------------ */
    const Player = {
        ruta: null,
        eventos: [],
        lineasPlano: LINEAS_PLANO || [],
        jugando: false,
        velocidad: 10,
        tInicio: 0,
        tFin: 0,
        tReal: 0,
        raf: null,
        lastTs: 0,
        eventoActivo: -1,
        vista: "2d",
        solicitud: 0,
        fase: 0,
        ultPos2D: null,
        canvas: null,
        ctx: null,
        baseCache: null,
        path2d: [],
        marcadores2d: [],
        esperandoImagen: false,
    };

    let vistaPlayer = "2d";

    /* ------------------------------------------------------------------ */
    /* Utilidades                                                          */
    /* ------------------------------------------------------------------ */
    function crearEl(tag, clase, texto) {
        const el = document.createElement(tag);
        if (clase) el.className = clase;
        if (texto !== undefined && texto !== null) el.textContent = String(texto);
        return el;
    }

    function vaciar(el) {
        if (!el) return;
        while (el.firstChild) el.removeChild(el.firstChild);
    }

    function PlayerEpoch(valor) {
        if (valor === null || valor === undefined || valor === "") return null;
        if (typeof valor === "number") return isFinite(valor) ? valor : null;
        const s = String(valor).trim();
        if (s === "" || s.indexOf("0000-00-00") === 0) return null;
        if (/^\d+(\.\d+)?$/.test(s)) {
            const n = parseFloat(s);
            return isFinite(n) ? n : null;
        }
        const m = s.match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?/);
        if (m) {
            const d = new Date(parseInt(m[1], 10), parseInt(m[2], 10) - 1, parseInt(m[3], 10),
                parseInt(m[4], 10), parseInt(m[5], 10), parseInt(m[6] || 0, 10));
            const t = d.getTime() / 1000;
            return isFinite(t) ? t : null;
        }
        const t = Date.parse(s);
        return isFinite(t) ? t / 1000 : null;
    }

    function PlayerRangoEvento(ev) {
        if (!ev || typeof ev !== "object") return null;
        const tipo = String(ev.tipo || "");
        if (tipo === "estancia") {
            const ini = PlayerEpoch(ev.inicio);
            if (ini === null) return null;
            const finRaw = PlayerEpoch(ev.fin);
            return { ini: ini, fin: (finRaw !== null && finRaw >= ini) ? finRaw : ini };
        }
        if (tipo === "cruce") {
            const t = PlayerEpoch(ev.instante);
            if (t === null) return null;
            return { ini: t, fin: t };
        }
        const ini = PlayerEpoch(ev.inicio !== undefined ? ev.inicio : ev.instante);
        if (ini === null) return null;
        const finRaw = PlayerEpoch(ev.fin !== undefined ? ev.fin : ini);
        return { ini: ini, fin: (finRaw !== null && finRaw >= ini) ? finRaw : ini };
    }

    function PlayerInicioEvento(ev) {
        const r = PlayerRangoEvento(ev);
        return r ? r.ini : null;
    }

    function PlayerEventoEnInstante(eventos, t, toleranciaCruce) {
        if (!Array.isArray(eventos) || !eventos.length) return -1;
        const tt = +t;
        if (!isFinite(tt)) return -1;
        const tol = (toleranciaCruce === undefined) ? 1 : Math.max(0, +toleranciaCruce || 0);
        let best = -1;
        let bestIni = -Infinity;
        for (let i = 0; i < eventos.length; i++) {
            const r = PlayerRangoEvento(eventos[i]);
            if (!r) continue;
            const holgura = String(eventos[i].tipo || "") === "cruce" ? tol : 0;
            if (tt >= r.ini - holgura && tt <= r.fin + holgura) {
                if (r.ini > bestIni) {
                    best = i;
                    bestIni = r.ini;
                }
            }
        }
        return best;
    }

    function PlayerIndiceEventoActual(eventos, t) {
        const exacto = PlayerEventoEnInstante(eventos, t, 1);
        if (exacto >= 0) return exacto;
        if (!Array.isArray(eventos)) return -1;
        const tt = +t;
        if (!isFinite(tt)) return -1;
        let idx = -1;
        let best = -Infinity;
        for (let i = 0; i < eventos.length; i++) {
            const ini = PlayerInicioEvento(eventos[i]);
            if (ini === null) continue;
            if (ini <= tt && ini >= best) {
                idx = i;
                best = ini;
            }
        }
        return idx;
    }

    function PlayerEventoSiguienteIdx(eventos, t) {
        if (!Array.isArray(eventos)) return -1;
        const tt = +t;
        let idx = -1;
        let best = Infinity;
        for (let i = 0; i < eventos.length; i++) {
            const ini = PlayerInicioEvento(eventos[i]);
            if (ini === null) continue;
            if (ini > tt + 0.5 && ini < best) {
                best = ini;
                idx = i;
            }
        }
        return idx;
    }

    function PlayerEventoAnteriorIdx(eventos, t) {
        if (!Array.isArray(eventos)) return -1;
        const tt = +t;
        let idx = -1;
        let best = -Infinity;
        for (let i = 0; i < eventos.length; i++) {
            const ini = PlayerInicioEvento(eventos[i]);
            if (ini === null) continue;
            if (ini < tt - 0.5 && ini > best) {
                best = ini;
                idx = i;
            }
        }
        return idx;
    }

    function PlayerHora(epoch) {
        const t = +epoch;
        if (!isFinite(t)) return "";
        const d = new Date(t * 1000);
        return d.toLocaleTimeString("es-ES", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    }

    function PlayerFechaHora(valor) {
        const t = (typeof valor === "number") ? valor : PlayerEpoch(valor);
        if (t === null || !isFinite(t)) return "";
        const d = new Date(t * 1000);
        return d.toLocaleDateString("es-ES") + " " + d.toLocaleTimeString("es-ES", {
            hour: "2-digit", minute: "2-digit", second: "2-digit"
        });
    }

    function PlayerDuracion(segundos) {
        let s = Math.max(0, Math.round(Number(segundos) || 0));
        const h = Math.floor(s / 3600);
        s -= h * 3600;
        const m = Math.floor(s / 60);
        s -= m * 60;
        if (h > 0) return h + " h " + m + " min";
        if (m > 0) return m + " min " + s + " s";
        return s + " s";
    }

    function PlayerDireccion(dir) {
        return Number(dir) === 1 ? "← derecha a izquierda" : "→ izquierda a derecha";
    }

    function PlayerCam(id) {
        for (let i = 0; i < CAMARAS.length; i++) {
            if (String(CAMARAS[i].id) === String(id)) return CAMARAS[i];
        }
        return null;
    }

    function PlayerCamCoord(id) {
        const c = PlayerCam(id);
        if (!c) return null;
        const x = parseFloat(c.x), y = parseFloat(c.y);
        return (isFinite(x) && isFinite(y)) ? { x: x, y: y } : null;
    }

    function PlayerCamNombre(id) {
        const c = PlayerCam(id);
        if (!c) return "Cámara " + id;
        return String(c.descripcion || c.desc || ("Cámara " + id));
    }

    function PlayerLinea2D(lineaId) {
        if (lineaId === null || lineaId === undefined) return null;
        for (let i = 0; i < Player.lineasPlano.length; i++) {
            const L = Player.lineasPlano[i];
            if (String(L.linea_id) === String(lineaId)) {
                const x1 = parseFloat(L.x1), y1 = parseFloat(L.y1), x2 = parseFloat(L.x2), y2 = parseFloat(L.y2);
                if ([x1, y1, x2, y2].every(isFinite)) {
                    return { x: (x1 + x2) / 2, y: (y1 + y2) / 2, L: L };
                }
            }
        }
        return null;
    }

    function PlayerPosEvento2D(ev) {
        if (!ev || typeof ev !== "object") return null;
        if (ev.tipo === "estancia") {
            return PlayerCamCoord(ev.camara && ev.camara.id);
        }
        if (ev.tipo === "cruce") {
            const linea = PlayerLinea2D(ev.linea && ev.linea.id);
            if (linea) return { x: linea.x, y: linea.y };
            return PlayerCamCoord(ev.camara && ev.camara.id);
        }
        return null;
    }

    /* ------------------------------------------------------------------ */
    /* Datos 2D (misma lógica temporal que el 3D: paradas y desplazamientos) */
    /* ------------------------------------------------------------------ */
    function PlayerRangoTiempo(ruta, eventos) {
        let ini = null, fin = null;
        (eventos || []).forEach(function (ev) {
            const r = PlayerRangoEvento(ev);
            if (!r) return;
            if (ini === null || r.ini < ini) ini = r.ini;
            if (fin === null || r.fin > fin) fin = r.fin;
        });
        if (ruta) {
            if (ini === null) ini = PlayerEpoch(ruta.inicio);
            if (fin === null) fin = PlayerEpoch(ruta.fin);
            if (ruta.resumen) {
                if (ini === null) ini = PlayerEpoch(ruta.resumen.t_ini);
                if (fin === null) fin = PlayerEpoch(ruta.resumen.t_fin);
            }
        }
        if (ini === null) ini = 0;
        if (fin === null || fin < ini) fin = ini;
        return { ini: ini, fin: fin };
    }

    function PlayerConstruirDatos2D(ruta) {
        Player.path2d = [];
        Player.marcadores2d = [];
        const eventos = Array.isArray(ruta.eventos) ? ruta.eventos : [];
        const nodos = [];
        let seq = 0;
        eventos.forEach(function (ev, idx) {
            const pos = PlayerPosEvento2D(ev);
            if (!pos) return;
            const r = PlayerRangoEvento(ev);
            if (!r) return;
            if (ev.tipo === "estancia") {
                nodos.push({ t: r.ini, x: pos.x, y: pos.y, indice: idx, tipo: "estancia", _seq: seq++ });
                if (r.fin > r.ini + 0.001) {
                    nodos.push({ t: r.fin, x: pos.x, y: pos.y, indice: idx, tipo: "estancia", _seq: seq++ });
                }
            } else {
                nodos.push({ t: r.ini, x: pos.x, y: pos.y, indice: idx, tipo: "cruce", _seq: seq++ });
            }
            Player.marcadores2d.push({
                indice: idx,
                tipo: (ev.tipo === "cruce") ? "cruce" : "estancia",
                x: pos.x,
                y: pos.y,
                t: r.ini,
            });
        });
        nodos.sort(function (a, b) {
            if (a.t !== b.t) return a.t - b.t;
            return a._seq - b._seq;
        });
        Player.path2d = nodos;

        // Ruta sin desplazamiento (una sola cámara o todas en el mismo punto):
        // se dibuja centrada para que no quede pegada a una esquina.
        Player.unicaPosicion2d = false;
        if (nodos.length && Player.canvas) {
            let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
            nodos.forEach(function (n) {
                minX = Math.min(minX, n.x); maxX = Math.max(maxX, n.x);
                minY = Math.min(minY, n.y); maxY = Math.max(maxY, n.y);
            });
            if ((maxX - minX) + (maxY - minY) < 6) {
                const cx = Player.canvas.width / 2;
                const cy = Player.canvas.height / 2;
                nodos.forEach(function (n) { n.x = cx; n.y = cy; });
                Player.marcadores2d.forEach(function (m) { m.x = cx; m.y = cy; });
                Player.unicaPosicion2d = true;
            }
        }
    }

    function PlayerPos2D(t) {
        const pts = Player.path2d;
        if (!pts.length) return null;
        if (pts.length === 1) return { x: pts[0].x, y: pts[0].y, dx: 0, dy: 0 };
        const n = pts.length;
        const t0 = pts[0].t, tn = pts[n - 1].t;
        let tt = +t;
        if (!isFinite(tt) || tt <= t0) tt = t0;
        if (tt >= tn) tt = tn;
        let i = 0;
        for (i = 0; i < n - 1; i++) {
            if (tt >= pts[i].t && tt <= pts[i + 1].t) break;
        }
        if (i >= n - 1) i = n - 2;
        const A = pts[i], B = pts[i + 1];
        const ta = A.t, tb = B.t;
        const f = (tb > ta) ? (tt - ta) / (tb - ta) : 1;
        return {
            x: A.x + (B.x - A.x) * f,
            y: A.y + (B.y - A.y) * f,
            dx: B.x - A.x,
            dy: B.y - A.y,
        };
    }

    /* ------------------------------------------------------------------ */
    /* Dibujo del mapa 2D (baseCache)                                      */
    /* ------------------------------------------------------------------ */
    function PlayerPintarBase() {
        if (!Player.canvas) return;
        const W = Player.canvas.width, H = Player.canvas.height;
        if (!Player.baseCache) {
            Player.baseCache = document.createElement("canvas");
            Player.baseCache.width = W;
            Player.baseCache.height = H;
        }
        const ctx = Player.baseCache.getContext("2d");
        ctx.clearRect(0, 0, W, H);

        const dibujar = function () {
            // Cámaras
            ctx.font = "10px Arial";
            ctx.textAlign = "left";
            ctx.textBaseline = "alphabetic";
            CAMARAS.forEach(function (c) {
                const x = parseFloat(c.x), y = parseFloat(c.y);
                if (!isFinite(x) || !isFinite(y)) return;
                ctx.fillStyle = CAM_COLOR;
                ctx.fillRect(x, y, 10, 10);
                const nombre = String(c.descripcion || c.desc || ("C" + c.id));
                const anchoTxt = ctx.measureText(nombre).width || 0;
                const tx = Math.max(4, Math.min(x, W - anchoTxt - 4));
                const ty = Math.max(12, y - 3);
                ctx.fillText(nombre, tx, ty);
            });

            // Líneas del plano + rayo de enfoque
            (Player.lineasPlano || []).forEach(function (L) {
                const x1 = parseFloat(L.x1), y1 = parseFloat(L.y1);
                const x2 = parseFloat(L.x2), y2 = parseFloat(L.y2);
                if (![x1, y1, x2, y2].every(isFinite)) return;
                ctx.strokeStyle = LINEA_PLANO_COLOR;
                ctx.lineWidth = 2;
                ctx.beginPath();
                ctx.moveTo(x1, y1);
                ctx.lineTo(x2, y2);
                ctx.stroke();
                ctx.fillStyle = LINEA_PLANO_COLOR;
                ctx.fillRect(x1 - 3, y1 - 3, 6, 6);
                ctx.fillRect(x2 - 3, y2 - 3, 6, 6);
                const nombre = String(L.nombre || L.linea_camara_nombre || "");
                if (nombre) ctx.fillText(nombre, x1, y1 - 6);
                if (L.linea_id) {
                    const cc = PlayerCamCoord(L.camara_id);
                    if (cc) {
                        ctx.save();
                        ctx.strokeStyle = RAYO_COLOR;
                        ctx.lineWidth = 1;
                        ctx.setLineDash([4, 4]);
                        ctx.beginPath();
                        ctx.moveTo(cc.x + 5, cc.y + 5);
                        ctx.lineTo((x1 + x2) / 2, (y1 + y2) / 2);
                        ctx.stroke();
                        ctx.restore();
                    }
                }
            });

            // Polilínea de la ruta
            if (Player.path2d.length > 1) {
                ctx.save();
                ctx.strokeStyle = CAMINO_COLOR;
                ctx.lineWidth = 2.5;
                ctx.lineJoin = "round";
                ctx.beginPath();
                let primero = true;
                Player.path2d.forEach(function (p) {
                    if (primero) {
                        ctx.moveTo(p.x, p.y);
                        primero = false;
                    } else {
                        ctx.lineTo(p.x, p.y);
                    }
                });
                ctx.stroke();
                ctx.restore();
            }

            // Marcadores de eventos (estancia azul, cruce rombo ámbar)
            const movil = Player.unicaPosicion2d ? Player.marcadores2d.slice(0, 1) : Player.marcadores2d;
            movil.forEach(function (m) {
                ctx.save();
                if (m.tipo === "cruce") {
                    const radio = 6;
                    ctx.beginPath();
                    ctx.moveTo(m.x, m.y - radio);
                    ctx.lineTo(m.x + radio, m.y);
                    ctx.lineTo(m.x, m.y + radio);
                    ctx.lineTo(m.x - radio, m.y);
                    ctx.closePath();
                    ctx.fillStyle = CRUCE_COLOR;
                    ctx.fill();
                    ctx.lineWidth = 1.4;
                    ctx.strokeStyle = "#14110c";
                    ctx.stroke();
                } else {
                    ctx.beginPath();
                    ctx.arc(m.x, m.y, 5, 0, Math.PI * 2);
                    ctx.fillStyle = ESTANCIA_COLOR;
                    ctx.fill();
                    ctx.lineWidth = 1.5;
                    ctx.strokeStyle = "#ffffff";
                    ctx.stroke();
                }
                ctx.restore();
                if (Player.unicaPosicion2d) return;
                const hora = PlayerHora(m.t);
                if (hora) {
                    ctx.save();
                    ctx.font = "10px Arial";
                    const anchoHora = ctx.measureText(hora).width || 0;
                    const hx = Math.max(4, Math.min(m.x + 8, W - anchoHora - 4));
                    ctx.lineWidth = 3;
                    ctx.strokeStyle = "rgba(255,255,255,0.85)";
                    ctx.strokeText(hora, hx, m.y + 4);
                    ctx.fillStyle = "#16181c";
                    ctx.fillText(hora, hx, m.y + 4);
                    ctx.restore();
                }
            });

            if (Player.unicaPosicion2d) {
                const evs = Player.eventos || [];
                const texto = evs.length === 1
                    ? "1 evento en esta ubicación (sin desplazamiento)"
                    : evs.length + " eventos en la misma ubicación (sin desplazamiento)";
                ctx.save();
                ctx.font = "12px Arial";
                ctx.textAlign = "center";
                ctx.fillStyle = "#16181c";
                ctx.fillText(texto, W / 2, Math.min(H - 12, H / 2 + 48));
                ctx.textAlign = "left";
                ctx.restore();
            }
        };

        if (!PLANO_URL) {
            dibujar();
            return;
        }
        if (planoImage && planoImage.complete && planoImage.naturalWidth > 0) {
            ctx.drawImage(planoImage, 0, 0, W, H);
            dibujar();
            return;
        }
        dibujar();
        if (!Player.esperandoImagen) {
            Player.esperandoImagen = true;
            const img = planoImage || new Image();
            img.onload = function () {
                Player.esperandoImagen = false;
                PlayerPintarBase();
                PlayerRender();
            };
            img.onerror = function () {
                Player.esperandoImagen = false;
                PlayerPintarBase();
                PlayerRender();
            };
            if (!planoImage) {
                planoImage = img;
                img.src = PLANO_URL;
            }
        }
    }

    /* ------------------------------------------------------------------ */
    /* Monigote 2D (silueta negra, sin avatar)                             */
    /* ------------------------------------------------------------------ */
    function PlayerDibujarMonigote2D(ctx, x, y, moviendo) {
        const sw = moviendo ? Math.sin(Player.fase) : 0;
        const cabezaY = y - 34;
        const hombroY = y - 24;
        const caderaY = y - 12;

        ctx.save();
        ctx.fillStyle = "rgba(0,0,0,0.22)";
        ctx.beginPath();
        ctx.ellipse(x, y + 1, 10, 3.2, 0, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();

        ctx.save();
        ctx.lineCap = "round";
        ctx.lineJoin = "round";

        const trazo = function (x1, y1, x2, y2, ancho) {
            ctx.beginPath();
            ctx.moveTo(x1, y1);
            ctx.lineTo(x2, y2);
            ctx.lineWidth = ancho;
            ctx.stroke();
        };

        // Contorno claro fino para que la silueta negra se lea sobre el plano.
        ctx.strokeStyle = MONIGOTE_RIM;
        trazo(x, hombroY, x, caderaY, 7);
        trazo(x, hombroY + 1, x - 10, y - 15 + sw * 5, 5.5);
        trazo(x, hombroY + 1, x + 10, y - 15 - sw * 5, 5.5);
        trazo(x, caderaY, x - 7, y - 1 + sw * 4, 6.5);
        trazo(x, caderaY, x + 7, y - 1 - sw * 4, 6.5);

        // Relleno negro/grafito
        ctx.strokeStyle = MONIGOTE_COLOR;
        trazo(x, hombroY, x, caderaY, 4.5);
        trazo(x, hombroY + 1, x - 10, y - 15 + sw * 5, 3);
        trazo(x, hombroY + 1, x + 10, y - 15 - sw * 5, 3);
        trazo(x, caderaY, x - 7, y - 1 + sw * 4, 3.8);
        trazo(x, caderaY, x + 7, y - 1 - sw * 4, 3.8);

        // Cabeza negra sin cara
        ctx.beginPath();
        ctx.arc(x, cabezaY, 8, 0, Math.PI * 2);
        ctx.fillStyle = MONIGOTE_COLOR;
        ctx.fill();
        ctx.lineWidth = 1.6;
        ctx.strokeStyle = MONIGOTE_RIM;
        ctx.stroke();
        ctx.restore();
    }

    /* ------------------------------------------------------------------ */
    /* Render 2D                                                           */
    /* ------------------------------------------------------------------ */
    function PlayerRender2D() {
        const ctx = Player.ctx;
        if (!ctx || !Player.canvas) return;
        const W = Player.canvas.width, H = Player.canvas.height;
        ctx.clearRect(0, 0, W, H);
        if (Player.baseCache) ctx.drawImage(Player.baseCache, 0, 0);
        if (!Player.ruta) return;

        // Resalta el marcador del evento activo (pulso suave)
        const sel = Player.marcadores2d.find(function (m) { return m.indice === Player.eventoActivo; });
        if (sel) {
            const ahora = (window.performance && performance.now) ? performance.now() : Date.now();
            const pulso = 1 + Math.sin(ahora / 220) * 0.16;
            ctx.save();
            ctx.strokeStyle = "#ffd166";
            ctx.lineWidth = 2;
            ctx.beginPath();
            ctx.arc(sel.x, sel.y, 9 * pulso, 0, Math.PI * 2);
            ctx.stroke();
            ctx.restore();
        }

        const pos = PlayerPos2D(Player.tReal);
        if (!pos) return;

        let moviendo = false;
        if (Player.ultPos2D) {
            const dist = Math.abs(pos.x - Player.ultPos2D.x) + Math.abs(pos.y - Player.ultPos2D.y);
            if (dist > 0.001) {
                moviendo = true;
                Player.fase += Math.min(1.2, Math.max(0.12, dist * 0.22 + 0.12));
            }
        }
        if (!moviendo) {
            // En paradas/eventos el monigote queda quieto.
            Player.ultPos2D = { x: pos.x, y: pos.y };
        } else {
            Player.ultPos2D = { x: pos.x, y: pos.y };
        }
        PlayerDibujarMonigote2D(ctx, pos.x, pos.y, moviendo);
    }

    /* ------------------------------------------------------------------ */
    /* Cabecera, panel de cronología y leyenda                              */
    /* ------------------------------------------------------------------ */
    function PlayerRenderCabecera(ruta) {
        const titulo = document.getElementById("caminoTitulo");
        if (titulo) {
            const nombre = (ruta.persona && ruta.persona.nombre) ? String(ruta.persona.nombre) : RF_CAMINO_PERSONA;
            titulo.textContent = RF_CAMINO_PREFIX + nombre;
        }
        let meta = document.getElementById("caminoMeta");
        if (!meta) {
            const t = document.getElementById("caminoTitulo");
            if (t && t.parentNode) {
                meta = crearEl("div", "camino-meta");
                meta.id = "caminoMeta";
                t.parentNode.parentNode.insertBefore(meta, t.parentNode.nextSibling);
            }
        }
        if (!meta) return;
        vaciar(meta);

        const resumen = ruta.resumen || {};
        const eventos = Array.isArray(ruta.eventos) ? ruta.eventos : [];
        let estancias = (resumen.num_estancias !== undefined) ? Number(resumen.num_estancias) : 0;
        let cruces = (resumen.num_cruces !== undefined) ? Number(resumen.num_cruces) : 0;
        if (resumen.num_estancias === undefined) {
            estancias = eventos.filter(function (e) { return e.tipo === "estancia"; }).length;
        }
        if (resumen.num_cruces === undefined) {
            cruces = 0;
            eventos.forEach(function (e) {
                if (e.tipo === "cruce") cruces++;
                else if (Array.isArray(e.cruces_anidados)) cruces += e.cruces_anidados.length;
            });
        }
        const camaras = (resumen.num_camaras !== undefined)
            ? Number(resumen.num_camaras)
            : eventos.filter(function (e) { return e.tipo === "estancia"; }).length;

        const estado = String(ruta.estado || "");
        const badge = crearEl("span",
            "rf-badge " + (estado === "en_curso" ? "rf-badge--open" : "rf-badge--muted"),
            estado === "en_curso" ? "En curso" : "Cerrada");
        badge.classList.add("camino-meta__badge");
        meta.appendChild(badge);

        const rango = (ruta.inicio || ruta.fin)
            ? (PlayerFechaHora(ruta.inicio || ruta.fin) + (ruta.fin && ruta.fin !== ruta.inicio ? " – " + PlayerFechaHora(ruta.fin) : ""))
            : "";
        const chips = [
            rango,
            "Duración " + PlayerDuracion(ruta.duracion_s),
            estancias + (estancias === 1 ? " estancia" : " estancias"),
            cruces + (cruces === 1 ? " cruce" : " cruces"),
            camaras + (camaras === 1 ? " cámara" : " cámaras"),
        ];
        chips.forEach(function (txt) {
            if (!txt) return;
            meta.appendChild(crearEl("span", "camino-meta__chip", txt));
        });
    }

    /* Miniatura clicable de una foto de evento (abre el lightbox global). */
    function PlayerMiniaturaFoto(foto, titulo) {
        if (!foto || !foto.url) return null;
        const url = String(foto.url);
        const img = document.createElement("img");
        img.className = "camino-evento__thumb";
        img.loading = "lazy";
        img.decoding = "async";
        img.alt = titulo || "Foto";
        img.title = (titulo || "Foto") + " — ampliar";
        img.src = url;
        img.addEventListener("click", function (ev) {
            ev.preventDefault();
            ev.stopPropagation();
            if (typeof window.verFoto === "function") {
                window.verFoto(url, titulo || "Foto");
            }
        });
        img.addEventListener("error", function () { img.style.display = "none"; });
        return img;
    }

    /* Primera foto visible del evento (propia o de un cruce anidado). */
    function PlayerFotoPrincipalEvento(ev) {
        if (!ev || typeof ev !== "object") return null;
        const fotos = Array.isArray(ev.fotos) ? ev.fotos : [];
        for (let i = 0; i < fotos.length; i++) {
            if (fotos[i] && fotos[i].url) return fotos[i];
        }
        const anidados = Array.isArray(ev.cruces_anidados) ? ev.cruces_anidados : [];
        for (let i = 0; i < anidados.length; i++) {
            const f = anidados[i] && Array.isArray(anidados[i].fotos) ? anidados[i].fotos : [];
            for (let j = 0; j < f.length; j++) {
                if (f[j] && f[j].url) return f[j];
            }
        }
        return null;
    }

    function PlayerRenderPanel(ruta) {
        const panel = document.getElementById("caminoPanel");
        if (!panel) return;
        vaciar(panel);
        panel.classList.add("camino-panel");

        const eventos = Array.isArray(ruta.eventos) ? ruta.eventos : [];
        const cab = crearEl("div", "camino-panel__cab");
        cab.appendChild(crearEl("h4", "camino-panel__titulo", "Cronología"));
        cab.appendChild(crearEl("span", "camino-panel__cuenta",
            eventos.length + (eventos.length === 1 ? " evento" : " eventos")));
        panel.appendChild(cab);

        if (!eventos.length) {
            panel.appendChild(crearEl("div", "camino-panel__estado", "Esta ruta no tiene eventos registrados."));
            return;
        }

        const lista = crearEl("ol", "camino-panel__lista");
        const personaId = (ruta.persona && ruta.persona.id) ? ruta.persona.id : "";

        eventos.forEach(function (ev, idx) {
            const tipo = (ev.tipo === "cruce") ? "cruce" : "estancia";
            const item = crearEl("li", "camino-evento camino-evento--" + tipo);
            item.dataset.indice = String(idx);

            const r = PlayerRangoEvento(ev);
            const ini = r ? r.ini : null;
            const fin = r ? r.fin : null;

            const boton = crearEl("button", "camino-evento__cab");
            boton.type = "button";
            boton.setAttribute("aria-label", "Ir al evento " + (idx + 1) + " de " + eventos.length);

            const marca = crearEl("span", "camino-evento__marca");
            boton.appendChild(marca);

            const fotoCab = PlayerMiniaturaFoto(PlayerFotoPrincipalEvento(ev),
                tipo === "cruce" ? "Cruce" : "Estancia");
            if (fotoCab) boton.appendChild(fotoCab);

            const cuerpo = crearEl("span", "camino-evento__cuerpo");
            if (tipo === "estancia") {
                const horaTxt = (ini !== null)
                    ? (fin !== null && fin > ini ? PlayerHora(ini) + " – " + PlayerHora(fin) : PlayerHora(ini))
                    : "—";
                const linea1 = crearEl("span", "camino-evento__linea1");
                linea1.appendChild(crearEl("span", "camino-evento__hora", horaTxt));
                if (ev.duracion_s !== undefined) {
                    linea1.appendChild(crearEl("span", "camino-evento__badge", PlayerDuracion(ev.duracion_s)));
                }
                cuerpo.appendChild(linea1);
                const camNombre = (ev.camara && ev.camara.nombre) ? String(ev.camara.nombre) : "Estancia";
                cuerpo.appendChild(crearEl("span", "camino-evento__titulo", camNombre));
                const fotos = Array.isArray(ev.fotos) ? ev.fotos : [];
                const anidados = Array.isArray(ev.cruces_anidados) ? ev.cruces_anidados : [];
                const metas = [];
                metas.push(fotos.length + (fotos.length === 1 ? " foto" : " fotos"));
                if (anidados.length) metas.push(anidados.length + (anidados.length === 1 ? " cruce" : " cruces"));
                cuerpo.appendChild(crearEl("span", "camino-evento__meta", metas.join(" · ")));
            } else {
                const linea1 = crearEl("span", "camino-evento__linea1");
                linea1.appendChild(crearEl("span", "camino-evento__hora", ini !== null ? PlayerHora(ini) : "—"));
                cuerpo.appendChild(linea1);
                const nombreLinea = (ev.linea && ev.linea.nombre) ? String(ev.linea.nombre) : "Cruce de línea";
                cuerpo.appendChild(crearEl("span", "camino-evento__titulo", nombreLinea));
                const camNombre = (ev.camara && ev.camara.nombre) ? String(ev.camara.nombre) : "";
                cuerpo.appendChild(crearEl("span", "camino-evento__meta",
                    PlayerDireccion(ev.direccion) + (camNombre ? " · " + camNombre : "")));
            }
            boton.appendChild(cuerpo);
            boton.addEventListener("click", function () {
                PlayerSeleccionarEvento(idx);
            });
            item.appendChild(boton);

            if (tipo === "estancia") {
                const fotos = Array.isArray(ev.fotos) ? ev.fotos : [];
                const anidados = Array.isArray(ev.cruces_anidados) ? ev.cruces_anidados : [];
                if (fotos.length || anidados.length) {
                    const det = document.createElement("details");
                    det.className = "camino-evento__detalles";
                    const partes = [];
                    if (fotos.length) partes.push("Fotos (" + fotos.length + ")");
                    if (anidados.length) partes.push("Cruces (" + anidados.length + ")");
                    det.appendChild(crearEl("summary", "camino-evento__resumen", partes.join(" · ")));

                    if (fotos.length) {
                        const grid = crearEl("div", "camino-fotos");
                        fotos.forEach(function (foto) {
                            const fig = crearEl("figure", "camino-foto");
                            if (foto.url) {
                                const img = document.createElement("img");
                                img.className = "camino-foto__img";
                                img.loading = "lazy";
                                img.decoding = "async";
                                img.alt = "Captura " + (foto.id !== undefined ? String(foto.id) : "");
                                img.src = String(foto.url);
                                fig.appendChild(img);
                            } else {
                                fig.appendChild(crearEl("div", "camino-foto__vacio", "Sin imagen"));
                            }
                            const cap = crearEl("figcaption", "camino-foto__pie");
                            const horaFoto = (foto.captured_at !== null && foto.captured_at !== undefined)
                                ? PlayerHora(PlayerEpoch(foto.captured_at))
                                : "";
                            if (horaFoto) cap.appendChild(crearEl("span", "camino-foto__hora", horaFoto));
                            const enlace = document.createElement("a");
                            enlace.className = "camino-foto__link";
                            enlace.href = "?page=visitantes&mode=editar&id=" + encodeURIComponent(String(personaId))
                                + "&foto_id=" + encodeURIComponent(String(foto.id))
                                + "#foto-" + encodeURIComponent(String(foto.id));
                            enlace.target = "_blank";
                            enlace.rel = "noopener";
                            enlace.textContent = "Ver captura";
                            cap.appendChild(enlace);
                            fig.appendChild(cap);
                            grid.appendChild(fig);
                        });
                        det.appendChild(grid);
                    }

                    if (anidados.length) {
                        const ul = crearEl("ul", "camino-anidados");
                        anidados.forEach(function (cr) {
                            const li = crearEl("li", "camino-anidado");
                            const fotosCr = Array.isArray(cr.fotos) ? cr.fotos : [];
                            const thumbCr = PlayerMiniaturaFoto(fotosCr[0], "Cruce anidado");
                            if (thumbCr) li.appendChild(thumbCr);
                            const tCr = PlayerEpoch(cr.instante);
                            const nombreLinea = (cr.linea && cr.linea.nombre) ? String(cr.linea.nombre) : "Cruce";
                            li.appendChild(crearEl("span", "camino-anidado__texto",
                                (tCr !== null ? PlayerHora(tCr) + " · " : "") + nombreLinea
                                + " · " + PlayerDireccion(cr.direccion)));
                            ul.appendChild(li);
                        });
                        det.appendChild(ul);
                    }
                    item.appendChild(det);
                }
            }

            lista.appendChild(item);
        });
        panel.appendChild(lista);
    }

    function PlayerRenderLeyenda() {
        const cont = document.getElementById("caminoPasos");
        if (!cont) return;
        vaciar(cont);
        const items = [
            { clase: "camino-leyenda__punto--estancia", texto: "Estancia" },
            { clase: "camino-leyenda__punto--cruce", texto: "Cruce" },
        ];
        const r3 = Player.ruta && Player.ruta.ruta3d;
        if (r3 && Number(r3.sin_trazar) > 0) {
            items.push({ clase: "camino-leyenda__punto--directo", texto: "Sin trayecto (" + Number(r3.sin_trazar) + ")" });
        }
        items.forEach(function (it) {
            const span = crearEl("span", "camino-leyenda__item");
            span.appendChild(crearEl("span", "camino-leyenda__punto " + it.clase));
            span.appendChild(crearEl("span", "", it.texto));
            cont.appendChild(span);
        });
    }

    /* ------------------------------------------------------------------ */
    /* Barra temporal con las marcas de cada evento                        */
    /* ------------------------------------------------------------------ */
    function PlayerRenderTicks() {
        const cont = document.getElementById("caminoTicks");
        if (!cont) return;
        vaciar(cont);
        cont.appendChild(crearEl("span", "camino-ticks__progreso"));
        const progreso = cont.firstChild;
        progreso.id = "caminoTicksProgreso";
        if (!Player.ruta) return;
        const span = Player.tFin - Player.tInicio;
        if (!(span > 0)) return;

        const eventos = Player.eventos || [];
        const posiciones = [];
        eventos.forEach(function (ev, idx) {
            const r = PlayerRangoEvento(ev);
            if (!r) return;
            const pct = Math.max(0, Math.min(100, ((r.ini - Player.tInicio) / span) * 100));
            posiciones.push({ idx: idx, pct: pct, tipo: ev.tipo === "cruce" ? "cruce" : "estancia" });
        });

        // Con muchas evidencias, una marca por celda (0.2 %) para no saturar.
        let grupos = posiciones;
        if (posiciones.length > 600) {
            const paso = 0.2;
            const porCelda = new Map();
            posiciones.forEach(function (p) {
                const celda = Math.floor(p.pct / paso);
                const prev = porCelda.get(celda);
                if (!prev) porCelda.set(celda, p);
                else if (p.tipo === "cruce") prev.tipo = "cruce";
            });
            grupos = Array.from(porCelda.values());
        }

        grupos.forEach(function (p) {
            const ev = eventos[p.idx];
            const tEv = ev ? PlayerInicioEvento(ev) : null;
            const hora = tEv !== null ? PlayerHora(tEv) : "";
            const nombre = ev && ev.camara && ev.camara.nombre ? ev.camara.nombre
                : (ev && ev.linea && ev.linea.nombre ? ev.linea.nombre : "");
            const b = crearEl("button", "camino-tick camino-tick--" + p.tipo);
            b.type = "button";
            b.style.left = p.pct.toFixed(2) + "%";
            b.dataset.indice = String(p.idx);
            b.dataset.pct = p.pct.toFixed(2);
            b.tabIndex = -1;
            b.title = (hora ? hora + " · " : "") + nombre;
            b.setAttribute("aria-label", "Ir al evento " + (p.idx + 1) + " de " + eventos.length);
            b.addEventListener("click", function (evt) {
                evt.stopPropagation();
                PlayerSeleccionarEvento(p.idx);
            });
            cont.appendChild(b);
        });
    }

    function PlayerActualizarTicksProgreso() {
        const progreso = document.getElementById("caminoTicksProgreso");
        const cont = document.getElementById("caminoTicks");
        if (!cont) return;
        const span = Player.tFin - Player.tInicio;
        const pct = (Player.ruta && span > 0)
            ? Math.max(0, Math.min(100, ((Player.tReal - Player.tInicio) / span) * 100))
            : 0;
        if (progreso) progreso.style.width = pct.toFixed(2) + "%";
        const ticks = cont.querySelectorAll(".camino-tick");
        for (let i = 0; i < ticks.length; i++) {
            const p = parseFloat(ticks[i].dataset.pct);
            ticks[i].classList.toggle("is-past", isFinite(p) && p < pct - 0.05);
        }
    }

    /* ------------------------------------------------------------------ */
    /* Selección/activo de evento                                          */
    /* ------------------------------------------------------------------ */
    function PlayerMarcarActivo(idx, opciones) {
        const opts = opciones || {};
        Player.eventoActivo = idx;
        const panel = document.getElementById("caminoPanel");
        if (panel) {
            const items = panel.querySelectorAll(".camino-evento");
            for (let i = 0; i < items.length; i++) {
                const esActivo = String(items[i].dataset.indice) === String(idx);
                items[i].classList.toggle("is-active", esActivo);
                const boton = items[i].querySelector(".camino-evento__cab");
                if (boton) {
                    if (esActivo) boton.setAttribute("aria-current", "true");
                    else boton.removeAttribute("aria-current");
                }
            }
            if (idx >= 0 && (opts.scroll || Player.jugando)) {
                const activo = panel.querySelector('.camino-evento[data-indice="' + idx + '"]');
                if (activo) {
                    const r = activo.getBoundingClientRect();
                    const pr = panel.getBoundingClientRect();
                    if (r.top < pr.top || r.bottom > pr.bottom) {
                        const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
                        const destino = panel.scrollTop + (r.top - pr.top) - 12;
                        if (panel.scrollTo) panel.scrollTo({ top: Math.max(0, destino), behavior: reduce ? "auto" : "smooth" });
                        else panel.scrollTop = Math.max(0, destino);
                    }
                }
            }
        }
        const ticks = document.querySelectorAll("#caminoTicks .camino-tick");
        for (let t = 0; t < ticks.length; t++) {
            const esActivo = String(ticks[t].dataset.indice) === String(idx);
            ticks[t].classList.toggle("is-active", esActivo);
            if (esActivo) ticks[t].setAttribute("aria-current", "true");
            else ticks[t].removeAttribute("aria-current");
        }
        if (window.RF3D && typeof window.RF3D.seleccionar === "function") {
            window.RF3D.seleccionar(idx);
        }
    }

    function PlayerSeleccionarEvento(idx) {
        if (!Player.ruta || idx < 0 || idx >= Player.eventos.length) return;
        PlayerPausar();
        const ev = Player.eventos[idx];
        const t = PlayerInicioEvento(ev);
        if (t !== null) {
            Player.tReal = Math.max(Player.tInicio, Math.min(Player.tFin, t));
        }
        Player.ultPos2D = null;
        PlayerMarcarActivo(idx, { scroll: true, forzar: true });
        PlayerActualizarUI();
        PlayerRender();
    }

    function PlayerIrAEvento(idx) {
        if (idx < 0) return;
        PlayerSeleccionarEvento(idx);
    }

    function PlayerEventoSiguiente() {
        if (!Player.ruta) return;
        const idx = PlayerEventoSiguienteIdx(Player.eventos, Player.tReal);
        if (idx >= 0) PlayerIrAEvento(idx);
    }

    function PlayerEventoAnterior() {
        if (!Player.ruta) return;
        const idx = PlayerEventoAnteriorIdx(Player.eventos, Player.tReal);
        if (idx >= 0) PlayerIrAEvento(idx);
    }

    /* ------------------------------------------------------------------ */
    /* Bucle de reproducción y UI                                          */
    /* ------------------------------------------------------------------ */
    function PlayerActualizarUI() {
        const hora = document.getElementById("caminoHora");
        if (hora) {
            hora.textContent = Player.ruta ? PlayerFechaHora(Player.tReal) : "—";
        }
        const scrub = document.getElementById("caminoScrub");
        if (scrub) {
            if (!scrub.getAttribute("aria-label")) scrub.setAttribute("aria-label", "Posición en la ruta");
            if (Player.ruta) {
                const span = Player.tFin - Player.tInicio;
                const pct = span > 0 ? ((Player.tReal - Player.tInicio) / span) * 1000 : 0;
                if (document.activeElement !== scrub || Player.jugando) {
                    scrub.value = String(Math.round(Math.max(0, Math.min(1000, pct))));
                }
                scrub.setAttribute("aria-valuetext", PlayerFechaHora(Player.tReal));
            } else {
                scrub.value = "0";
            }
        }
        const btn = document.getElementById("caminoPlay");
        if (btn) {
            btn.textContent = Player.jugando ? "⏸ Pausa" : "▶ Play";
            btn.setAttribute("aria-pressed", Player.jugando ? "true" : "false");
        }
        const prev = document.getElementById("caminoPrev");
        const next = document.getElementById("caminoNext");
        const eventos = Player.eventos || [];
        if (prev) prev.disabled = !Player.ruta || PlayerEventoAnteriorIdx(eventos, Player.tReal) < 0;
        if (next) next.disabled = !Player.ruta || PlayerEventoSiguienteIdx(eventos, Player.tReal) < 0;
        PlayerActualizarTicksProgreso();
    }

    function PlayerRender() {
        if (vistaPlayer === "3d" && window.RF3D && typeof window.RF3D.setT === "function") {
            window.RF3D.setT(Player.tReal);
        }
        window.__rfT = Player.tReal;
        if (!Player.ruta) {
            if (Player.ctx && Player.canvas) {
                Player.ctx.clearRect(0, 0, Player.canvas.width, Player.canvas.height);
                if (Player.baseCache) Player.ctx.drawImage(Player.baseCache, 0, 0);
            }
            return;
        }

        const idx = PlayerIndiceEventoActual(Player.eventos, Player.tReal);
        if (idx !== Player.eventoActivo) {
            PlayerMarcarActivo(idx, { scroll: true });
        }

        if (vistaPlayer === "2d") {
            PlayerRender2D();
        }
    }

    function PlayerStep(ts) {
        if (!Player.jugando || !Player.ruta) return;
        if (!Player.lastTs) Player.lastTs = ts;
        const dt = (ts - Player.lastTs) / 1000;
        Player.lastTs = ts;
        if (dt > 0 && dt < 1) {
            Player.tReal += dt * Player.velocidad;
            if (Player.tReal >= Player.tFin) {
                Player.tReal = Player.tFin;
                PlayerPausar();
            }
            PlayerActualizarUI();
        }
        PlayerRender();
        if (Player.jugando) {
            Player.raf = requestAnimationFrame(PlayerStep);
        }
    }

    function PlayerPlay() {
        if (!Player.ruta) return;
        if (Player.tReal >= Player.tFin || Player.tReal < Player.tInicio) {
            Player.tReal = Player.tInicio;
            Player.ultPos2D = null;
        }
        Player.jugando = true;
        Player.lastTs = 0;
        PlayerActualizarUI();
        if (Player.raf) cancelAnimationFrame(Player.raf);
        Player.raf = requestAnimationFrame(PlayerStep);
    }

    function PlayerPausar() {
        Player.jugando = false;
        if (Player.raf) cancelAnimationFrame(Player.raf);
        Player.raf = null;
        PlayerActualizarUI();
    }

    function PlayerToggle() {
        if (Player.jugando) PlayerPausar();
        else PlayerPlay();
    }

    function PlayerReiniciar() {
        if (!Player.ruta) return;
        const seguia = Player.jugando;
        if (seguia) PlayerPausar();
        Player.tReal = Player.tInicio;
        Player.ultPos2D = null;
        Player.fase = 0;
        const idx = PlayerIndiceEventoActual(Player.eventos, Player.tReal);
        PlayerMarcarActivo(idx, { scroll: true, forzar: true });
        PlayerActualizarUI();
        PlayerRender();
        if (seguia) PlayerPlay();
    }

    function PlayerScrub(pct) {
        if (!Player.ruta) return;
        const n = Math.max(0, Math.min(1000, parseInt(pct, 10) || 0));
        const span = Math.max(0, Player.tFin - Player.tInicio);
        Player.tReal = Player.tInicio + (span > 0 ? (n / 1000) * span : 0);
        Player.ultPos2D = null;
        PlayerActualizarUI();
        PlayerRender();
    }

    function PlayerVelocidad(v) {
        Player.velocidad = Math.max(1, parseInt(v, 10) || 10);
        const obj = document.getElementById("caminoObjetivo");
        if (obj) obj.value = "0";
        PlayerActualizarUI();
    }

    /* `segundos` es la duración OBJETIVO de la reproducción (el valor de
       #caminoObjetivo: 60 = 1 minuto). Antes se multiplicaba por 60 y el
       objetivo salía 60 veces mayor (8 h «en 2 min» pasaban a 2 h reales). */
    function PlayerObjetivo(segundos, silencioso) {
        segundos = parseInt(segundos, 10) || 0;
        if (segundos <= 0 || !Player.ruta) return;
        const duracion = Math.max(1, Player.tFin - Player.tInicio);
        const vel = Math.max(1, Math.round(duracion / segundos));
        Player.velocidad = vel;
        const sel = document.getElementById("caminoVelocidad");
        if (sel) {
            if (!Array.prototype.some.call(sel.options, function (o) { return o.value === String(vel); })) {
                const opt = document.createElement("option");
                opt.value = String(vel);
                opt.textContent = "×" + vel;
                sel.appendChild(opt);
            }
            sel.value = String(vel);
        }
        const obj = document.getElementById("caminoObjetivo");
        if (obj) obj.value = String(segundos);
        if (!silencioso && typeof rfToast === "function") {
            const min = Math.max(1, Math.round(segundos / 60));
            rfToast("Ruta en " + min + " min → ×" + vel, "ok");
        }
    }

    /* Aplica la velocidad inicial según el selector «Ver jornada en».
       Antes arrancaba siempre a ×10 con el selector en «2 minutos»: una ruta
       de varias horas tardaba decenas de minutos reales y parecía congelada. */
    function PlayerVelocidadInicial() {
        const obj = document.getElementById("caminoObjetivo");
        const seg = obj ? parseInt(obj.value, 10) || 0 : 0;
        if (seg > 0) {
            PlayerObjetivo(seg, true);
            return;
        }
        const sel = document.getElementById("caminoVelocidad");
        Player.velocidad = Math.max(1, parseInt(sel ? sel.value : "10", 10) || 10);
    }

    /* ------------------------------------------------------------------ */
    /* Vistas 2D / 3D                                                      */
    /* ------------------------------------------------------------------ */
    function PlayerAplicarVistaClases(v) {
        vistaPlayer = (v === "3d") ? "3d" : "2d";
        Player.vista = vistaPlayer;
        const w2 = document.getElementById("camino2dWrap");
        const w3 = document.getElementById("camino3dWrap");
        if (w2) w2.classList.toggle("hidden", vistaPlayer !== "2d");
        if (w3) w3.classList.toggle("hidden", vistaPlayer !== "3d");
        const b2 = document.getElementById("caminoVista2d");
        const b3 = document.getElementById("caminoVista3d");
        if (b2) {
            b2.classList.toggle("bg-theme-1", vistaPlayer === "2d");
            b2.classList.toggle("bg-theme-2", vistaPlayer !== "2d");
            b2.setAttribute("aria-pressed", vistaPlayer === "2d" ? "true" : "false");
        }
        if (b3) {
            b3.classList.toggle("bg-theme-1", vistaPlayer === "3d");
            b3.classList.toggle("bg-theme-2", vistaPlayer !== "3d");
            b3.setAttribute("aria-pressed", vistaPlayer === "3d" ? "true" : "false");
        }
    }

    function PlayerForzarVista2D(mensaje) {
        PlayerAplicarVistaClases("2d");
        const msg = document.getElementById("camino3dMsg");
        if (msg) msg.textContent = mensaje || "";
        PlayerRender();
    }

    async function PlayerMostrar3D() {
        if (!Player.ruta) return false;
        const solicitud = Player.solicitud;
        const msg = document.getElementById("camino3dMsg");
        if (msg) msg.textContent = "Cargando maqueta 3D…";
        if (!window.RF3D || typeof window.RF3D.mostrar !== "function") {
            if (msg) msg.textContent = "El reproductor 3D no está disponible (se usa el plano 2D).";
            return false;
        }
        try {
            const ok = await window.RF3D.mostrar(Player.ruta, {
                eventos: Player.eventos,
                t: Player.tReal,
                seleccion: Player.eventoActivo,
            });
            if (solicitud !== Player.solicitud) return false;
            if (!ok) return false;
            if (msg) {
                const r3 = Player.ruta.ruta3d;
                if (r3 && Number(r3.sin_trazar) > 0) {
                    const n = Number(r3.sin_trazar);
                    msg.textContent = "Tramo sin trayecto configurado: " + n
                        + (n === 1 ? " tramo" : " tramos") + " (línea discontinua).";
                } else {
                    msg.textContent = "";
                }
            }
            if (window.RF3D.seleccionar) window.RF3D.seleccionar(Player.eventoActivo);
            if (window.RF3D.setT) window.RF3D.setT(Player.tReal);
            return true;
        } catch (e) {
            if (msg) msg.textContent = "No se pudo cargar la maqueta 3D: " + (e && e.message ? e.message : e);
            return false;
        }
    }

    function PlayerVista(v) {
        if (v === "3d") {
            if (!Player.ruta) return;
            PlayerAplicarVistaClases("3d");
            PlayerMostrar3D().then(function (ok) {
                if (!ok) {
                    const msg = document.getElementById("camino3dMsg");
                    const texto = msg && msg.textContent ? msg.textContent
                        : "Este local no tiene maqueta 3D (se muestra el plano 2D).";
                    PlayerAplicarVistaClases("2d");
                    if (msg) msg.textContent = texto;
                    PlayerRender();
                }
            });
        } else {
            PlayerAplicarVistaClases("2d");
            PlayerActualizarUI();
            PlayerRender();
        }
    }

    /* ------------------------------------------------------------------ */
    /* Estados de carga / error y apertura del modal                       */
    /* ------------------------------------------------------------------ */
    function PlayerAbrirModal() {
        const modal = document.getElementById("basic-modal-preview");
        if (!modal) return;
        if (modal.classList.contains("show")) return;
        let trigger = document.getElementById("basic-modal-preview-trigger");
        if (!trigger) {
            trigger = document.createElement("a");
            trigger.id = "basic-modal-preview-trigger";
            trigger.href = "javascript:;";
            trigger.setAttribute("data-toggle", "modal");
            trigger.setAttribute("data-target", "#basic-modal-preview");
            trigger.style.display = "none";
            document.body.appendChild(trigger);
        }
        try { trigger.click(); } catch (e) { /* sin plugin de modal */ }
    }

    function PlayerMostrarCargando() {
        PlayerPausar();
        Player.ruta = null;
        Player.eventos = [];
        Player.path2d = [];
        Player.marcadores2d = [];
        Player.eventoActivo = -1;
        Player.tInicio = 0;
        Player.tFin = 0;
        Player.tReal = 0;
        Player.ultPos2D = null;
        Player.fase = 0;
        const titulo = document.getElementById("caminoTitulo");
        if (titulo) titulo.textContent = RF_CAMINO_PERSONA;
        const meta = document.getElementById("caminoMeta");
        if (meta) vaciar(meta);
        const panel = document.getElementById("caminoPanel");
        if (panel) {
            panel.classList.add("camino-panel");
            vaciar(panel);
            panel.appendChild(crearEl("div", "camino-panel__estado", "Cargando ruta…"));
        }
        const pasos = document.getElementById("caminoPasos");
        if (pasos) vaciar(pasos);
        const ticks = document.getElementById("caminoTicks");
        if (ticks) vaciar(ticks);
        const msg = document.getElementById("camino3dMsg");
        if (msg) msg.textContent = "Cargando ruta…";
        if (window.RF3D && typeof window.RF3D.limpiar === "function") window.RF3D.limpiar();
        Player.lineasPlano = LINEAS_PLANO || [];
        PlayerAplicarVistaClases("2d");
        if (Player.canvas) {
            PlayerPintarBase();
            PlayerRender();
        }
    }

    function PlayerMostrarError(msg) {
        PlayerPausar();
        Player.ruta = null;
        Player.eventos = [];
        Player.path2d = [];
        Player.marcadores2d = [];
        Player.eventoActivo = -1;
        Player.ultPos2D = null;
        Player.solicitud++;
        const noEncontrada = String(msg || "").toLowerCase().indexOf("no encontrada") >= 0;
        const titulo = document.getElementById("caminoTitulo");
        if (titulo) titulo.textContent = noEncontrada ? "Ruta no encontrada" : "No se pudo cargar la ruta";
        const meta = document.getElementById("caminoMeta");
        if (meta) vaciar(meta);
        const panel = document.getElementById("caminoPanel");
        if (panel) {
            panel.classList.add("camino-panel");
            vaciar(panel);
            panel.appendChild(crearEl("div", "camino-panel__estado camino-panel__estado--error",
                noEncontrada ? "No se encontró la ruta solicitada." : ("No se pudo cargar la ruta: " + (msg || "error"))));
        }
        const pasos = document.getElementById("caminoPasos");
        if (pasos) vaciar(pasos);
        const ticks = document.getElementById("caminoTicks");
        if (ticks) vaciar(ticks);
        const msg3d = document.getElementById("camino3dMsg");
        if (msg3d) msg3d.textContent = "";
        if (window.RF3D && typeof window.RF3D.limpiar === "function") window.RF3D.limpiar();
        Player.lineasPlano = LINEAS_PLANO || [];
        PlayerAplicarVistaClases("2d");
        if (Player.canvas) {
            PlayerPintarBase();
            PlayerRender();
        }
        PlayerActualizarUI();
        const texto = RF_CAMINO_ERROR + (msg || "error");
        if (typeof rfToast === "function") rfToast(texto, "err");
    }

    /* ------------------------------------------------------------------ */
    /* Carga de datos (a=6 / a=7)                                          */
    /* ------------------------------------------------------------------ */
    function PlayerCargar(data, opciones) {
        opciones = opciones || {};
        PlayerPausar();
        Player.ruta = data.ruta;
        Player.eventos = Array.isArray(data.ruta.eventos) ? data.ruta.eventos : [];
        Player.lineasPlano = (Array.isArray(data.lineas_plano) && data.lineas_plano.length)
            ? data.lineas_plano
            : (LINEAS_PLANO || []);

        const rango = PlayerRangoTiempo(Player.ruta, Player.eventos);
        Player.tInicio = rango.ini;
        Player.tFin = rango.fin;
        Player.tReal = Player.tInicio;
        Player.eventoActivo = -1;
        Player.ultPos2D = null;
        Player.fase = 0;
        PlayerVelocidadInicial();

        PlayerConstruirDatos2D(Player.ruta);

        // Evidencia concreta (a=7): saltar a su instante y seleccionarla.
        let idxInicial = -1;
        const evidencia = opciones.evidencia || data.evidencia || null;
        if (evidencia && Number(evidencia.indice) >= 0) {
            const ev = Player.eventos[Number(evidencia.indice)];
            let tEv = PlayerEpoch(evidencia.instante);
            if (tEv === null && ev) tEv = PlayerInicioEvento(ev);
            if (tEv !== null) {
                Player.tReal = Math.max(Player.tInicio, Math.min(Player.tFin, tEv));
            }
            idxInicial = PlayerIndiceEventoActual(Player.eventos, Player.tReal);
            if (idxInicial < 0 || (String(evidencia.tipo || "") === "cruce" && Number(evidencia.indice) !== idxInicial)) {
                idxInicial = Number(evidencia.indice);
            }
        }
        if (idxInicial < 0) idxInicial = PlayerIndiceEventoActual(Player.eventos, Player.tReal);

        PlayerPintarBase();
        PlayerRenderCabecera(Player.ruta);
        PlayerRenderPanel(Player.ruta);
        PlayerRenderLeyenda();
        PlayerRenderTicks();

        if (idxInicial >= 0) PlayerMarcarActivo(idxInicial, { scroll: true, forzar: true });
        PlayerActualizarUI();

        const ruta3d = Player.ruta.ruta3d;
        const tieneCamino3d = !!(ruta3d && Array.isArray(ruta3d.camino) && ruta3d.camino.length > 0);
        const sinMaqueta = (ruta3d === null || ruta3d === undefined);

        if (tieneCamino3d) {
            PlayerAplicarVistaClases("3d");
            const solicitud = Player.solicitud;
            PlayerMostrar3D().then(function (ok) {
                if (!ok && solicitud === Player.solicitud) {
                    const msg = document.getElementById("camino3dMsg");
                    const texto = msg && msg.textContent ? msg.textContent
                        : (sinMaqueta ? "Este local no tiene maqueta 3D (se muestra el plano 2D)."
                            : "Esta ruta no tiene trayecto 3D (se muestra el plano 2D).");
                    PlayerAplicarVistaClases("2d");
                    if (msg) msg.textContent = texto;
                    PlayerRender();
                }
            });
        } else {
            const aviso = sinMaqueta
                ? "Este local no tiene maqueta 3D (se muestra el plano 2D)."
                : "Esta ruta no tiene trayecto 3D (se muestra el plano 2D).";
            PlayerAplicarVistaClases("2d");
            const msg = document.getElementById("camino3dMsg");
            if (msg) msg.textContent = aviso;
        }

        PlayerRender();
    }

    function PlayerCargarDesde(url, opciones) {
        const solicitud = ++Player.solicitud;
        PlayerAbrirModal();
        PlayerMostrarCargando();
        return fetch(url, { credentials: "same-origin", cache: "no-store" })
            .then(function (res) {
                return res.json().catch(function () { return {}; }).then(function (data) {
                    if (solicitud !== Player.solicitud) return null;
                    if (!res.ok || !data || !data.ok || !data.ruta) {
                        const msg = (data && data.error)
                            ? String(data.error)
                            : (res.status === 404 ? "ruta no encontrada" : "HTTP " + res.status);
                        throw new Error(msg);
                    }
                    PlayerCargar(data, Object.assign({}, opciones || {}, data.evidencia ? { evidencia: data.evidencia } : {}));
                    return true;
                });
            })
            .catch(function (err) {
                if (solicitud !== Player.solicitud) return false;
                PlayerMostrarError(err && err.message ? err.message : "error");
                return false;
            });
    }

    function abrirRuta(rutaId, opciones) {
        const id = parseInt(rutaId, 10) || 0;
        if (id <= 0) {
            PlayerAbrirModal();
            PlayerMostrarError("ruta no encontrada");
            return Promise.resolve(false);
        }
        return PlayerCargarDesde(RF_AJAX_RUTAS + "?a=6&ruta_id=" + encodeURIComponent(String(id)), opciones || {});
    }

    function abrirRutaDeEvidencia(opts) {
        opts = opts || {};
        let qs = "";
        if (opts.estancia_id) {
            qs = "estancia_id=" + encodeURIComponent(String(parseInt(opts.estancia_id, 10) || 0));
        } else if (opts.cruce_id) {
            qs = "tipo=cruce&cruce_id=" + encodeURIComponent(String(parseInt(opts.cruce_id, 10) || 0));
        } else if (opts.tipo === "cruce" && opts.id) {
            qs = "tipo=cruce&cruce_id=" + encodeURIComponent(String(parseInt(opts.id, 10) || 0));
        } else if (opts.id) {
            qs = "estancia_id=" + encodeURIComponent(String(parseInt(opts.id, 10) || 0));
        } else {
            PlayerAbrirModal();
            PlayerMostrarError("evidencia inválida");
            return Promise.resolve(false);
        }
        return PlayerCargarDesde(RF_AJAX_RUTAS + "?a=7&" + qs, opts);
    }

    /* ------------------------------------------------------------------ */
    /* Avatar (compatibilidad; el monigote ya no usa imagen)               */
    /* ------------------------------------------------------------------ */
    function PlayerRegenerarAvatar() {
        if (!Player.ruta || !Player.ruta.persona) return;
        const personaId = Player.ruta.persona.id;
        if (!personaId) return;
        if (typeof rfToast === "function") rfToast("Generando avatar…", "ok");
        fetch(RF_AJAX_RUTAS + "?a=4", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ persona_id: personaId })
        })
            .then(function (res) { return res.json(); })
            .then(function (data) {
                if (typeof rfToast === "function") {
                    rfToast(data && data.ok ? "Avatar actualizado." : "No se pudo generar el avatar.", data && data.ok ? "ok" : "err");
                }
            })
            .catch(function () {});
    }

    /* ------------------------------------------------------------------ */
    /* Inicialización y deep-links                                         */
    /* ------------------------------------------------------------------ */
    function PlayerObservarCierreModal() {
        const modal = document.getElementById("basic-modal-preview");
        if (!modal || !window.MutationObserver) return;
        let visible = modal.classList.contains("show");
        const obs = new MutationObserver(function () {
            const ahora = modal.classList.contains("show");
            if (visible && !ahora) PlayerPausar();
            visible = ahora;
        });
        obs.observe(modal, { attributes: true, attributeFilter: ["class"] });
    }

    function PlayerInit() {
        const canvas = document.getElementById("canvasID");
        if (canvas) {
            Player.canvas = canvas;
            Player.ctx = canvas.getContext("2d");
            PlayerPintarBase();
        }
        if (PLANO_URL && !planoImage) {
            planoImage = new Image();
            planoImage.onload = function () {
                PlayerPintarBase();
                PlayerRender();
            };
            planoImage.onerror = function () {
                PlayerPintarBase();
                PlayerRender();
            };
            planoImage.src = PLANO_URL;
        }
        PlayerObservarCierreModal();

        // Deep-links: ruta_id / estancia_id (+ cruce_id). persona_id solo filtra.
        const params = new URLSearchParams(window.location.search);
        const rutaId = params.get("ruta_id");
        const estanciaId = params.get("estancia_id");
        const cruceId = params.get("cruce_id");
        if (rutaId && /^\d+$/.test(rutaId)) {
            abrirRuta(parseInt(rutaId, 10));
        } else if (estanciaId && /^\d+$/.test(estanciaId)) {
            abrirRutaDeEvidencia({ estancia_id: parseInt(estanciaId, 10) });
        } else if (cruceId && /^\d+$/.test(cruceId)) {
            abrirRutaDeEvidencia({ cruce_id: parseInt(cruceId, 10) });
        }
    }

    /* API global */
    window.buscar = buscar;
    window.abrirRuta = abrirRuta;
    window.abrirRutaDeEvidencia = abrirRutaDeEvidencia;
    window.PlayerVista = PlayerVista;
    window.PlayerToggle = PlayerToggle;
    window.PlayerPlay = PlayerPlay;
    window.PlayerPausar = PlayerPausar;
    window.PlayerReiniciar = PlayerReiniciar;
    window.PlayerScrub = PlayerScrub;
    window.PlayerVelocidad = PlayerVelocidad;
    window.PlayerObjetivo = PlayerObjetivo;
    window.PlayerEventoAnterior = PlayerEventoAnterior;
    window.PlayerEventoSiguiente = PlayerEventoSiguiente;
    window.PlayerSeleccionarEvento = PlayerSeleccionarEvento;
    window.PlayerRegenerarAvatar = PlayerRegenerarAvatar;

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", PlayerInit);
    } else {
        PlayerInit();
    }
})();
</script>

<!-- Reproductor 3D del camino (maqueta three.js). Carga diferida al mostrar 3D. -->
<script type="importmap">
{
  "imports": {
    "three": "./files/three/three.module.js",
    "three/addons/": "./files/three/addons/"
  }
}
</script>
<script type="module">
import { crearVisor } from './pages/config/plano3d/viewer.js';
import { crearReproductorRuta } from './pages/config/plano3d/reproductor_ruta.js';

const RF = { visor: null, rep: null, maqueta: null, montado: false, asegurando: null, ruta: null, t: 0, sel: -1 };

async function asegurar() {
  if (RF.montado) return true;
  if (RF.asegurando) return RF.asegurando;
  const cont = document.getElementById('camino3dWrap');
  const msg = document.getElementById('camino3dMsg');
  if (!cont) return false;
  RF.asegurando = (async () => {
    try {
      const ajaxBase = window.RF_AJAX_RUTAS || 'pages/rutas/acciones_ajax.php';
      const r = await fetch(ajaxBase + '?a=5', { cache: 'no-store', credentials: 'same-origin' });
      const d = await r.json();
      if (!d || !d.ok || !d.maqueta) {
        if (msg) msg.textContent = 'Este local no tiene maqueta 3D (se usa el plano 2D).';
        return false;
      }
      RF.maqueta = d.maqueta;
      cont.innerHTML = '';
      RF.visor = crearVisor(cont, d.maqueta, {});
      RF.rep = crearReproductorRuta(RF.visor);
      RF.montado = true;
      if (msg) msg.textContent = '';
      return true;
    } catch (e) {
      if (msg) msg.textContent = 'No se pudo cargar la maqueta 3D: ' + (e && e.message ? e.message : e);
      return false;
    } finally {
      RF.asegurando = null;
    }
  })();
  return RF.asegurando;
}

window.RF3D = {
  activo: () => !!(RF.rep && RF.rep.activo && RF.rep.activo()),
  setT: (t) => {
    RF.t = t;
    if (RF.rep && RF.rep.activo && RF.rep.activo()) RF.rep.setT(t);
  },
  seleccionar: (idx) => {
    RF.sel = idx;
    if (RF.rep) return RF.rep.seleccionar(idx);
    return false;
  },
  enfocar: () => { if (RF.rep) RF.rep.enfocar(); },
  async mostrar(ruta, opciones) {
    const opts = opciones || {};
    const msg = document.getElementById('camino3dMsg');
    RF.ruta = ruta || null;
    RF.t = (typeof opts.t === 'number') ? opts.t : RF.t;
    RF.sel = (opts.seleccion !== undefined && opts.seleccion !== null) ? opts.seleccion : RF.sel;
    if (!ruta || !ruta.ruta3d || !Array.isArray(ruta.ruta3d.camino) || !ruta.ruta3d.camino.length) {
      if (msg) {
        msg.textContent = (ruta && (ruta.ruta3d === null || ruta.ruta3d === undefined))
          ? 'Este local no tiene maqueta 3D (se usa el plano 2D).'
          : 'Esta ruta no tiene trayecto 3D (se usa el plano 2D).';
      }
      return false;
    }
    const okM = await asegurar();
    if (!okM || !RF.rep) return false;
    const ok = RF.rep.cargar(ruta.ruta3d, {
      eventos: Array.isArray(opts.eventos) ? opts.eventos : (ruta.eventos || []),
    });
    if (!ok) {
      if (msg) msg.textContent = 'No se pudo dibujar el recorrido 3D (se usa el plano 2D).';
      return false;
    }
    RF.rep.enfocar();
    RF.rep.setT(RF.t);
    if (RF.sel !== undefined && RF.sel !== null) RF.rep.seleccionar(RF.sel);
    // El modal se muestra 200 ms después (plugin de modal): al abrirse cambia
    // el tamaño del contenedor y el visor debe recalcular su lienzo.
    setTimeout(() => { try { window.dispatchEvent(new Event('resize')); } catch (e) {} }, 280);
    return true;
  },
  limpiar() {
    if (RF.rep && RF.rep.dispose) RF.rep.dispose();
    RF.ruta = null;
  },
  dispose() {
    if (RF.rep && RF.rep.dispose) RF.rep.dispose();
    if (RF.visor && RF.visor.dispose) RF.visor.dispose();
    RF.rep = null;
    RF.visor = null;
    RF.montado = false;
    RF.ruta = null;
  },
};
</script>
