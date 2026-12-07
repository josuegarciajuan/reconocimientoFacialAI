/*
 * filterbar.js — barra de filtros adaptable y reutilizable del panel.
 *
 * Mejora progresiva sobre el marcado existente `.filter-bar`:
 *   - aspecto de tarjeta y disposición responsiva;
 *   - botón "Más filtros" para los campos marcados con data-advance="1";
 *   - chips de filtros activos con borrado individual;
 *   - botón "Limpiar filtros" (restaura los valores por defecto del servidor);
 *   - envío con Enter;
 *   - persistencia en la URL (botón Atrás y enlaces profundos);
 *   - foco gestionado al abrir/cerrar "Más filtros".
 *
 * Seguridad: los chips se construyen con textContent (nunca innerHTML con
 * datos de la BD/URL) para no reinterpretar como HTML un nombre almacenado.
 *
 * Si JavaScript falla o no está disponible, todos los campos siguen visibles
 * y los botones/`buscar()` originales siguen funcionando.
 */
(function (window, document) {
  "use strict";

  /* Etiquetas conocidas; si no, se usa el <label for> del propio campo. */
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

  /* Parámetros de navegación que NO deben tocarse al reaplicar filtros. */
  var PROPIOS = { page: 1, tab: 1, sub: 1, accion: 1, mode: 1, id: 1 };

  function controles(barra) {
    return Array.prototype.slice.call(
      barra.querySelectorAll("input[id], select[id]")
    ).filter(function (el) {
      return el.type !== "hidden" && !el.disabled;
    });
  }

  function esInactivo(el) {
    if (el.tagName === "SELECT") {
      var opt = el.options[el.selectedIndex];
      var t = opt ? (opt.textContent || "").trim() : "";
      return t === "Todas" || t === "Todos" || t === "-" || el.value === "-" || el.value === "";
    }
    if (el.type === "checkbox") { return !el.checked; }
    return (el.value || "").trim() === "";
  }

  function valorTexto(el) {
    if (el.tagName === "SELECT") {
      var opt = el.options[el.selectedIndex];
      var t = opt ? (opt.textContent || "").trim() : "";
      return (t === "Todas" || t === "Todos" || t === "-") ? "" : t;
    }
    if (el.type === "checkbox") { return el.checked ? "Sí" : ""; }
    return (el.value || "").trim();
  }

  function etiquetaDe(barra, el) {
    if (ETIQUETA[el.id]) { return ETIQUETA[el.id]; }
    var lab = barra.querySelector('label[for="' + cssEscape(el.id) + '"]');
    if (!lab) { lab = document.querySelector('label[for="' + cssEscape(el.id) + '"]'); }
    return lab ? (lab.textContent || "").trim() : el.id;
  }

  /* CSS.escape no existe en navegadores antiguos: fallback mínimo. */
  function cssEscape(s) {
    if (window.CSS && window.CSS.escape) { return window.CSS.escape(s); }
    return String(s).replace(/["\\]/g, "\\$&");
  }

  /* ¿El valor del campo difiere de su valor inicial renderizado? Evita que
     el rango de fechas por defecto aparezca siempre como filtro "activo". */
  function esCambiado(el) {
    if (el.dataset.rfInit === undefined) { return !esInactivo(el); }
    return el.value !== el.dataset.rfInit;
  }

  function activo(el) {
    if (el.type === "checkbox") { return el.checked; }
    if (esInactivo(el)) { return false; }
    return esCambiado(el);
  }

  /* Construye la URL de resultados preservando el resto de parámetros y
     escribiendo cada filtro por su id. Es el mismo contrato que ya leen los
     endpoints (`camara`, `persona_id`, `desde`, ...). */
  function urlConFiltros(barra) {
    var url = new URL(window.location.href);
    controles(barra).forEach(function (el) {
      var clave = el.id;
      if (!clave || PROPIOS[clave]) { return; }
      if (el.type === "checkbox") {
        if (el.checked) { url.searchParams.set(clave, "1"); }
        else { url.searchParams.delete(clave); }
        return;
      }
      if (esInactivo(el) || !esCambiado(el)) {
        url.searchParams.delete(clave);
      } else {
        url.searchParams.set(clave, el.value);
      }
    });
    /* Marca de búsqueda explícita usada por varios listados. */
    url.searchParams.set("buscar", "1");
    return url.toString();
  }

  function navegar(barra) {
    /* Si la página expone buscar(), respétalo: encapsula su propia lógica de
       URL y descarga. Si no, reaplicamos de forma genérica. */
    if (typeof window.buscar === "function") {
      try { window.buscar(); return; } catch (e) { /* seguir genérico */ }
    }
    window.location.href = urlConFiltros(barra);
  }

  function mejorar(barra) {
    if (barra.dataset.rfFilterReady === "1") { return; }
    barra.dataset.rfFilterReady = "1";
    barra.classList.add("rf-filterbar");

    var todos = controles(barra);
    /* Guarda el valor inicial para distinguir "por defecto" de "elegido". */
    todos.forEach(function (el) {
      if (el.type === "checkbox") { el.dataset.rfInit = el.checked ? el.value : ""; }
      else { el.dataset.rfInit = el.value; }
    });

    /* —— Agrupar filtros secundarios (data-advance="1") —— */
    var avanzados = [];
    Array.prototype.slice.call(barra.querySelectorAll(".filter-item")).forEach(function (it) {
      if (it.querySelector("[data-advance='1']")) { avanzados.push(it); }
    });

    var moreWrap = null;
    var toggle = null;
    if (avanzados.length) {
      moreWrap = document.createElement("div");
      moreWrap.className = "rf-filterbar__more";
      moreWrap.setAttribute("hidden", "");
      moreWrap.id = "rf-more-" + (barra.dataset.rfFilterReady || "");
      avanzados.forEach(function (it) {
        it.parentNode.removeChild(it);
        moreWrap.appendChild(it);
      });
      barra.appendChild(moreWrap);

      toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "rf-filterbar__toggle";
      toggle.setAttribute("aria-expanded", "false");
      toggle.setAttribute("aria-controls", moreWrap.id);

      var labelTxt = document.createTextNode("⚙ Más filtros ");
      var count = document.createElement("span");
      count.className = "rf-filterbar__count";
      count.hidden = true;
      count.textContent = "0";
      toggle.appendChild(labelTxt);
      toggle.appendChild(count);

      toggle.addEventListener("click", function () {
        var abrir = moreWrap.hasAttribute("hidden");
        if (abrir) {
          moreWrap.removeAttribute("hidden");
        } else {
          moreWrap.setAttribute("hidden", "");
        }
        toggle.setAttribute("aria-expanded", abrir ? "true" : "false");
        toggle.classList.toggle("is-open", abrir);
        if (abrir) {
          var primer = moreWrap.querySelector("input, select");
          if (primer) { primer.focus(); }
        }
      });
      /* Cerrar con Escape devuelve el foco al botón. */
      moreWrap.addEventListener("keydown", function (ev) {
        if (ev.key === "Escape") {
          moreWrap.setAttribute("hidden", "");
          toggle.setAttribute("aria-expanded", "false");
          toggle.classList.remove("is-open");
          toggle.focus();
        }
      });
      barra.insertBefore(toggle, moreWrap);
    }

    /* —— Chips + limpiar —— */
    var chips = document.createElement("div");
    chips.className = "rf-filterbar__chips";
    chips.setAttribute("aria-live", "polite");

    var limpiar = document.createElement("button");
    limpiar.type = "button";
    limpiar.className = "rf-filterbar__clear";
    limpiar.textContent = "✕ Limpiar filtros";
    limpiar.hidden = true;

    function refrescar() {
      chips.textContent = "";
      var activos = 0;
      todos.forEach(function (el) {
        if (!el.id || !activo(el)) { return; }
        activos++;
        var chip = document.createElement("span");
        chip.className = "rf-filterbar__chip";

        var b = document.createElement("b");
        b.textContent = etiquetaDe(barra, el) + ":";
        chip.appendChild(b);
        chip.appendChild(document.createTextNode(" " + valorTexto(el) + " "));

        var quitar = document.createElement("button");
        quitar.type = "button";
        quitar.setAttribute("aria-label", "Quitar filtro " + etiquetaDe(barra, el));
        quitar.textContent = "✕";
        quitar.addEventListener("click", function () {
          if (el.type === "checkbox") { el.checked = false; }
          else if (el.tagName === "SELECT") { el.selectedIndex = 0; }
          else if (el.dataset.rfInit !== undefined) { el.value = el.dataset.rfInit; }
          else { el.value = ""; }
          refrescar();
          navegar(barra);
        });
        chip.appendChild(quitar);
        chips.appendChild(chip);
      });
      limpiar.hidden = activos === 0;
      if (toggle) {
        var c = toggle.querySelector(".rf-filterbar__count");
        if (c) {
          c.hidden = activos === 0;
          c.textContent = String(activos);
        }
      }
    }

    limpiar.addEventListener("click", function () {
      /* Restaura valores iniciales y navega sin filtros -> vuelve a los
         valores por defecto del servidor. */
      todos.forEach(function (el) {
        if (!el.id) { return; }
        if (el.type === "checkbox") { el.checked = false; }
        else if (el.tagName === "SELECT") { el.selectedIndex = 0; }
        else if (el.dataset.rfInit !== undefined) { el.value = el.dataset.rfInit; }
        else { el.value = ""; }
      });
      refrescar();
      navegar(barra);
    });

    /* —— Enter aplica el filtro sin recargar por submit accidental —— */
    barra.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" && ev.target && ev.target.tagName !== "BUTTON") {
        ev.preventDefault();
        navegar(barra);
      }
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
