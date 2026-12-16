<?php
/**
 * Manifiesto PWA por instancia.
 *
 * Se sirve como `application/manifest+json` y usa la identidad de
 * admin/includes/brand.php (RF_BRAND_*). La ruta pública termina en
 * `manifest.php`; el panel-gate la deja pasar sin cookie para que Chrome pueda
 * instalar la app.
 */
require_once __DIR__ . '/includes/brand.php';

header('Content-Type: application/manifest+json; charset=utf-8');
header('Cache-Control: public, max-age=300');

// El manifest no conoce la cookie de tema: usa la identidad profesional/neutra
// por defecto. Las instancias que sobrescriben RF_BRAND_* (p. ej. ojos) se
// respetan mediante los helpers de brand.php.
$tema = 'pro';
$start = './';
$icons = [
    [
        'src' => rf_brand_icon_rel(192, $tema),
        'sizes' => '192x192',
        'type' => 'image/png',
        'purpose' => 'any',
    ],
    [
        'src' => rf_brand_icon_rel(512, $tema),
        'sizes' => '512x512',
        'type' => 'image/png',
        'purpose' => 'any',
    ],
    [
        'src' => rf_brand_maskable_icon_rel($tema),
        'sizes' => '512x512',
        'type' => 'image/png',
        'purpose' => 'maskable',
    ],
];

echo json_encode([
    'id' => './',
    'name' => rf_brand_name($tema),
    'short_name' => rf_brand_short($tema),
    'description' => rf_brand_desc($tema),
    'start_url' => './',
    'scope' => './',
    'display' => 'standalone',
    'display_override' => ['standalone', 'minimal-ui'],
    'background_color' => rf_brand_bg_color($tema),
    'theme_color' => rf_brand_theme_color($tema),
    'orientation' => 'portrait',
    'lang' => 'es-ES',
    'icons' => $icons,
], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES | JSON_PRETTY_PRINT);
