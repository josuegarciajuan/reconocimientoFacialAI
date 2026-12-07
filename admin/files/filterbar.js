/*
 * filterbar.js — barra de filtros adaptable y reutilizable del panel.
 *
 * Mejora progresiva sobre el marcado existente `.filter-bar`: no cambia los
 * ids ni las funciones buscar() de cada listado. Añade:
 *   - aspecto de tarjeta y disposición responsiva;
 *   - botón "Más filtros" para los campos marcados con data-advance="1";
 *   - chips de filtros activos;
 *   - botón "Limpiar filtros";
 *   - panel desplegable en móvil.
 *
 * Si JavaScript falla o no está disponible, todos los campos siguen visibles.
 */
(function (window, document) {
  "use strict";

  var ETIQUETA = {
    camara: "Cámara",
    linea: "Línea",
    trayectoria: "Dirección",
    persona_id: "Persona",
    desde: "Desde",
    hasta: "Hasta",
    trabajador: "Trabajadores",
    buscador: "Búsqueda"
  };

  function valorDe(el) {
    if (!el) return "";
    if (el.type === "checkbox") return el.checked ? "1" : "";
    return (el.value || "").trim();
  }

  function textoVisible(el) {
    if (el.tagName === "SELECT") {
      var opt = el.options[el.selectedIndex];
      var t = opt ? (opt.textContent || "").trim() : "";
      return (t === "Todas" || t === "Todos" || t === "-") ? "" : t;
    }
    if (el.type === "checkbox") return el.checked ? "Sí" : "";
    return valorDe(el);
  }

  function etiquetaDe(id) {
    if (ETIQUETA[id]) return ETIQUETA[id];
    var lab = document.querySelector('label[for="' + id + '"]');
    return lab ? (lab.textContent || "").trim() : id;
  }

  function mejorar(barra) {
    if (barra.dataset.rfFilterReady === "1") return;
    barra.dataset.rfFilterReady = "1";
    barra.classList.add("rf-filterbar");

    var items = Array.prototype.slice.call(barra.querySelectorAll(".filter-item"));
    var avanzados = [];
    items.forEach(function (it) {
      var control = it.querySelector("[data-advance='1']");
      if (control) { avanzados.push(it); }
    });

    // Contenedor de avanzados
    var moreWrap = null;
    var toggle = null;
    if (avanzados.length) {
      moreWrap = document.createElement("div");
      moreWrap.className = "rf-filterbar__more";
      moreWrap.setAttribute("hidden", "");
      avanzados.forEach(function (it) {
        it.parentNode.removeChild(it);
        moreWrap.appendChild(it);
      });
      barra.appendChild(moreWrap);

      toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "rf-filterbar__toggle";
      toggle.setAttribute("aria-expanded", "false");
      toggle.innerHTML = "⚙ Más filtros <span class='rf-filterbar__count' hidden>0</span>";
      toggle.addEventListener("click", function () {
        var abierto = !moreWrap.hasAttribute("hidden");
        if (abierto) { moreWrap.setAttribute("hidden", ""); }
        else { moreWrap.removeAttribute("hidden"); }
        toggle.setAttribute("aria-expanded", abierto ? "false" : "true");
        toggle.classList.toggle("is-open", !abierto);
      });
      barra.insertBefore(toggle, moreWrap);
    }

    // Chips + limpiar
    var chips = document.createElement("div");
    chips.className = "rf-filterbar__chips";
    var limpiar = document.createElement("button");
    limpiar.type = "button";
    limpiar.className = "rf-filterbar__clear";
    limpiar.textContent = "✕ Limpiar filtros";
    limpiar.hidden = true;

    function controles() {
      return Array.prototype.slice.call(barra.querySelectorAll("input[id], select[id], input[type='checkbox']"));
    }

    function refrescar() {
      chips.innerHTML = "";
      var activos = 0;
      controles().forEach(function (el) {
        if (!el.id) return;
        var tv = textoVisible(el);
        if (tv === "") return;
        activos++;
        var chip = document.createElement("span");
        chip.className = "rf-filterbar__chip";
        chip.innerHTML = "<b>" + etiquetaDe(el.id) + ":</b> " + tv +
          " <button type='button' aria-label='Quitar filtro'>✕</button>";
        chip.querySelector("button").addEventListener("click", function () {
          if (el.type === "checkbox") { el.checked = false; }
          else if (el.tagName === "SELECT") { el.selectedIndex = 0; }
          else { el.value = ""; }
          el.dispatchEvent(new Event("change", { bubbles: true }));
          refrescar();
        });
        chips.appendChild(chip);
      });
      limpiar.hidden = activos === 0;
      if (toggle) {
        var count = toggle.querySelector(".rf-filterbar__count");
        if (count) {
          count.hidden = activos === 0;
          count.textContent = String(activos);
        }
      }
    }

    limpiar.addEventListener("click", function () {
      controles().forEach(function (el) {
        if (!el.id) return;
        if (el.type === "checkbox") { el.checked = false; }
        else if (el.tagName === "SELECT") { el.selectedIndex = 0; }
        else if (el.classList.contains("datepicker")) { /* no borrar fechas por defecto */ }
        else { el.value = ""; }
        el.dispatchEvent(new Event("change", { bubbles: true }));
      });
      refrescar();
    });

    barra.appendChild(chips);
    barra.appendChild(limpiar);

    barra.addEventListener("input", refrescar);
    barra.addEventListener("change", refrescar);
    refrescar();
  }

  function init() {
    Array.prototype.slice.call(document.querySelectorAll(".filter-bar")).forEach(mejorar);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})(window, document);
