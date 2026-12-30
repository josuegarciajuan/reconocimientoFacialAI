<?php
declare(strict_types=1);

/**
 * Regresión: los listados server-side deben normalizar las fechas que envía el
 * datepicker del panel ("M/DD hh:mm A", p. ej. "12/09 12:00 AM") a formato SQL
 * con `rango_a_sql()`.
 *
 * Si se pasa el valor crudo al `WHERE`, MySQL no casa ninguna fila y el listado
 * aparece vacío aunque existan datos (bug de Cruces, Fichajes y Rutas).
 */

$endpoint = file_get_contents(__DIR__ . '/../admin/datatables.php');
if ($endpoint === false) {
    throw new RuntimeException('No se pudo leer admin/datatables.php');
}

$lines = preg_split('/\R/', $endpoint);
foreach ($lines as $index => $line) {
    if (strpos($line, "\$_GET['desde']") === false && strpos($line, "\$_GET['hasta']") === false) {
        continue;
    }
    if (strpos($line, 'rango_a_sql') === false && strpos($line, 'rango_fechas_a_sql') === false) {
        throw new RuntimeException(
            'Fecha del panel sin normalizar con rango_a_sql()/rango_fechas_a_sql() en la línea ' . ($index + 1)
        );
    }
}

/* El listado de cruces debe pintar la foto real del cruce, no un guion fijo. */
if (strpos($endpoint, 'motor/fotos_lineas/') === false) {
    throw new RuntimeException('El listado de cruces no renderiza la foto del cruce');
}

echo "datatables_date_range_test.php: OK\n";
