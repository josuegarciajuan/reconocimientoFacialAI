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
   * Modal «evolución del aforo de hoy» (clic en el aforo):
   * línea temporal de entradas y salidas con foto y persona.
   * -------------------------------------------------------- */
  function dashAforoModalRender(data) {
    var body = document.getElementById("aforo-modal-body");
    var sub = document.getElementById("aforo-modal-sub");
    var tit = document.getElementById("aforo-modal-titulo");
    var iniEl = document.getElementById("aforo-tl-inicial");
    var finEl = document.getElementById("aforo-tl-final");
    var aviEl = document.getElementById("aforo-tl-aviso");
    if (!body) { return; }
    body.innerHTML = "";
    if (tit) { tit.textContent = "📈 Evolución del aforo de hoy"; }
    var eventos = (data && data.eventos) ? data.eventos : [];
    if (sub) {
      sub.textContent = "Entradas: " + (data.entradas || 0) + " · Salidas: " + (data.salidas || 0);
    }
    if (iniEl) { iniEl.textContent = (data.inicial != null) ? data.inicial : "—"; }
    if (finEl) { finEl.textContent = (data.final != null) ? data.final : "—"; }
    if (aviEl) {
      if (data.aviso) {
        aviEl.textContent = "⚠️ " + data.aviso;
        aviEl.hidden = false;
      } else {
        aviEl.textContent = "";
        aviEl.hidden = true;
      }
    }
    if (!eventos.length) {
      var vacio = document.createElement("div");
      vacio.className = "empty-state";
      vacio.textContent = "Sin movimientos hoy.";
      body.appendChild(vacio);
      return;
    }
    var lista = document.createElement("ol");
    lista.className = "aforo-tl__list";
    eventos.forEach(function (ev) {
      var esEntrada = ev.sentido === "entrada";
      var row = document.createElement("li");
      row.className = "aforo-tl__row " + (esEntrada ? "aforo-tl__row--in" : "aforo-tl__row--out");

      var dot = document.createElement("span");
      dot.className = "aforo-tl__dot";
      dot.setAttribute("aria-hidden", "true");
      row.appendChild(dot);

      var hora = document.createElement("span");
      hora.className = "aforo-tl__hora tnum";
      hora.textContent = ev.hora || "";
      row.appendChild(hora);

      var badge = document.createElement("span");
      badge.className = "aforo-tl__badge";
      badge.textContent = esEntrada ? "▲ Entrada" : "▼ Salida";
      row.appendChild(badge);

      var delta = document.createElement("span");
      delta.className = "aforo-tl__delta tnum";
      delta.textContent = (ev.delta > 0 ? "+" : "") + ev.delta;
      row.appendChild(delta);

      var mini = document.createElement("img");
      mini.className = "aforo-tl__thumb";
      mini.alt = "Captura del " + (ev.hora || "acceso") + (ev.lugar ? " · " + ev.lugar : "");
      mini.loading = "lazy";
      if (ev.foto) {
        mini.src = ev.foto;
        mini.onerror = function () { mini.classList.add("aforo-tl__thumb--sinfoto"); };
        mini.onclick = function () {
          var t = (ev.persona && ev.persona.nombre) ? ev.persona.nombre : ("Acceso " + (ev.hora || ""));
          if (window.verFoto) { window.verFoto(ev.foto, t); }
          else if (window.rfLightbox) { window.rfLightbox(ev.foto, t); }
        };
      } else {
        mini.classList.add("aforo-tl__thumb--sinfoto");
      }
      row.appendChild(mini);

      var info = document.createElement("span");
      info.className = "aforo-tl__info";
      if (ev.persona && ev.persona.url) {
        var a = document.createElement("a");
        a.className = "aforo-tl__nombre";
        a.href = ev.persona.url;
        a.textContent = ev.persona.nombre || "Persona";
        info.appendChild(a);
      } else if (ev.persona && ev.persona.nombre) {
        var n = document.createElement("span");
        n.className = "aforo-tl__nombre";
        n.textContent = ev.persona.nombre;
        info.appendChild(n);
      } else {
        var sin = document.createElement("span");
        sin.className = "aforo-tl__chip";
        sin.textContent = "Sin identificar";
        info.appendChild(sin);
      }
      if (ev.lugar) {
        var lug = document.createElement("span");
        lug.className = "aforo-tl__lugar";
        lug.textContent = ev.lugar;
        info.appendChild(lug);
      }
      row.appendChild(info);

      var tras = document.createElement("span");
      tras.className = "aforo-tl__tras tnum";
      tras.title = "Aforo tras este movimiento";
      tras.textContent = ev.aforo_tras;
      row.appendChild(tras);

      lista.appendChild(row);
    });
    body.appendChild(lista);
    body.scrollTop = body.scrollHeight;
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
    if (body) { body.innerHTML = '<div class="empty-state">Cargando movimientos…</div>'; }
    dashAjaxGet("accionesAjax.php?a=8", function (r) {
      if (!r || r.ok !== true) {
        if (body) { body.innerHTML = '<div class="empty-state">No se ha podido cargar la evolución del aforo.</div>'; }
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
