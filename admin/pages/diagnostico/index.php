<?php

declare(strict_types=1);

/*
 * Diagnóstico de encuadre de caras — controlador.
 *
 * Página READ-ONLY: solo LEE el informe cacheado que genera el CLI
 * motor/diagnostico_caras.py. La única acción de escritura es lanzar ese CLI
 * en segundo plano cuando el operador pulsa "Actualizar" (?actualizar=1), y el
 * propio CLI escribe el JSON + el log (append). El panel nunca toca la BD.
 *
 * El CLI es PESADO (carga InsightFace y decodifica vídeos), por eso se lanza
 * SIEMPRE en background y la vista únicamente lee el JSON cacheado.
 */

$diagBase     = rtrim(RUTA_PROYECTO, "/");
$diagJsonPath = $diagBase . "/motor/diagnostics/caras.json";
$diagScript   = $diagBase . "/motor/diagnostico_caras.py";
$diagLogPath  = $diagBase . "/motor/logs/diagnostico_caras.log";
$diagLocalId  = (int)($_SESSION["local_id"] ?? 0);

/** mtime seguro (0 si no existe). */
$diag_mtime = static function (string $path): int {
    $m = @filemtime($path);
    return $m === false ? 0 : (int)$m;
};

$diagError    = "";
$diagLanzado  = false;

/* ------------------------------------------------------------------ *
 * Acción: lanzar el informe en segundo plano (un clic = un lanzamiento).
 * ------------------------------------------------------------------ */
if ((string)($_GET["actualizar"] ?? "") === "1") {
    if (!isset($_SESSION["user"])) {
        $diagError = "Sesión no válida: vuelve a iniciar sesión.";
    } elseif ($diagLocalId <= 0) {
        $diagError = "No se ha podido identificar el local de la sesión.";
    } else {
        // No relanzar si ya hay un informe en curso (evita duplicar el proceso pesado).
        $diagEnCurso = isset($_SESSION["diag_launch_ts"])
            && (time() - (int)$_SESSION["diag_launch_ts"]) < 600
            && $diag_mtime($diagJsonPath) <= (int)($_SESSION["diag_json_mtime_pre"] ?? 0);

        if (!$diagEnCurso) {
            // El CLI crea el directorio del JSON; el log necesita el suyo antes del redirect.
            @mkdir(dirname($diagLogPath), 0777, true);
            @mkdir(dirname($diagJsonPath), 0777, true);

            // Todas las rutas/argumentos escapados. Lanzamiento en background.
            $cmd = escapeshellarg(RUTA_PYTHON)
                 . " " . escapeshellarg($diagScript)
                 . " --ruta " . escapeshellarg($diagBase . "/")
                 . " --local " . escapeshellarg((string)$diagLocalId)
                 . " --json " . escapeshellarg($diagJsonPath)
                 . " >> " . escapeshellarg($diagLogPath) . " 2>&1 &";

            @exec($cmd);

            $_SESSION["diag_launch_ts"]        = time();
            $_SESSION["diag_json_mtime_pre"]   = $diag_mtime($diagJsonPath);
        }
        $diagLanzado = true;
    }
}

/* ------------------------------------------------------------------ *
 * Estado "generando": lanzado y el JSON todavía no se ha reescrito.
 * ------------------------------------------------------------------ */
$diagGenerando = isset($_SESSION["diag_launch_ts"])
    && (time() - (int)$_SESSION["diag_launch_ts"]) < 600
    && $diag_mtime($diagJsonPath) <= (int)($_SESSION["diag_json_mtime_pre"] ?? 0);

if (!$diagGenerando && isset($_SESSION["diag_launch_ts"])) {
    unset($_SESSION["diag_launch_ts"], $_SESSION["diag_json_mtime_pre"]);
}

/* ------------------------------------------------------------------ *
 * Leer el informe cacheado. Nunca fatal: si falta o está corrupto -> null.
 * ------------------------------------------------------------------ */
$diagInforme = null;
if (is_readable($diagJsonPath)) {
    $diagRaw = @file_get_contents($diagJsonPath);
    if ($diagRaw !== false) {
        $diagDecoded = json_decode($diagRaw, true);
        if (is_array($diagDecoded)
            && isset($diagDecoded["filas"])
            && is_array($diagDecoded["filas"])) {
            $diagInforme = $diagDecoded;
        }
    }
}

/* ------------------------------------------------------------------ *
 * Salud de la ingesta a BD (clasificadorV2.php). Si el daemon queda vivo pero
 * sin guardar (p. ej. conexión MySQL muerta), las caras se apilan en
 * motor/caras/ y el listado sale vacío en silencio. Esta señal lo denuncia.
 * ------------------------------------------------------------------ */
require_once __DIR__ . "/../../../libs/ingesta_salud.php";
$diagPendientes = ingesta_escanear_pendientes($diagBase . "/motor/caras");
$diagIngesta = ingesta_estado(
    (int)$diagPendientes["total"],
    (int)$diagPendientes["mas_antiguo"],
    ingesta_ultima_estancia_ts($diagLocalId),
    time()
);

/* ------------------------------------------------------------------ *
 * Puerta de NACIMIENTO (2026-12-10): resumen de birth_gate_audit.
 * Solo lectura. Permite ver en el panel, en modo real, cuántas altas se
 * permiten, cuántas quedan pendientes o tentativas y por qué vía.
 * ------------------------------------------------------------------ */
$diagBirth = ["total" => 0, "por_decision" => [], "por_path" => [],
              "ultimos" => []];
$diagBirthPath = $diagBase . "/motor/stream_published/birth_gate_audit_"
               . $diagLocalId . ".jsonl";
if (is_readable($diagBirthPath)) {
    $diagBirthLines = @file($diagBirthPath, FILE_IGNORE_NEW_LINES | FILE_SKIP_EMPTY_LINES);
    if (is_array($diagBirthLines)) {
        $diagBirthLines = array_slice($diagBirthLines, -500);
        $diagDesconocidas = 0;
        foreach (array_reverse($diagBirthLines) as $diagLine) {
            $diagRow = json_decode($diagLine, true);
            if (!is_array($diagRow)) {
                $diagDesconocidas++;
                continue;
            }
            $diagBirth["total"]++;
            $dec = (string)($diagRow["decision"] ?? "?");
            $path = (string)($diagRow["path"] ?? "?");
            $diagBirth["por_decision"][$dec] = ($diagBirth["por_decision"][$dec] ?? 0) + 1;
            $diagBirth["por_path"][$path] = ($diagBirth["por_path"][$path] ?? 0) + 1;
            if (count($diagBirth["ultimos"]) < 12) {
                $diagBirth["ultimos"][] = [
                    "ts" => (int)($diagRow["ts"] ?? 0),
                    "camara" => (string)($diagRow["camera_id"] ?? ""),
                    "via" => $path,
                    "decision" => $dec,
                    "motivo" => (string)($diagRow["reason"] ?? ""),
                    "persona" => (string)($diagRow["person"] ?? ""),
                    "parecido" => (string)($diagRow["posible_duplicado_de"] ?? ""),
                ];
            }
        }
        if ($diagDesconocidas > 0) {
            $diagBirth["desconocidas"] = $diagDesconocidas;
        }
    }
}

require __DIR__ . "/list.php";
require __DIR__ . "/f13.php";
