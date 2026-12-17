<?php
declare(strict_types=1);

/*
 * requires_paths_test.php — guarda contra rutas de include rotas.
 *
 * Un `require_once __DIR__ . "/..."` que apunte a un fichero inexistente
 * provoca un error fatal y deja la página en blanco (p. ej. la ficha de
 * persona). Este test resuelve estáticamente esas rutas y falla si alguna
 * no existe. No necesita BD ni navegador.
 */

$root = dirname(__DIR__);

function exige(bool $cond, string $msg): void
{
    if (!$cond) {
        throw new RuntimeException('CONTRATO ROTO: ' . $msg);
    }
    echo "OK: $msg\n";
}

$iter = new RecursiveIteratorIterator(
    new RecursiveDirectoryIterator($root . '/admin', FilesystemIterator::SKIP_DOTS)
);
$files = [];
foreach ($iter as $f) {
    if ($f->isFile() && $f->getExtension() === 'php') {
        $files[] = $f;
    }
}
foreach (['libs', 'tools'] as $d) {
    $it = new RecursiveIteratorIterator(
        new RecursiveDirectoryIterator($root . '/' . $d, FilesystemIterator::SKIP_DOTS)
    );
    foreach ($it as $f) {
        if ($f->isFile() && $f->getExtension() === 'php') {
            $files[] = $f;
        }
    }
}

$revisados = 0;
$rotos = [];
foreach ($files as $f) {
    $contenido = (string)file_get_contents($f->getPathname());
    if (preg_match_all('/require(?:_once)?\s*\(?\s*__DIR__\s*\.\s*(["\'])([^"\']+)\1/i', $contenido, $m, PREG_SET_ORDER)) {
        foreach ($m as $match) {
            $rel = $match[2];
            $resuelto = $f->getPath() . '/' . ltrim($rel, '/');
            $revisados++;
            if (!is_file($resuelto)) {
                $rotos[] = $f->getPathname() . ': ' . $rel;
            }
        }
    }
}

exige($revisados > 0, 'se encontraron includes con __DIR__ que revisar');
exige($rotos === [], 'todas las rutas require_once con __DIR__ existen' . ($rotos ? ' — rotas: ' . implode('; ', $rotos) : ''));

/* Guarda explícita de la ficha de persona: brand.php debe resolverse a admin/includes/brand.php */
$edit = (string)file_get_contents($root . '/admin/pages/visitantes/edit.php');
exige(
    strpos($edit, 'require_once __DIR__ . "/../../includes/brand.php";') !== false,
    'la ficha de persona carga admin/includes/brand.php con la ruta correcta'
);
exige(
    is_file($root . '/admin/pages/visitantes/../../includes/brand.php'),
    'la ruta relativa de brand.php desde la ficha existe'
);

echo "Todas las comprobaciones de rutas de include pasaron.\n";
