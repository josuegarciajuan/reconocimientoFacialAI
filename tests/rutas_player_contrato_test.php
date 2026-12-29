<?php

/*
 * Guardas estáticas del reproductor de rutas (sin BD ni navegador).
 * Evitan regresiones ya vistas en producción:
 *   - URLs AJAX relativas al directorio equivocado (404 -> «Ruta no encontrada»);
 *   - visor 3D sin encaje CSS (canvas con estilos nativos de three.js);
 *   - barra temporal sin las marcas de los eventos.
 *
 * Ejecutar: php tests/rutas_player_contrato_test.php   (exit 0 = OK)
 */

$raiz = dirname(__DIR__);
$js = (string)file_get_contents($raiz . "/admin/pages/rutas/javascript.php");
$list = (string)file_get_contents($raiz . "/admin/pages/rutas/list.php");
$css = (string)file_get_contents($raiz . "/admin/files/sections.css");

$fallos = 0;
$total = 0;
function ok2(bool $cond, string $msg): void
{
    global $fallos, $total;
    $total++;
    if ($cond) {
        echo "PASS  $msg\n";
    } else {
        $fallos++;
        echo "FAIL  $msg\n";
    }
}

/* --- URLs AJAX ------------------------------------------------------ */
ok2(strpos($js, "pages/rutas/acciones_ajax.php") !== false, "1. El reproductor conoce la ruta real del endpoint");
ok2(strpos($js, "RF_AJAX_RUTAS") !== false, "1. Existe la base RF_AJAX_RUTAS");
ok2(!preg_match('/fetch\s*\(\s*["\']acciones_ajax\.php/', $js), "1. Ninguna llamada fetch relativa a acciones_ajax.php");
ok2(!preg_match('/PlayerCargarDesde\s*\(\s*["\']acciones_ajax\.php/', $js), "1. Ningún PlayerCargarDesde relativo");
ok2(strpos($js, "RF_AJAX_RUTAS + \"?a=6") !== false, "1. a=6 usa la base");
ok2(strpos($js, "RF_AJAX_RUTAS + \"?a=7") !== false, "1. a=7 usa la base");
ok2(strpos($js, "ajaxBase + '?a=5'") !== false, "1. a=5 (maqueta 3D) usa la base");

/* --- Visor 3D encajado ---------------------------------------------- */
ok2(strpos($css, "#camino3dWrap") !== false && strpos($css, "#camino3dWrap canvas") !== false, "2. CSS del canvas 3D presente");
ok2(strpos($css, "overflow: hidden") !== false, "2. El contenedor 3D recorta el canvas");
ok2(strpos($list, 'id="camino3dWrap"') !== false && strpos($list, 'style="height:460px') === false, "2. El contenedor 3D no fija altura inline obsoleta");

/* --- Barra temporal con eventos ------------------------------------- */
ok2(strpos($list, 'id="caminoTimeline"') !== false && strpos($list, 'id="caminoTicks"') !== false, "3. Markup de la barra temporal con marcas");
ok2(strpos($js, "function PlayerRenderTicks") !== false, "3. Existe PlayerRenderTicks");
ok2(strpos($js, "PlayerRenderTicks();") !== false, "3. Las marcas se pintan al cargar la ruta");
ok2(strpos($css, ".camino-tick ") !== false || strpos($css, ".camino-tick{") !== false || strpos($css, ".camino-tick {") !== false, "3. Estilo de las marcas");

/* --- Velocidad objetivo en segundos --------------------------------- */
ok2(strpos($js, "duracion / segundos") !== false, "4. El objetivo de «Ver jornada en» se divide en segundos");
ok2(strpos($js, "duracion / (min * 60)") === false, "4. Sin la fórmula antigua (objetivo 60 veces mayor)");

/* --- 2D de una sola ubicación --------------------------------------- */
ok2(strpos($js, "unicaPosicion2d") !== false, "5. Las rutas sin desplazamiento se centran en el 2D");

echo "\n$total tests, $fallos fallos\n";
exit($fallos ? 1 : 0);
