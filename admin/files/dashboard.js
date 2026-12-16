/* ============================================================
   Barad-dûr · Dashboard "La Torre" (2026-08-19)
   JavaScript VANILLA (el proyecto usa jQuery 1.4.4: sin .on(),
   sin .fail(); por eso este módulo NO depende de jQuery).
   Refresco en vivo del feed, count-up, secciones expandibles,
   caldero de aforo y centinelas.
   ============================================================ */
(function () {
  "use strict";

  var reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  /* GET JSON silencioso y tolerante (sin jQuery). */
  function dashAjaxGet(url, cb) {
    var xhr = new XMLHttpRequest();
    xhr.open("GET", url, true);
    xhr.onreadystatechange = function () {
      if (xhr.readyState !== 4) { return; }
      if (xhr.status !== 200) { cb(null); return; }
      try { cb(JSON.parse(xhr.responseText)); }
      catch (e) { cb(null); }
    };
    xhr.onerror = function () { cb(null); };
    xhr.send();
  }

  /* ----------------------------------------------------------
   * Reloj del hero
   * -------------------------------------------------------- */
  function dashReloj() {
    var el = document.getElementById("dash-clock");
    if (!el) { return; }
    var d = new Date();
    var p = function (n) { return (n < 10 ? "0" : "") + n; };
    el.textContent = p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
  }
  dashReloj();
  setInterval(dashReloj, 1000);

  /* ----------------------------------------------------------
   * Count-up (números que suben al cargar)
   * -------------------------------------------------------- */
  function dashCountUp() {
    var els = document.querySelectorAll(".count-up");
    for (var i = 0; i < els.length; i++) {
      (function (el) {
        var target = parseInt(el.getAttribute("data-count"), 10);
        if (isNaN(target)) { return; }
        if (reduceMotion) { el.textContent = target; return; }
        var dur = 900, t0 = null;
        function paso(ts) {
          if (t0 === null) { t0 = ts; }
          var p = Math.min(1, (ts - t0) / dur);
          el.textContent = Math.round(target * (1 - Math.pow(1 - p, 3)));
          if (p < 1) { requestAnimationFrame(paso); }
        }
        requestAnimationFrame(paso);
      })(els[i]);
    }
  }
  dashCountUp();

  /* ----------------------------------------------------------
   * Secciones expandibles (pergaminos) — delegación de eventos
   * -------------------------------------------------------- */
  document.addEventListener("click", function (e) {
    var t = e.target && e.target.closest ? e.target.closest(".scroll-section__toggle") : null;
    if (!t) { return; }
    var section = t.closest(".scroll-section");
    var bodyId = t.getAttribute("aria-controls");
    var body = bodyId ? document.getElementById(bodyId) : section.querySelector(".scroll-section__body");
    if (!section || !body) { return; }
    var abierto = section.classList.contains("scroll-section--open");
    if (abierto) {
      section.classList.remove("scroll-section--open");
      body.setAttribute("hidden", "hidden");
      t.setAttribute("aria-expanded", "false");
    } else {
      section.classList.add("scroll-section--open");
      body.removeAttribute("hidden");
      t.setAttribute("aria-expanded", "true");
    }
  });

  /* ----------------------------------------------------------
   * Caldero de aforo: animar la lava al cargar
   * -------------------------------------------------------- */
  var lava = document.getElementById("aforo-lava");
  if (lava) {
    var nivelObjetivo = lava.style.getPropertyValue("--nivel") || "0%";
    if (reduceMotion) {
      lava.style.setProperty("--nivel", nivelObjetivo);
    } else {
      lava.style.setProperty("--nivel", "0%");
      requestAnimationFrame(function () {
        requestAnimationFrame(function () {
          lava.style.setProperty("--nivel", nivelObjetivo);
        });
      });
    }
  }

  /* ----------------------------------------------------------
   * Cambiar aforo (AJAX, sin recargar)
   * -------------------------------------------------------- */
  window.dashCambiarAforo = function () {
    var input = document.getElementById("aforo_input");
    var valor = input ? parseInt(input.value, 10) : NaN;
    if (isNaN(valor) || valor < 0) {
      if (window.rfToast) { rfToast("⚒️ El número de almas debe ser válido", "err"); }
      return;
    }
    dashAjaxGet("accionesAjax.php?a=6&nuevo_aforo=" + encodeURIComponent(valor), function (r) {
      if (!r || r.ok !== true) {
        if (window.rfToast) { rfToast("⚠️ La forja no ha podido fijar el aforo", "err"); }
        return;
      }
      var gauge = document.getElementById("aforo-gauge");
      var lavaEl = document.getElementById("aforo-lava");
      var actualEl = document.getElementById("aforo-actual");
      var maxEl = document.getElementById("aforo-max");
      var semEl = document.getElementById("aforo-sem");
      if (actualEl) { actualEl.textContent = r.actual; }
      if (maxEl) { maxEl.textContent = r.max; }
      if (semEl) { semEl.textContent = r.sem_txt; }
      if (lavaEl) { lavaEl.style.setProperty("--nivel", r.pct + "%"); }
      if (gauge) {
        gauge.classList.remove("aforo-gauge--ok", "aforo-gauge--warn", "aforo-gauge--full");
        gauge.classList.add("aforo-gauge--" + r.estado);
      }
      var kpiEl = document.getElementById("kpi-dentro");
      var heroEl = document.getElementById("hero-dentro");
      var dcEl = document.getElementById("dentro-count");
      if (kpiEl) { kpiEl.textContent = r.actual; }
      if (heroEl) { heroEl.textContent = r.actual; }
      if (dcEl) { dcEl.textContent = r.actual; }
      if (input) { input.value = ""; }
      if (window.rfToast) { rfToast("⚒️ Aforo fijado: " + r.actual + " almas", "ok"); }
    });
  };

  /* ----------------------------------------------------------
   * Refresco en vivo: feed + quién está dentro + falta fichar
   * -------------------------------------------------------- */
  function dashRefrescaVivo() {
    if (!document.getElementById("live-feed-list")) { return; }
    dashAjaxGet("accionesAjax.php?a=4", function (r) {
      if (!r || !r.feed) { return; }
      var feed = document.getElementById("live-feed-list");
      if (feed) { feed.innerHTML = r.feed; }
      var dentro = document.getElementById("inside-now-list");
      if (dentro && r.dentro !== undefined) { dentro.innerHTML = r.dentro; }
      var falta = document.getElementById("missing-list");
      if (falta && r.falta !== undefined) { falta.innerHTML = r.falta; }
      if (r.dentro_count !== undefined) {
        var dc = document.getElementById("dentro-count");
        var hd = document.getElementById("hero-dentro");
        var kd = document.getElementById("kpi-dentro");
        if (dc) { dc.textContent = r.dentro_count; }
        if (hd) { hd.textContent = r.dentro_count; }
        if (kd) { kd.textContent = r.dentro_count; }
      }
      if (r.falta_count !== undefined) {
        var fc = document.getElementById("falta-count");
        if (fc) { fc.textContent = r.falta_count; }
      }
      var upd = document.getElementById("feed-actualizado");
      if (upd && r.updated) { upd.textContent = r.updated; }
      dashCountUp();
    });
  }
  setInterval(dashRefrescaVivo, 15000);

  /* ----------------------------------------------------------
   * Los Seis Centinelas (daemons) cada 60s
   * -------------------------------------------------------- */
  function dashRefrescaDaemons() {
    if (!document.getElementById("daemons-grid")) { return; }
    dashAjaxGet("accionesAjax.php?a=5", function (r) {
      if (!r || !r.html) { return; }
      var grid = document.getElementById("daemons-grid");
      if (grid) { grid.innerHTML = r.html; }
      var upd = document.getElementById("daemons-updated");
      if (upd) {
        var d = new Date();
        var mm = d.getMinutes();
        upd.textContent = "actualizado a las " + d.getHours() + ":" + (mm < 10 ? "0" : "") + mm;
      }
    });
  }
  setTimeout(dashRefrescaDaemons, 10000);
  setInterval(dashRefrescaDaemons, 60000);

  /* ----------------------------------------------------------
   * Apagar / Encender el Ojo (motor de visión completo)
   * -------------------------------------------------------- */
  function dashSetPowerState(estado) {
    var btn = document.getElementById("power-btn");
    if (!btn) { return; }
    btn.setAttribute("data-estado", estado);
    btn.classList.remove("power-btn--on", "power-btn--off");
    btn.classList.add("power-btn--" + estado);
    var lbl = document.getElementById("power-btn-label");
    if (lbl) {
      lbl.textContent = (estado === "on")
        ? (window.rfTerm ? window.rfTerm("power-off") : "Apagar el Ojo")
        : (window.rfTerm ? window.rfTerm("power-on") : "Encender el Ojo");
    }
  }

  function dashPowerToggle() {
    var btn = document.getElementById("power-btn");
    if (!btn) { return; }
    var estado = btn.getAttribute("data-estado");
    var target = (estado === "on") ? "off" : "on";
    var verb = (target === "off") ? "apagar" : "encender";
    if (!window.confirm("¿Seguro que quieres " + verb + " todo el motor de visión? (captura, detector, clasificador, live…)")) {
      return;
    }
    btn.disabled = true;
    dashAjaxGet("accionesAjax.php?a=11&accion_power=" + target, function (r) {
      btn.disabled = false;
      if (!r || r.ok !== true) {
        if (window.rfToast) { rfToast("⚠️ No se ha podido " + verb + " el sistema", "err"); }
        return;
      }
      dashSetPowerState(r.estado);
      if (window.rfToast) {
        var msg = (target === "off") ? "🔴 Motor apagado · " : "🟢 Motor encendido · ";
        rfToast(msg + (r.salida || ""), "ok");
      }
      dashRefrescaDaemons();
    });
  }

  var powerBtn = document.getElementById("power-btn");
  if (powerBtn) { powerBtn.addEventListener("click", dashPowerToggle); }

  /* ----------------------------------------------------------
   * Modal «capturas de quien está dentro» (clic en el aforo)
   * -------------------------------------------------------- */
  function dashAforoModalRender(data) {
    var body = document.getElementById("aforo-modal-body");
    var sub = document.getElementById("aforo-modal-sub");
    var tit = document.getElementById("aforo-modal-titulo");
    if (!body) { return; }
    body.innerHTML = "";
    if (tit) {
      tit.textContent = (data.modo === "lineas") ? "🚶 Últimas entradas (cruces)" : "🚶 Personas dentro";
    }
    var items = (data && data.items) ? data.items : [];
    if (sub) {
      var txt = "Aforo actual: " + data.aforo + " · mostradas " + items.length;
      if (items.length < data.aforo) {
        txt += " — el resto no tiene captura o el aforo se fijó a mano";
      }
      sub.textContent = txt;
    }
    if (!items.length) {
      var vacio = document.createElement("div");
      vacio.className = "empty-state";
      vacio.textContent = "Nadie dentro ahora mismo.";
      body.appendChild(vacio);
      return;
    }
    items.forEach(function (it) {
      var card = document.createElement("div");
      card.className = "aforo-modal__item";

      var img = document.createElement("img");
      img.className = "aforo-modal__img";
      img.alt = "Captura de " + (it.titulo || "acceso");
      img.loading = "lazy";
      img.src = it.foto || "";
      img.onerror = function () { card.classList.add("aforo-modal__item--sinfoto"); };
      img.onclick = function () {
        if (!it.foto) { return; }
        if (window.verFoto) { window.verFoto(it.foto, it.titulo || "Captura"); }
        else if (window.rfLightbox) { window.rfLightbox(it.foto, it.titulo || "Captura"); }
      };
      card.appendChild(img);

      var titulo = document.createElement("div");
      titulo.className = "aforo-modal__titulo";
      if (it.url) {
        var a = document.createElement("a");
        a.href = it.url;
        a.textContent = it.titulo || "";
        titulo.appendChild(a);
      } else {
        titulo.textContent = it.titulo || "";
      }
      card.appendChild(titulo);

      var s = document.createElement("div");
      s.className = "aforo-modal__sub";
      s.textContent = it.sub || "";
      card.appendChild(s);

      body.appendChild(card);
    });
  }

  /* Abre el modal Midone por el mecanismo del panel (a[data-toggle="modal"]):
     ui-common.js define rfAbrirModal pero NO lo exporta a window. */
  function dashAbrirModalMidone(id) {
    var trigger = document.getElementById(id + "-dash-trigger");
    if (!trigger) {
      trigger = document.createElement("a");
      trigger.id = id + "-dash-trigger";
      trigger.href = "javascript:;";
      trigger.setAttribute("data-toggle", "modal");
      trigger.setAttribute("data-target", "#" + id);
      trigger.style.display = "none";
      document.body.appendChild(trigger);
    }
    try { trigger.click(); } catch (e) {}
  }

  function dashAbrirAforoModal() {
    dashAbrirModalMidone("aforo-modal");
    var body = document.getElementById("aforo-modal-body");
    if (body) { body.innerHTML = '<div class="empty-state">Cargando capturas…</div>'; }
    dashAjaxGet("accionesAjax.php?a=8", function (r) {
      if (!r || r.ok !== true) {
        if (body) { body.innerHTML = '<div class="empty-state">No se han podido cargar las capturas.</div>'; }
        return;
      }
      dashAforoModalRender(r);
    });
  }

  ["aforo-actual", "kpi-dentro"].forEach(function (id) {
    var el = document.getElementById(id);
    if (!el) { return; }
    el.addEventListener("click", dashAbrirAforoModal);
    el.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        dashAbrirAforoModal();
      }
    });
  });
})();
