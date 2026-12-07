<?php

/*
 * face_thumb.php — componente reutilizable "Cara / Foto completa".
 *
 * Genera la miniatura de una cara con dos acciones superpuestas:
 *   - Cara: abre el retrato procesado (caras_procesadas/<id>.jpg).
 *   - Foto completa: abre el frame completo (fotos_originales/<id>.jpg) si existe.
 *
 * En escritorio las acciones aparecen al pasar el ratón o al enfocar; en táctil
 * quedan visibles. Requiere libs/fotos.php (foto_url) y libs/photo_images.php
 * (foto_original_url). Ver admin/files/sections.css (.rf-face-thumb).
 */

require_once __DIR__ . "/fotos.php";
require_once __DIR__ . "/photo_images.php";

if (!function_exists("rf_js_quote")) {
    /** Escapa una cadena para incrustarla en un onclick JavaScript. */
    function rf_js_quote(string $s): string
    {
        return htmlspecialchars(str_replace(["\\", "'"], ["\\\\", "\\'"], $s), ENT_QUOTES);
    }
}

/**
 * Renderiza el componente Cara / Foto completa.
 *
 * @param int    $foto_id   id de fila en `fotos`
 * @param string $fecha     texto de fecha para el título del visor
 * @param string $contexto  texto extra (p. ej. cámara) para el title
 * @param string $clase     clase extra para el contenedor
 * @param bool   $solo_si_existe  si true y no hay imagen de cara, devuelve ""
 */
function rf_face_thumb(int $foto_id, string $fecha = "", string $contexto = "", string $clase = "", bool $solo_si_existe = true): string
{
    $img = foto_url($foto_id);
    if ($img === "") {
        return $solo_si_existe ? "" : '<span class="text-xs text-gray-500">—</span>';
    }
    $orig = foto_original_url($foto_id);
    $titulo_cara = trim($fecha . " · cara");
    $titulo_full = trim($fecha . " · foto completa");
    $alt = $contexto !== "" ? htmlspecialchars($contexto, ENT_QUOTES) : "Cara " . $foto_id;

    $html  = '<div class="rf-face-thumb ' . htmlspecialchars($clase, ENT_QUOTES) . '">';
    $html .= '<img src="' . htmlspecialchars($img, ENT_QUOTES) . '" alt="' . $alt . '" loading="lazy"'
           . ' onclick="verFoto(\'' . rf_js_quote($img) . '\',\'' . rf_js_quote($titulo_cara) . '\')">';
    $html .= '<div class="rf-face-actions">';
    $html .= '<button type="button" onclick="event.stopPropagation();verFoto(\'' . rf_js_quote($img) . '\',\'' . rf_js_quote($titulo_cara) . '\')">Cara</button>';
    if ($orig !== "") {
        $html .= '<button type="button" onclick="event.stopPropagation();verFoto(\'' . rf_js_quote($orig) . '\',\'' . rf_js_quote($titulo_full) . '\')">Foto completa</button>';
    } else {
        $html .= '<span class="rf-face-actions__off" title="El frame completo de esta foto no está disponible">Sin foto completa</span>';
    }
    $html .= '</div></div>';
    return $html;
}
