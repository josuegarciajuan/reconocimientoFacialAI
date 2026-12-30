/* ============================================================
   Barad-dûr · Correcciones manuales de identidad (Personas)
   - Unir dos fichas duplicadas (elige la superviviente, vista previa).
   - Mover fotos infiltradas a otra persona o a una NUEVA (una sola).
   - Deshacer la última operación (journal del backup en el servidor).

   Usa el modal #rf-im-modal (renderizado por pages/visitantes/javascript.php)
   y el endpoint pages/visitantes/acciones_ajax.php (a=candidatos,
   preview_unir, unir, mover_fotos, deshacer). Sin dependencias de jQuery.
   ============================================================ */
(function (win, doc) {
  "use strict";

  function logoActual() {
    if (win.RF_BRAND && win.RF_BRAND.avatarFallback) { return win.RF_BRAND.avatarFallback; }
    return doc.documentElement.classList.contains("theme-pro")
      ? "./files/logo.svg"
      : "./files/logo-sauron.png";
  }
  var state = {
    onPick: null,
    excluir: [],
    dst: null,
    src: null,
    restriccion: false,
    origenes: null // {origenId, fotos} durante un movimiento
  };

  /* ---------------- helpers ---------------- */

  function cfg() {
    return win.RF_IM || { csrf: "", url: "pages/visitantes/acciones_ajax.php" };
  }

  function h(s) {
    return String(s === null || s === undefined ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function apiUrl(a) {
    return (cfg().url || "pages/visitantes/acciones_ajax.php") + "?a=" + encodeURIComponent(a);
  }

  function closest(el, sel) {
    while (el && el.nodeType === 1) {
      if (el.matches ? el.matches(sel) : (el.msMatchesSelector && el.msMatchesSelector(sel))) {
        return el;
      }
      el = el.parentNode;
    }
    return null;
  }

  function postAction(a, params, cb) {
    var body = [];
    Object.keys(params || {}).forEach(function (k) {
      body.push(encodeURIComponent(k) + "=" + encodeURIComponent(params[k] === undefined ? "" : params[k]));
    });
    body.push("csrf=" + encodeURIComponent(cfg().csrf || ""));
    var xhr = new XMLHttpRequest();
    xhr.open("POST", apiUrl(a), true);
    xhr.setRequestHeader("Content-Type", "application/x-www-form-urlencoded");
    xhr.onreadystatechange = function () {
      if (xhr.readyState !== 4) { return; }
      var data = null;
      try { data = JSON.parse(xhr.responseText); } catch (e) { data = null; }
      if (!data) { data = { ok: false, error: "Respuesta inválida del servidor (" + xhr.status + ")" }; }
      cb(data);
    };
    xhr.send(body.join("&"));
  }

  function getAction(a, params, cb) {
    var qs = [];
    Object.keys(params || {}).forEach(function (k) {
      qs.push(encodeURIComponent(k) + "=" + encodeURIComponent(params[k] === undefined ? "" : params[k]));
    });
    var xhr = new XMLHttpRequest();
    xhr.open("GET", apiUrl(a) + (qs.length ? "&" + qs.join("&") : ""), true);
    xhr.onreadystatechange = function () {
      if (xhr.readyState !== 4) { return; }
      var data = null;
      try { data = JSON.parse(xhr.responseText); } catch (e) { data = null; }
      if (!data) { data = { ok: false, error: "Respuesta inválida del servidor (" + xhr.status + ")" }; }
      cb(data);
    };
    xhr.send();
  }

  function toast(msg, tipo) {
    if (typeof win.rfToast === "function") {
      win.rfToast(msg, tipo || "ok");
    } else {
      alert(msg);
    }
  }

  function cargando(texto) {
    var d = doc.getElementById("rf-cargando");
    if (d) { return; }
    d = doc.createElement("div");
    d.id = "rf-cargando";
    d.style.cssText = "position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:99999;" +
      "display:flex;align-items:center;justify-content:center;color:#fff;font-weight:600;font-size:1.05rem";
    d.textContent = texto || "Aplicando corrección a la biblioteca…";
    doc.body.appendChild(d);
  }

  function quitarCargando() {
    var d = doc.getElementById("rf-cargando");
    if (d && d.parentNode) { d.parentNode.removeChild(d); }
  }

  /* ---------------- modal compartido ---------------- */

  // Abre el modal Midone por el mismo mecanismo que usa el propio panel
  // (delegación del bundle app.js sobre a[data-toggle="modal"]). No se usa
  // `window.rfAbrirModal` porque ui-common.js define esa función pero NO la
  // exporta a window (quedaba undefined y el modal nunca se mostraba).
  function abrirModalMidone(id) {
    var trigger = doc.getElementById(id + "-rfim-trigger");
    if (!trigger) {
      trigger = doc.createElement("a");
      trigger.id = id + "-rfim-trigger";
      trigger.href = "javascript:;";
      trigger.setAttribute("data-toggle", "modal");
      trigger.setAttribute("data-target", "#" + id);
      trigger.style.display = "none";
      doc.body.appendChild(trigger);
    }
    try { trigger.click(); } catch (e) {}
  }

  function abrirModal(titulo, bodyHTML) {
    var m = doc.getElementById("rf-im-modal");
    if (!m) { return null; }
    var t = m.querySelector(".rf-im-title");
    if (t) { t.textContent = titulo; }
    var b = m.querySelector(".rf-im-body");
    if (b) { b.innerHTML = bodyHTML; }
    if (m.className.indexOf("show") === -1) {
      abrirModalMidone("rf-im-modal");
    }
    return m;
  }

  function cerrarModal() {
    var m = doc.getElementById("rf-im-modal");
    if (m && m.className.indexOf("show") !== -1) {
      var btn = m.querySelector("[data-dismiss='modal']");
      if (btn) { btn.click(); }
    }
  }

  /* ---------------- selector de persona (buscador) ---------------- */

  function itemHTML(p) {
    var img = p.thumb
      ? '<img src="' + h(p.thumb) + '" alt="" onerror="this.onerror=null;this.src=\'' + logoActual() + '\'">'
      : '<span class="rf-im-noimg" aria-hidden="true">👤</span>';
    var meta = [p.fotos + " foto(s)", (p.estancias || 0) + " estancia(s)"];
    if (p.ultima) { meta.push("últ. " + p.ultima); }
    return '<button type="button" class="rf-im-item" role="option" data-id="' + Number(p.id) + '"' +
      ' data-label="' + h(p.label) + '" data-cod="' + h(p.cod || "") + '" data-thumb="' + h(p.thumb || "") + '">' +
      '<span class="rf-im-item__img">' + img + '</span>' +
      '<span class="rf-im-item__txt"><b>' + h(p.label) + '</b>' +
      (p.cod ? '<small>' + h(p.cod) + '</small>' : '') +
      '<small class="rf-im-item__meta">' + h(meta.join(" · ")) + '</small></span>' +
      '</button>';
  }

  function pickerHTML(allowNew) {
    return '<div class="rf-im-search">' +
      '<input type="search" id="rf-im-q" class="input border w-full" placeholder="Buscar por nombre o código…" ' +
      'autocomplete="off" aria-label="Buscar persona">' +
      '</div>' +
      (allowNew
        ? '<button type="button" class="button text-white bg-theme-1 shadow-md rf-im-new" data-id="0" data-label="Nueva persona">➕ Nueva persona</button>'
        : '') +
      '<div id="rf-im-res" class="rf-im-list" role="listbox"></div>';
  }

  // Filtros del listado de visitantes (cámara y rango de fechas). La miniatura
  // de cada persona es su foto más reciente dentro de esos filtros. Se usan los
  // que el servidor aplicó de verdad (RF_IM.filtros), no lo que haya escrito en
  // los inputs sin pulsar Buscar. En la ficha no hay filtros: se envía ninguno.
  function filtrosListado() {
    var cfgF = cfg().filtros;
    if (cfgF && typeof cfgF === "object") {
      var out = {};
      if (cfgF.camara !== undefined) { out.camara = String(cfgF.camara); }
      if (cfgF.desde !== undefined) { out.desde = String(cfgF.desde); }
      if (cfgF.hasta !== undefined) { out.hasta = String(cfgF.hasta); }
      return out;
    }
    var f = {};
    var cam = doc.getElementById("camara");
    var desde = doc.getElementById("desde");
    var hasta = doc.getElementById("hasta");
    if (cam) { f.camara = cam.value; }
    if (desde) { f.desde = desde.value; }
    if (hasta) { f.hasta = hasta.value; }
    return f;
  }

  function conFiltros(params) {
    var out = filtrosListado();
    Object.keys(params || {}).forEach(function (k) { out[k] = params[k]; });
    return out;
  }

  function cargarCandidatos(q, excluir) {
    var res = doc.getElementById("rf-im-res");
    if (!res) { return; }
    res.innerHTML = '<div class="rf-im-empty">Buscando…</div>';
    getAction("candidatos", conFiltros({
      q: q || "",
      excluir: (excluir || []).join(",")
    }), function (data) {
      var box = doc.getElementById("rf-im-res");
      if (!box) { return; }
      if (!data || !data.ok) {
        box.innerHTML = '<div class="rf-im-empty">' + h((data && data.error) || "No se pudieron cargar las personas.") + '</div>';
        return;
      }
      if (!data.candidatos || !data.candidatos.length) {
        box.innerHTML = '<div class="rf-im-empty">Sin resultados.</div>';
        return;
      }
      box.innerHTML = data.candidatos.map(itemHTML).join("");
    });
  }

  function abrirPicker(titulo, excluir, allowNew, onPick) {
    state.excluir = excluir || [];
    state.onPick = onPick;
    abrirModal(titulo, pickerHTML(allowNew));
    var input = doc.getElementById("rf-im-q");
    if (input) {
      var timer = null;
      input.addEventListener("input", function () {
        clearTimeout(timer);
        var v = input.value;
        timer = setTimeout(function () { cargarCandidatos(v, state.excluir); }, 220);
      });
      try { input.focus(); } catch (e) {}
    }
    cargarCandidatos("", state.excluir);
  }

  /* ---------------- unir ---------------- */

  function personaFromEl(el) {
    return {
      id: parseInt(el.getAttribute("data-id") || "0", 10),
      label: el.getAttribute("data-label") || "",
      cod: el.getAttribute("data-cod") || "",
      thumb: el.getAttribute("data-thumb") || ""
    };
  }

  function RFIMUnir(a, b) {
    if (!a || !a.id) { return; }
    if (b && b.id) {
      abrirPreviewUnir(a, b);
      return;
    }
    abrirPicker("Unir «" + a.label + "» con…", [a.id], false, function (pick) {
      if (pick && pick.id && pick.id !== a.id) {
        abrirPreviewUnir(a, pick);
      }
    });
  }

  function abrirPreviewUnir(a, b) {
    abrirModal("Uniendo personas…", '<div class="rf-im-empty">Cargando vista previa…</div>');
    getAction("preview_unir", conFiltros({ dst: a.id, src: b.id }), function (data) {
      if (!data || !data.ok) {
        abrirModal("No se puede unir", '<div class="rf-im-warn">' +
          h((data && data.error) || "No se pudo preparar la vista previa.") + '</div>' +
          '<div class="rf-im-actions"><button type="button" class="button bg-theme-2 text-white rf-im-cancel">Cerrar</button></div>');
        return;
      }
      state.dst = data.dst;
      state.src = data.src;
      state.restriccion = !!data.restriccion;
      pintarPreviewUnir();
    });
  }

  function cardHTML(c, rol) {
    var img = c.thumb
      ? '<img src="' + h(c.thumb) + '" alt="" onerror="this.onerror=null;this.src=\'' + logoActual() + '\'">'
      : '<span class="rf-im-noimg" aria-hidden="true">👤</span>';
    return '<div class="rf-im-card rf-im-card--' + rol + '">' +
      '<div class="rf-im-card__img">' + img + '</div>' +
      '<div class="rf-im-card__name">' + h(c.label) + '</div>' +
      '<div class="rf-im-card__cod">' + h(c.cod) + '</div>' +
      '<ul class="rf-im-card__stats">' +
      '<li><b>' + Number(c.fotos) + '</b> fotos</li>' +
      '<li><b>' + Number(c.estancias) + '</b> estancias</li>' +
      '<li><b>' + Number(c.camaras) + '</b> cámaras</li>' +
      '<li><b>' + Number(c.encodings) + '</b> encodings</li>' +
      '</ul>' +
      '<div class="rf-im-card__hint">' + (rol === "dst" ? "SE QUEDA (sobrevive)" : "SE UNE a la otra") + '</div>' +
      '</div>';
  }

  function pintarPreviewUnir() {
    var d = state;
    if (!d.dst || !d.src) { return; }
    var html = '<div class="rf-im-preview">' +
      cardHTML(d.dst, "dst") +
      '<button type="button" class="button bg-theme-2 text-white rf-im-swap" title="Intercambiar cuál se queda">⇄</button>' +
      cardHTML(d.src, "src") +
      '</div>' +
      (d.restriccion
        ? '<div class="rf-im-warn">⚠ Existe una restricción <b>nunca_unir</b> entre estas dos personas. ' +
          'La unión pedirá una confirmación extra.</div>'
        : '') +
      '<div class="rf-im-actions">' +
      '<button type="button" class="button text-white bg-theme-1 shadow-md rf-im-confirm">Unir «' +
      h(d.src.label) + '» en «' + h(d.dst.label) + '»</button>' +
      '<button type="button" class="button bg-theme-2 text-white rf-im-cancel">Cancelar</button>' +
      '</div>';
    abrirModal("Unir personas", html);
  }

  function confirmarUnir() {
    var d = state;
    if (!d.dst || !d.src) { return; }
    var msg = "¿Seguro?\n\n«" + d.src.label + "» quedará fusionada en «" + d.dst.label + "».\n" +
      "Se moverán sus fotos, estancias, avistamientos, encodings y evidencia. " +
      "La persona absorbida no se borra: queda como fusionada y apunta a la superviviente.";
    if (d.restriccion) {
      msg += "\n\n⚠ Hay una restricción nunca_unir entre ambas. ¿Forzar la unión igualmente?";
    }
    if (!win.confirm(msg)) { return; }
    var params = { dst: d.dst.id, src: d.src.id };
    if (d.restriccion) { params.forzar = 1; }
    cargando("Uniendo personas…");
    postAction("unir", params, function (res) {
      quitarCargando();
      if (!res || !res.ok) {
        if (res && res.codigo === "nunca_unir") {
          d.restriccion = true;
          pintarPreviewUnir();
          toast("Confirma de nuevo: hay una restricción nunca_unir.", "err");
        } else {
          abrirModal("No se pudo unir", '<div class="rf-im-warn">' +
            h((res && res.error) || "Error desconocido.") + '</div>' +
            '<div class="rf-im-actions"><button type="button" class="button bg-theme-2 text-white rf-im-cancel">Cerrar</button></div>');
        }
        return;
      }
      cerrarModal();
      var encNet = (typeof res.encodings_net === "number")
        ? res.encodings_net
        : ((res.encodings_moved || 0) + (res.gallery_added || 0));
      var encDrop = res.encodings_dropped || 0;
      var txt = "Unidas: " + (res.fotos || 0) + " foto(s) a «" +
        (res.dst_label || d.dst.label) + "». Galería: " +
        (encNet > 0 ? "+" + encNet : encNet) + " encodings" +
        (encDrop > 0 ? " (" + encDrop + " descartado(s) por el filtro de outliers)" : "") + ".";
      mostrarResultado(res.backup, txt);
    });
  }

  /* ---------------- mover fotos ---------------- */

  function RFIMMoverFotos(origenId, fotos) {
    origenId = parseInt(origenId, 10);
    var ids = (fotos || []).map(function (x) { return parseInt(x, 10); })
      .filter(function (x) { return x > 0; });
    if (!origenId || !ids.length) {
      alert("Selecciona al menos una foto.");
      return;
    }
    abrirPicker("Mover " + ids.length + " foto(s) a…", [origenId], true, function (pick) {
      var esNueva = !pick || !pick.id;
      var destino = esNueva ? 0 : pick.id;
      var nombre = esNueva ? "una persona nueva" : "«" + pick.label + "»";
      if (!win.confirm("¿Mover " + ids.length + " foto(s) a " + nombre + "?\n\n" +
          "Se quitará de esta persona exactamente lo que aportaron esas fotos y se " +
          "reasignarán su estancia y su avistamiento.")) {
        return;
      }
      cargando("Moviendo fotos…");
      postAction("mover_fotos", {
        origen: origenId,
        destino: destino,
        fotos: ids.join(",")
      }, function (res) {
        quitarCargando();
        if (!res || !res.ok) {
          abrirModal("No se pudieron mover", '<div class="rf-im-warn">' +
            h((res && res.error) || "Error desconocido.") + '</div>' +
            '<div class="rf-im-actions"><button type="button" class="button bg-theme-2 text-white rf-im-cancel">Cerrar</button></div>');
          return;
        }
        cerrarModal();
        var txt = "Movidas " + (res.fotos_movidas || ids.length) + " foto(s)" +
          (res.nueva_persona ? " a una persona nueva" : "") +
          " (" + (res.encodings_moved || 0) + " encodings).";
        mostrarResultado(res.backup, txt);
      });
    });
  }

  function RFIMMoverSeleccionadas(origenId) {
    var checks = doc.querySelectorAll(".rf-foto-check:checked");
    var ids = [];
    for (var i = 0; i < checks.length; i++) {
      ids.push(parseInt(checks[i].getAttribute("data-fid") || "0", 10));
    }
    if (!ids.length) {
      alert("Selecciona al menos una foto.");
      return;
    }
    RFIMMoverFotos(origenId, ids);
  }

  function RFIMMoverFoto(fotoId, origenId) {
    RFIMMoverFotos(origenId, [fotoId]);
  }

  /* ---------------- resultado + deshacer ---------------- */

  function mostrarResultado(backup, texto) {
    try {
      sessionStorage.setItem("rf-im-resultado", JSON.stringify({ backup: backup || "", texto: texto || "" }));
    } catch (e) {}
    win.location.reload();
  }

  function pintarBanner(backup, texto, esError) {
    var prev = doc.getElementById("rf-im-banner");
    if (prev) { prev.parentNode.removeChild(prev); }
    var d = doc.createElement("div");
    d.id = "rf-im-banner";
    d.className = "rf-im-banner" + (esError ? " rf-im-banner--err" : "");
    d.setAttribute("role", "status");
    d.innerHTML = '<span class="rf-im-banner__txt">' + h(texto) + '</span>' +
      (backup ? '<button type="button" class="button button--sm text-white bg-theme-1 shadow-md" data-rfim-accion="undo" data-backup="' + h(backup) + '">Deshacer</button>' : '') +
      '<button type="button" class="button button--sm bg-theme-2 text-white" data-rfim-accion="close" aria-label="Cerrar aviso">✕</button>';
    doc.body.appendChild(d);
  }

  function rehidratarResultado() {
    var raw = null;
    try {
      raw = sessionStorage.getItem("rf-im-resultado");
      if (raw) { sessionStorage.removeItem("rf-im-resultado"); }
    } catch (e) { return; }
    if (!raw) { return; }
    try {
      var d = JSON.parse(raw);
      pintarBanner(d.backup, d.texto || "Operación completada.", false);
    } catch (e) {}
  }

  function deshacerBackup(backup) {
    if (!backup) { return; }
    if (!win.confirm("¿Deshacer la última operación manual de esta copia?\n" +
        "Se restaurarán la galería, la base de datos, la evidencia y las carpetas.")) {
      return;
    }
    cargando("Deshaciendo…");
    postAction("deshacer", { backup: backup }, function (res) {
      quitarCargando();
      if (!res || !res.ok) {
        var prev = doc.getElementById("rf-im-banner");
        if (prev) { prev.parentNode.removeChild(prev); }
        pintarBanner("", (res && res.error) || "No se pudo deshacer.", true);
        return;
      }
      try {
        sessionStorage.setItem("rf-im-resultado", JSON.stringify({ backup: "", texto: res.mensaje || "Operación deshecha." }));
      } catch (e) {}
      win.location.reload();
    });
  }

  /* ---------------- selección en el listado ---------------- */

  function seleccionLista() {
    var out = [];
    var boxes = doc.querySelectorAll(".rf-im-sel:checked");
    for (var i = 0; i < boxes.length; i++) {
      out.push(personaFromEl(boxes[i]));
    }
    return out;
  }

  function RFIMActualizarBarra() {
    var barra = doc.getElementById("rf-im-barra");
    if (!barra) { return; }
    var sel = seleccionLista();
    barra.hidden = sel.length === 0;
    var txt = doc.getElementById("rf-im-barra-txt");
    var btn = doc.getElementById("rf-im-barra-btn");
    if (txt) {
      txt.textContent = sel.length === 2
        ? "2 personas seleccionadas: «" + sel[0].label + "» y «" + sel[1].label + "»"
        : sel.length + " seleccionada(s). Para unir, marca exactamente 2.";
    }
    if (btn) { btn.disabled = sel.length !== 2; }
  }

  function RFIMUnirSeleccionadas() {
    var sel = seleccionLista();
    if (sel.length !== 2) {
      alert("Marca exactamente 2 personas para unirlas.");
      return;
    }
    RFIMUnir(sel[0], sel[1]);
  }

  /* ---------------- eventos globales (delegación) ---------------- */

  function onBodyClick(ev) {
    var t = ev.target;
    if (!t || t.nodeType !== 1) { t = ev.target && ev.target.parentNode; }
    if (!t) { return; }
    var el;

    if ((el = closest(t, ".rf-im-item"))) {
      var p = personaFromEl(el);
      if (typeof state.onPick === "function") { state.onPick(p); }
      return;
    }
    if ((el = closest(t, ".rf-im-new"))) {
      if (typeof state.onPick === "function") {
        state.onPick({ id: 0, label: "Nueva persona", cod: "", thumb: "" });
      }
      return;
    }
    if ((el = closest(t, ".rf-im-swap"))) {
      var tmp = state.dst;
      state.dst = state.src;
      state.src = tmp;
      pintarPreviewUnir();
      return;
    }
    if ((el = closest(t, ".rf-im-confirm"))) {
      confirmarUnir();
      return;
    }
    if ((el = closest(t, ".rf-im-cancel"))) {
      cerrarModal();
      return;
    }
    if ((el = closest(t, ".rf-im-unir"))) {
      ev.preventDefault();
      RFIMUnir(personaFromEl(el), null);
      return;
    }
    if ((el = closest(t, "[data-rfim-accion]"))) {
      var acc = el.getAttribute("data-rfim-accion");
      if (acc === "close") {
        var b = doc.getElementById("rf-im-banner");
        if (b && b.parentNode) { b.parentNode.removeChild(b); }
      } else if (acc === "undo") {
        deshacerBackup(el.getAttribute("data-backup") || "");
      }
      return;
    }
  }

  function onBodyChange(ev) {
    var t = ev.target;
    if (t && t.classList && t.classList.contains("rf-im-sel")) {
      RFIMActualizarBarra();
    }
  }

  function init() {
    if (win.__rfimInit) { return; }
    win.__rfimInit = true;

    doc.addEventListener("click", onBodyClick, true);
    doc.addEventListener("change", onBodyChange, true);

    rehidratarResultado();
    RFIMActualizarBarra();

    // DataTables repinta el tbody: refrescar la barra y limpiar selección huérfana
    var tabla = doc.querySelector('table[data-datatable-source="visitantes"] tbody');
    if (tabla && win.MutationObserver) {
      var pend = false;
      new win.MutationObserver(function () {
        if (pend) { return; }
        pend = true;
        setTimeout(function () { pend = false; RFIMActualizarBarra(); }, 30);
      }).observe(tabla, { childList: true, subtree: true });
    }
  }

  if (doc.readyState === "loading") {
    doc.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }

  // API pública usada desde los onclick de las páginas
  win.RFIMUnir = RFIMUnir;
  win.RFIMUnirSeleccionadas = RFIMUnirSeleccionadas;
  win.RFIMMoverFotos = RFIMMoverFotos;
  win.RFIMMoverSeleccionadas = RFIMMoverSeleccionadas;
  win.RFIMMoverFoto = RFIMMoverFoto;
  win.RFIMActualizarBarra = RFIMActualizarBarra;
})(window, document);
