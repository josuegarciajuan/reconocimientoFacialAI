/* ============================================================
   Barad-dûr · UI común (secciones) — helper responsivo global
   Requiere jQuery (cargado en el layout) y el plugin de modales
   de Midone (app.js). Patrones:
   - rfToast(msg, tipo)            feedback visual no invasivo
   - rfLightbox(url, titulo)       visor de imagen (lightbox)
   - rfCamModal(id, urlStream, urlSnapshot, titulo)  modal de stream MJPEG
   - rfRefrescarSnapshots()        refresco periódico de snapshots
   ============================================================ */

(function (win, doc, $) {
  "use strict";

  /* ------------------------------------------------------------------ */
  /* Apertura de modales Midone                                          */
  /* El plugin de modales vive en el jQuery interno del bundle app.js y   */
  /* se engancha por delegación en body (a[data-toggle="modal"]).        */
  /* El panel carga además un jQuery 1.4.4 global SIN el plugin, así que  */
  /* en lugar de $().modal('show') reutilizamos el mecanismo de la app:   */
  /* un disparador <a data-toggle="modal" data-target="#id"> clicado.     */
  /* ------------------------------------------------------------------ */
  function rfAbrirModal(id) {
    var modal = doc.getElementById(id);
    if (!modal) {
      return;
    }
    var trigger = doc.getElementById(id + "-trigger");
    if (!trigger) {
      trigger = doc.createElement("a");
      trigger.id = id + "-trigger";
      trigger.href = "javascript:;";
      trigger.setAttribute("data-toggle", "modal");
      trigger.setAttribute("data-target", "#" + id);
      trigger.style.display = "none";
      doc.body.appendChild(trigger);
    }
    try {
      trigger.click();
    } catch (e) {
      /* nada que hacer si el mecanismo de la app no está disponible */
    }
  }

  /* ------------------------------------------------------------------ */
  /* Toast minimalista (top-right, auto-dismiss)                         */
  /* ------------------------------------------------------------------ */
  var toastTimer = null;

  function rfToast(mensaje, tipo) {
    tipo = tipo || "ok";
    var toast = doc.getElementById("rf-toast");
    if (!toast) {
      toast = doc.createElement("div");
      toast.id = "rf-toast";
      toast.className = "rf-toast";
      toast.innerHTML =
        '<span class="rf-toast__icon">' +
        '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">' +
        '<polyline points="20 6 9 17 4 12"></polyline></svg></span>' +
        '<span class="rf-toast__msg"></span>';
      doc.body.appendChild(toast);
    }
    toast.className = "rf-toast rf-toast--" + tipo;
    toast.querySelector(".rf-toast__msg").textContent = mensaje;
    // forzar reflow para reiniciar la transición
    void toast.offsetWidth;
    toast.classList.add("rf-toast--show");
    if (toastTimer) {
      clearTimeout(toastTimer);
    }
    toastTimer = setTimeout(function () {
      toast.classList.remove("rf-toast--show");
    }, 2600);
  }

  /* ------------------------------------------------------------------ */
  /* Lightbox: modal Midone con imagen a pantalla (max 72vh)             */
  /* ------------------------------------------------------------------ */
  function rfLightbox(url, titulo) {
    titulo = titulo || "Imagen";
    var modal = doc.getElementById("rf-lightbox-modal");
    if (!modal) {
      modal = doc.createElement("div");
      modal.id = "rf-lightbox-modal";
      modal.className = "modal";
      modal.setAttribute("role", "dialog");
      modal.setAttribute("aria-modal", "true");
      modal.innerHTML =
        '<div class="modal__content box p-5">' +
        '<div class="flex items-center mb-4">' +
        '<h3 class="media-modal__title mr-auto truncate"></h3>' +
        '<a href="javascript:;" data-dismiss="modal" class="button button--sm text-white bg-theme-6 ml-3">Cerrar</a>' +
        "</div>" +
        '<img class="media-modal__img" alt="" src="">' +
        "</div>";
      doc.body.appendChild(modal);
    }
    modal.querySelector(".media-modal__title").textContent = titulo;
    var img = modal.querySelector(".media-modal__img");
    img.setAttribute("alt", titulo);
    img.src = url;
    // Auto-zoom hacia la cara: las fotos de caras_procesadas llevan la cara
    // centrada (recorte simétrico + SR), así que el modo cover las amplía.
    if (url.indexOf("caras_procesadas/") !== -1) {
      img.classList.add("media-modal__img--zoom");
    } else {
      img.classList.remove("media-modal__img--zoom");
    }
    rfAbrirModal(modal.id);
  }

  /* ------------------------------------------------------------------ */
  /* Modal de cámara: stream MJPEG con fallback a snapshot               */
  /* ------------------------------------------------------------------ */

  /* 1x1 transparente: al cerrar el modal se apunta aquí para abortar la
     conexión multipart/x-mixed-replace del stream. */
  var RF_IMG_VACIO =
    "data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw==";

  /* Corta el stream del modal (sin tocar los handlers del siguiente open). */
  function rfPararStreamCamara(modal) {
    if (!modal) {
      return;
    }
    var im = modal.querySelector(".live-modal__img");
    if (!im) {
      return;
    }
    im.onload = null;
    im.onerror = null;
    im.src = RF_IMG_VACIO;
  }

  /* Dibuja las líneas activas sobre la imagen del stream. El recuadro del
     canvas se ajusta al área realmente ocupada por la imagen (object-fit:
     contain) para que las líneas no se desalineen por el letterbox. */
  function rfLiveDibujar(modal) {
    var st = modal._rfLines;
    var img = modal.querySelector(".live-modal__img");
    var canvas = modal.querySelector(".live-modal__lines");
    if (!st || !st.on || !st.data || !img || !canvas) {
      return;
    }
    var boxW = img.clientWidth, boxH = img.clientHeight;
    if (!boxW || !boxH) {
      return;
    }
    var estado = st.data;
    var iw = img.naturalWidth || estado.canvas.w;
    var ih = img.naturalHeight || estado.canvas.h;
    var escala = Math.min(boxW / iw, boxH / ih);
    var dw = Math.max(1, Math.round(iw * escala));
    var dh = Math.max(1, Math.round(ih * escala));
    canvas.style.left = Math.round((boxW - dw) / 2) + "px";
    canvas.style.top = Math.round((boxH - dh) / 2) + "px";
    canvas.style.width = dw + "px";
    canvas.style.height = dh + "px";
    canvas.width = dw;
    canvas.height = dh;

    var ctx = canvas.getContext("2d");
    ctx.clearRect(0, 0, dw, dh);
    var sx = dw / estado.canvas.w;
    var sy = dh / estado.canvas.h;
    ctx.lineWidth = Math.max(1.5, dw / 480);
    ctx.font = Math.max(10, Math.round(dh / 40)) + "px sans-serif";
    ctx.textBaseline = "bottom";

    estado.lineas.forEach(function (l) {
      ctx.strokeStyle = "#ff5a1f";
      ctx.fillStyle = "#ffd07a";
      ctx.beginPath();
      ctx.moveTo(l.x1 * sx, l.y1 * sy);
      ctx.lineTo(l.x2 * sx, l.y2 * sy);
      ctx.stroke();
      [ [l.x1, l.y1], [l.x2, l.y2] ].forEach(function (p) {
        ctx.beginPath();
        ctx.arc(p[0] * sx, p[1] * sy, Math.max(2.5, dw / 260), 0, Math.PI * 2);
        ctx.fill();
      });
      if (l.nombre) {
        ctx.fillText(l.nombre, l.x1 * sx + 4, l.y1 * sy - 4);
      }
    });
  }

  /* Carga (si hace falta) las líneas de la cámara activa y las pinta. */
  function rfLiveCargarLineas(modal) {
    var st = modal._rfLines;
    if (!st || !st.on) {
      return;
    }
    if (st.data && st.loadedCam === st.camId) {
      rfLiveDibujar(modal);
      return;
    }
    fetch("pages/camaras/lineas_ajax.php?camara=" + encodeURIComponent(st.camId), {
      credentials: "same-origin"
    })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (j && j.ok) {
          st.data = j;
          st.loadedCam = st.camId;
          rfLiveDibujar(modal);
        }
      })
      .catch(function () { /* sin líneas si falla la consulta */ });
  }

  function rfCamModal(id, streamUrl, snapshotUrl, titulo) {
    titulo = titulo || "Cámara";
    var modal = doc.getElementById("rf-cam-modal");
    if (!modal) {
      modal = doc.createElement("div");
      modal.id = "rf-cam-modal";
      modal.className = "modal";
      modal.setAttribute("role", "dialog");
      modal.setAttribute("aria-modal", "true");
      modal.innerHTML =
        '<div class="modal__content box p-4 sm:p-5">' +
        '<div class="flex items-center mb-4">' +
        '<span class="live-dot" aria-hidden="true"></span>' +
        '<h3 class="media-modal__title mr-auto truncate"></h3>' +
        '<a href="javascript:;" data-dismiss="modal" class="button button--sm text-white bg-theme-6 ml-3">Cerrar</a>' +
        "</div>" +
        '<div class="live-modal__stage">' +
        '<img class="live-modal__img" alt="">' +
        '<canvas class="live-modal__lines" aria-hidden="true" style="display:none"></canvas>' +
        '<button type="button" class="live-modal__lines-toggle" aria-pressed="false" title="Mostrar u ocultar las líneas dibujadas de esta cámara">Líneas</button>' +
        "</div>" +
        '<div class="stream-detail__meta">' +
        '<span class="text-xs text-gray-500 dark:text-gray-600">Stream en directo (MJPEG)</span>' +
        '<span class="ml-auto text-xs" id="rf-cam-hint"></span>' +
        "</div>" +
        "</div>";
      doc.body.appendChild(modal);

      modal._rfLines = { on: false, data: null, camId: 0, loadedCam: 0 };

      /* Botón de esquina: activa/desactiva el overlay de líneas. */
      var toggle = modal.querySelector(".live-modal__lines-toggle");
      var canvas = modal.querySelector(".live-modal__lines");
      toggle.addEventListener("click", function () {
        var st = modal._rfLines;
        st.on = !st.on;
        toggle.setAttribute("aria-pressed", st.on ? "true" : "false");
        toggle.classList.toggle("is-on", st.on);
        canvas.style.display = st.on ? "block" : "none";
        if (st.on) {
          rfLiveCargarLineas(modal);
        }
      });

      win.addEventListener("resize", function () { rfLiveDibujar(modal); });

      /* Al cerrar (botón, clic fuera o Escape) se corta el MJPEG: si no, el
         <img> oculto seguía suscrito al ffmpeg de rf-live y podía pintar
         frames de la cámara anterior al abrir otra. Además libera el ffmpeg.
         OJO: show() añade 'overflow-y-auto' ANTES de 'show' (que llega con
         200 ms), así que solo cortamos en la transición visible->oculto; si no,
         matábamos el stream recién asignado y el modal quedaba en negro. */
      if (win.MutationObserver) {
        var estabaVisible = false;
        var obs = new win.MutationObserver(function () {
          var visible = modal.classList.contains("show");
          if (estabaVisible && !visible) {
            rfPararStreamCamara(modal);
          }
          estabaVisible = visible;
        });
        obs.observe(modal, { attributes: true, attributeFilter: ["class"] });
      }
    }

    modal.querySelector(".media-modal__title").textContent = titulo;
    var hint = doc.getElementById("rf-cam-hint");
    if (hint) {
      hint.textContent = "";
    }

    if (!modal._rfLines) {
      modal._rfLines = { on: false, data: null, camId: 0, loadedCam: 0 };
    }
    /* Nueva cámara: si las líneas eran de otra, se recargan al volver a pulsar. */
    if (modal._rfLines.camId !== id) {
      modal._rfLines.data = null;
      modal._rfLines.loadedCam = 0;
    }
    modal._rfLines.camId = id;

    /* <img> NUEVO por apertura: reasignar src sobre el mismo nodo dejaba viva
       la conexión multipart anterior en varios navegadores (se veía otra
       cámara, distinta en cada clic). Reemplazarlo garantiza el aborto. */
    var stage = modal.querySelector(".live-modal__stage");
    var viejo = stage.querySelector(".live-modal__img");
    var img = doc.createElement("img");
    img.className = "live-modal__img";
    img.setAttribute("alt", titulo);
    if (viejo && viejo.parentNode) {
      rfPararStreamCamara(modal);
      viejo.parentNode.replaceChild(img, viejo);
    } else {
      stage.insertBefore(img, stage.firstChild);
    }

    img.addEventListener("load", function () { rfLiveDibujar(modal); });

    img.onerror = function () {
      // El stream no está disponible: caer al último snapshot
      img.onerror = null;
      img.src = snapshotUrl;
      if (hint) {
        hint.textContent = "Sin stream: mostrando último snapshot";
      }
    };
    // Cache-buster: evita reutilizar una respuesta multipart anterior.
    img.src = streamUrl + (streamUrl.indexOf("?") === -1 ? "?" : "&") + "_=" + Date.now();

    rfAbrirModal(modal.id);

    /* Si el usuario dejó las líneas activas, se repintan para la nueva cámara. */
    if (modal._rfLines.on) {
      var canvas = modal.querySelector(".live-modal__lines");
      if (canvas) { canvas.style.display = "block"; }
      rfLiveCargarLineas(modal);
    }
  }

  /* ------------------------------------------------------------------ */
  /* Modal de vídeo: reproducción de un vídeo de movimiento (MP4 H.264)  */
  /* rfVideoModal(id, url, poster, titulo, personaId, personaNombre)     */
  /*   - url:    video.php?id=<id> (stream con Range)                    */
  /*   - poster: video.php?id=<id>&poster=1 (miniatura, opcional)        */
  /*   - personaId/personaNombre: si el vídeo está vinculado a una       */
  /*     persona, se muestra su enlace en el pie del modal (vínculo      */
  /*     automático vídeos ↔ personas).                                  */
  /* ------------------------------------------------------------------ */
  function rfVideoModal(id, url, poster, titulo, personaId, personaNombre) {
    titulo = titulo || "Vídeo";
    var modal = doc.getElementById("rf-video-modal");
    if (!modal) {
      modal = doc.createElement("div");
      modal.id = "rf-video-modal";
      modal.className = "modal";
      modal.setAttribute("role", "dialog");
      modal.setAttribute("aria-modal", "true");
      modal.innerHTML =
        '<div class="modal__content box p-4 sm:p-5">' +
        '<div class="flex items-center mb-4">' +
        '<h3 class="media-modal__title mr-auto truncate"></h3>' +
        '<a href="javascript:;" data-dismiss="modal" class="button button--sm text-white bg-theme-6 ml-3">Cerrar</a>' +
        "</div>" +
        '<video class="rf-video-modal__player" controls autoplay playsinline preload="metadata"></video>' +
        '<div class="rf-video-modal__personas mt-3 text-sm"></div>' +
        "</div>";
      doc.body.appendChild(modal);
    }
    modal.querySelector(".media-modal__title").textContent = titulo;
    var video = modal.querySelector(".rf-video-modal__player");
    video.poster = poster || "";
    video.innerHTML =
      '<source src="' + url + '" type="video/mp4">' +
      "Tu navegador no soporta la etiqueta de video.";
    video.load();
    var pie = modal.querySelector(".rf-video-modal__personas");
    if (pie) {
      if (personaId) {
        var nombre = personaNombre || "persona " + personaId;
        pie.innerHTML =
          '<a href="?page=visitantes&mode=editar&id=' + personaId +
          '" class="inline-flex items-center gap-1 text-theme-1 font-medium hover:underline">' +
          "👤 Ver persona: " + nombre + "</a>";
      } else {
        pie.innerHTML = "";
      }
    }
    rfAbrirModal(modal.id);
  }

  /* ------------------------------------------------------------------ */
  /* Refresco de snapshots por mtime (sin re-descargar lo que no cambia)  */
  /* Sondea estado_ajax.php y solo re-apunta el src de la tarjeta cuyo    */
  /* snapshot cambió, con ?v=<mtime> (URL cacheable). Si nada cambió, no  */
  /* se transfiere ninguna imagen.                                        */
  /* ------------------------------------------------------------------ */
  function rfRefrescarSnapshots(intervaloMs) {
    intervaloMs = intervaloMs || 5000;
    var endpoint = "pages/camaras/estado_ajax.php";
    var inicio = Date.now();
    var GRACIA_MS = 20000;

    function ids() {
      var out = [];
      doc.querySelectorAll(".cam-card[data-camara-id]").forEach(function (card) {
        var id = card.getAttribute("data-camara-id");
        if (id) { out.push(id); }
      });
      return out;
    }

    function aplicarMtime(mapa) {
      doc.querySelectorAll(".cam-card__img[data-snapshot]").forEach(function (img) {
        var card = img.closest(".cam-card");
        var id = card ? card.getAttribute("data-camara-id") : null;
        if (!id || !mapa || mapa[id] === undefined) { return; }
        var mtime = String(mapa[id]);
        if (mtime === (img.getAttribute("data-v") || "")) { return; }
        var media = img.closest(".cam-card__media");
        if (media) { media.classList.add("cam-card__media--loading"); }
        img.onload = function () {
          if (media) { media.classList.remove("cam-card__media--loading"); }
        };
        img.src = img.getAttribute("data-snapshot") + "?v=" + mtime;
        img.setAttribute("data-v", mtime);
      });
    }

    function botonReintentar(card, media) {
      var btn = card.querySelector(".cam-card__retry");
      if (btn) { return btn; }
      /* La tarjeta ya es un <button>: el reintento va como span con rol de
         botón para no anidar elementos interactivos. */
      btn = doc.createElement("span");
      btn.className = "cam-card__retry";
      btn.setAttribute("role", "button");
      btn.setAttribute("tabindex", "0");
      btn.textContent = "Reintentar";
      function lanzar(ev) {
        ev.preventDefault();
        ev.stopPropagation();
        var id = card.getAttribute("data-camara-id");
        btn.classList.add("is-busy");
        btn.textContent = "Reintentando…";
        fetch("pages/camaras/refrescar_ajax.php?camara=" + encodeURIComponent(id), {
          credentials: "same-origin"
        }).catch(function () {}).then(function () {
          btn.classList.remove("is-busy");
          btn.textContent = "Reintentar";
        });
      }
      btn.addEventListener("click", lanzar);
      btn.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter" || ev.key === " ") { lanzar(ev); }
      });
      (media || card).appendChild(btn);
      return btn;
    }

    function aplicarEstado(estado) {
      Object.keys(estado || {}).forEach(function (id) {
        var card = doc.querySelector('.cam-card[data-camara-id="' + id + '"]');
        if (!card) { return; }
        var media = card.querySelector(".cam-card__media");
        var status = card.querySelector("[data-cam-status]");
        var ph = card.querySelector(".cam-card__placeholder");
        if (!status) { return; }
        /* El estado OFFLINE del bridge manda: no lo pisa el sondeo. */
        if (status.getAttribute("data-bridge-offline") === "1") { return; }
        var e = estado[id] || {};
        status.classList.remove(
          "cam-card__status--offline",
          "cam-card__status--stale",
          "cam-card__status--loading"
        );
        var txt;
        if (e.existe === false) {
          var esperando = (Date.now() - inicio) < GRACIA_MS;
          if (esperando) {
            txt = "CARGANDO";
            status.classList.add("cam-card__status--loading");
            if (ph) {
              ph.style.display = "flex";
              ph.textContent = "Cargando…";
              ph.classList.remove("cam-card__placeholder--error");
            }
            return;
          }
          txt = "SIN SEÑAL";
          status.classList.add("cam-card__status--offline");
          if (media) { media.setAttribute("data-snap-existe", "0"); }
          if (ph) {
            ph.style.display = "flex";
            ph.textContent = "Sin señal";
            ph.classList.add("cam-card__placeholder--error");
          }
          botonReintentar(card, media);
        } else if (e.fresco) {
          txt = "EN VIVO";
          if (media) { media.setAttribute("data-snap-existe", "1"); }
          if (ph) { ph.style.display = "none"; }
          var r = card.querySelector(".cam-card__retry");
          if (r) { r.remove(); }
        } else {
          txt = "ÚLTIMA IMAGEN";
          status.classList.add("cam-card__status--stale");
          if (media) { media.setAttribute("data-snap-existe", "1"); }
          if (ph) { ph.style.display = "none"; }
        }
        status.innerHTML = '<span class="live-dot" aria-hidden="true"></span> ' + txt;
      });
    }

    function refrescar() {
      var lista = ids();
      if (lista.length === 0) { return; }
      $.getJSON(endpoint, { ids: lista.join(",") }).done(function (r) {
        if (!r || !r.ok) { return; }
        if (r.mtime) { aplicarMtime(r.mtime); }
        if (r.estado) { aplicarEstado(r.estado); }
      });
    }

    if (doc.querySelectorAll(".cam-card__img[data-snapshot]").length > 0) {
      refrescar();
      setInterval(refrescar, intervaloMs);
    }
  }

  /* ------------------------------------------------------------------ */
  /* Fotos HQ progresivas: cuando la versión x4plus de una foto esté     */
  /* lista, se recarga SOLO esa imagen (cache-buster) sin refrescar la   */
  /* página. La imagen se "autonitida" ~35-40 s después de aparecer.     */
  /* ------------------------------------------------------------------ */
  function rfRefrescarFotosHQ(intervaloMs) {
    intervaloMs = intervaloMs || 4000;
    var re = /caras_procesadas\/(\d+)\.jpg/;

    function tick() {
      var imgs = doc.querySelectorAll('img[src*="caras_procesadas/"]');
      var pendientes = {};
      var i, m, fid;
      for (i = 0; i < imgs.length; i++) {
        var img = imgs[i];
        if (img.getAttribute("data-hq") === "1") { continue; }
        m = re.exec(img.getAttribute("src") || "");
        if (!m) { continue; }
        fid = m[1];
        pendientes[fid] = pendientes[fid] || [];
        pendientes[fid].push(img);
      }
      var fids = Object.keys(pendientes);
      if (fids.length === 0) { return; }

      $.get("./accionesAjax.php?a=8", { ids: fids.join(",") }, function (resp) {
        var hq = (resp && resp.hq) ? resp.hq : [];
        var j, k;
        for (j = 0; j < hq.length; j++) {
          var list = pendientes[String(hq[j])] || [];
          for (k = 0; k < list.length; k++) {
            var im = list[k];
            var base = (im.getAttribute("src") || "").split("?")[0];
            im.setAttribute("data-hq", "1");
            im.src = base + "?v=" + Date.now();
          }
        }
      }, "json");
    }

    tick();
    setInterval(tick, intervaloMs);
  }

  /* ------------------------------------------------------------------ */
  /* Drawer lateral del panel (móvil <768px)                             */
  /* Hamburguesa (#panel-drawer-toggler) -> abre; cierra con el botón ✕, */
  /* el backdrop o la tecla Esc. Bloquea el scroll de fondo.             */
  /* ------------------------------------------------------------------ */
  function rfPanelDrawer() {
    var drawer = doc.getElementById("panel-drawer");
    if (!drawer) {
      return;
    }
    var backdrop = doc.getElementById("panel-drawer-backdrop");
    var toggler = doc.getElementById("panel-drawer-toggler");
    var closer = doc.getElementById("panel-drawer-close");

    function abrir() {
      drawer.classList.add("panel-drawer--open");
      drawer.setAttribute("aria-hidden", "false");
      if (backdrop) {
        backdrop.classList.add("panel-drawer-backdrop--open");
        backdrop.setAttribute("aria-hidden", "false");
      }
      doc.body.classList.add("panel-drawer-lock");
    }

    function cerrar() {
      drawer.classList.remove("panel-drawer--open");
      drawer.setAttribute("aria-hidden", "true");
      if (backdrop) {
        backdrop.classList.remove("panel-drawer-backdrop--open");
        backdrop.setAttribute("aria-hidden", "true");
      }
      doc.body.classList.remove("panel-drawer-lock");
    }

    if (toggler) {
      toggler.addEventListener("click", function (e) {
        e.preventDefault();
        abrir();
      });
    }
    if (closer) {
      closer.addEventListener("click", function (e) {
        e.preventDefault();
        cerrar();
      });
    }
    if (backdrop) {
      backdrop.addEventListener("click", cerrar);
    }
    // cerrar al pulsar cualquier item del menú
    drawer.querySelectorAll(".menu").forEach(function (item) {
      item.addEventListener("click", cerrar);
    });
    // tecla Escape
    doc.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && drawer.classList.contains("panel-drawer--open")) {
        cerrar();
      }
    });
  }

  /* ------------------------------------------------------------------ */
  /* Tooltip universal auto-posicionado (rf-tip)                        */
  /* Cualquier elemento con data-tip="texto" muestra un globo estilo    */
  /* Mordor que elige dirección entre los 4 puntos cardinales según el  */
  /* espacio disponible en el viewport. Se puede reutilizar en cualquier */
  /* sección sin más que añadir el atributo data-tip al elemento.       */
  /* ------------------------------------------------------------------ */
  var rfTipEl = null;

  function rfTipObtener() {
    if (!rfTipEl) {
      rfTipEl = doc.createElement("div");
      rfTipEl.className = "rf-tip";
      rfTipEl.setAttribute("role", "tooltip");
      rfTipEl.style.display = "none";
      doc.body.appendChild(rfTipEl);
    }
    return rfTipEl;
  }

  function rfTipMostrar(objetivo, texto) {
    var tip = rfTipObtener();
    var margen = 8;
    tip.textContent = texto;
    tip.className = "rf-tip";
    tip.style.display = "block";
    tip.style.left = "0px";
    tip.style.top = "0px";

    var rect = objetivo.getBoundingClientRect();
    var tipW = tip.offsetWidth;
    var tipH = tip.offsetHeight;

    var abajo = win.innerHeight - rect.bottom; // espacio libre bajo el elemento
    var arriba = rect.top;                     // espacio libre sobre el elemento
    var derecha = win.innerWidth - rect.right; // espacio libre a la derecha
    var izquierda = rect.left;                 // espacio libre a la izquierda

    var cabe = {
      down: abajo >= tipH + margen,
      up: arriba >= tipH + margen,
      right: derecha >= tipW + margen,
      left: izquierda >= tipW + margen
    };
    // Primera dirección que cabe; en caso de empate/nada cabe, cae en down
    var orden = ["down", "up", "right", "left"];
    var dir = "down";
    for (var i = 0; i < orden.length; i++) {
      if (cabe[orden[i]]) {
        dir = orden[i];
        break;
      }
    }

    var x = 0;
    var y = 0;
    if (dir === "down" || dir === "up") {
      x = rect.left + rect.width / 2 - tipW / 2;
      y = (dir === "down") ? rect.bottom + margen : rect.top - tipH - margen;
      x = Math.max(margen, Math.min(x, win.innerWidth - tipW - margen));
    } else {
      x = (dir === "right") ? rect.right + margen : rect.left - tipW - margen;
      y = rect.top + rect.height / 2 - tipH / 2;
      y = Math.max(margen, Math.min(y, win.innerHeight - tipH - margen));
    }

    tip.style.left = x + "px";
    tip.style.top = y + "px";
    tip.classList.add("rf-tip--" + dir);
  }

  function rfTipOcultar() {
    if (rfTipEl) {
      rfTipEl.style.display = "none";
    }
  }

  function rfTipInit() {
    // Mostrar al pasar el ratón o al enfocar con teclado
    function obtenerObjetivo(e) {
      var t = e.target;
      return (t && t.closest) ? t.closest("[data-tip]") : null;
    }
    doc.addEventListener("mouseover", function (e) {
      var t = obtenerObjetivo(e);
      if (t && t.getAttribute("data-tip")) {
        rfTipMostrar(t, t.getAttribute("data-tip"));
      }
    });
    doc.addEventListener("mouseout", function (e) {
      if (obtenerObjetivo(e)) {
        rfTipOcultar();
      }
    });
    doc.addEventListener("focusin", function (e) {
      var t = obtenerObjetivo(e);
      if (t && t.getAttribute("data-tip")) {
        rfTipMostrar(t, t.getAttribute("data-tip"));
      }
    });
    doc.addEventListener("focusout", function (e) {
      if (obtenerObjetivo(e)) {
        rfTipOcultar();
      }
    });
    // Ocultar al hacer scroll o redimensionar (el tooltip es position:fixed)
    doc.addEventListener("scroll", rfTipOcultar, true);
    win.addEventListener("resize", rfTipOcultar);
  }

  /* ------------------------------------------------------------------ */
  /* Tablas server-side como tarjetas en móvil (opt-in .rf-cards-mobile) */
  /* Copia el texto de cada <th> a data-label de las celdas para que el  */
  /* CSS pueda pintar la etiqueta dentro de la tarjeta apilada.          */
  /* ------------------------------------------------------------------ */
  function rfCardsMobile() {
    doc.querySelectorAll("table[data-datatable-source].rf-cards-mobile").forEach(function (table) {
      function etiquetar() {
        var ths = [];
        table.querySelectorAll("thead th").forEach(function (th) {
          ths.push((th.textContent || "").trim());
        });
        table.querySelectorAll("tbody tr").forEach(function (tr) {
          var celdas = tr.children;
          for (var i = 0; i < celdas.length; i++) {
            if (!celdas[i].getAttribute("data-label")) {
              celdas[i].setAttribute("data-label", ths[i] || "");
            }
          }
        });
      }
      etiquetar();
      var tb = table.querySelector("tbody");
      if (tb && win.MutationObserver) {
        new win.MutationObserver(etiquetar).observe(tb, { childList: true });
      }
    });
  }

  /* Exposición global */
  win.rfToast = rfToast;
  win.rfLightbox = rfLightbox;
  win.rfCamModal = rfCamModal;
  win.rfVideoModal = rfVideoModal;
  win.rfRefrescarSnapshots = rfRefrescarSnapshots;
  win.rfRefrescarFotosHQ = rfRefrescarFotosHQ;
  win.verFoto = rfLightbox; // alias legacy de los javascript.php de secciones
  win.rfTipInit = rfTipInit; // inicialización delegada (ver $(function) abajo)

  // Inicialización automática de refresco cuando hay rejilla de cámaras
  $(function () {
    rfPanelDrawer();
    rfTipInit();
    rfCardsMobile();
    if (doc.querySelectorAll(".cam-card__img[data-snapshot]").length > 0) {
      rfRefrescarSnapshots(5000);
    }
    // Fotos de caras: cuando su versión HQ (x4plus) esté lista, se "autonitidan"
    // en el panel sin recargar la página (consulta cada ~4 s).
    if (doc.querySelectorAll('img[src*="caras_procesadas/"]').length > 0) {
      rfRefrescarFotosHQ(4000);
    }
  });
})(window, document, jQuery);
