# JosVision · Operación

## 1. Verificación completa (un solo comando)

```bash
# desde la raíz del worktree/checkout; directorio de resultados NUEVO (no debe existir con contenido)
python3 labs/josvision/verify_lab00.py --out /tmp/opencode/josvision-lab00-$(date +%s) \
        --summary docs/josvision/evidencia/lab00-resumen.json   # --summary es opcional
```

Intérprete: `/usr/bin/python3` 3.10 (solo herramientas de construcción y pytest del sistema; **no** modifica paquetes ni el Python del sistema).
Devuelve `0` si todo pasa y `1` si falla un paso obligatorio; emite un resumen humano y `results.json`.
Pasos: `build · install · import · static · demo · replay · counts · ext · report · tests · plan · regress`.
Sin red ni descargas: `pip wheel --no-build-isolation --no-index`, `pip install --no-index --no-deps`.

Valores a ver en T01: episodio derecho `start=1 000 000 µs`, confirmación `1 150 000`, fin `31 000 000`, cierre confirmado `31 200 000`.

## 2. Instalación limpia a mano

```bash
python3 -m venv /tmp/opencode/jv-venv                      # sin --system-site-packages
python3 -m pip wheel --no-build-isolation --no-deps --no-index -w /tmp/opencode/jv-dist packages/josvision labs/josvision
/tmp/opencode/jv-venv/bin/python -m pip install --no-index --no-deps --find-links /tmp/opencode/jv-dist josvision josvision-lab
cd /tmp && /tmp/opencode/jv-venv/bin/python -I -c "import josvision; print(josvision.__file__)"   # debe estar bajo el venv
```
(`pip wheel` sobre los directorios del repo crea `build/` y `*.egg-info` dentro; el verificador compila desde una copia para no ensuciar el árbol.)

## 3. Primera demostración

```bash
cd /tmp/opencode/jv-host && /tmp/opencode/jv-venv/bin/python -I -m josvision_lab run --scenario T01 --out /tmp/opencode/jv-runs --run-id demo-T01
xdg-open /tmp/opencode/jv-runs/demo-T01/report.html        # o copiar el archivo y abrirlo en un navegador
```
El informe es un único HTML sin recursos remotos: brazos esquemáticos, pala, indicador de quietud, línea temporal, tabla de eventos, reloj y controles ▶ ⏸ ◀ ▶ + deslizador; inspector de la muestra (coordenadas, `t`, reloj, estado, `obs_id`). Banner **DATOS SINTÉTICOS**.
Qué ver en T01: a **1 150 ms** aparece «Episodios abiertos: arm.raised:right» (confirmado; el primer instante compatible fue 1 000); a **15 000 ms** el episodio sigue abierto, la pala `active` con posición 0,2 y la quietud `still`; a **31 200 ms** el episodio ya está cerrado (el brazo bajó a 31 000).

Localizar un episodio: `events.jsonl` (dos líneas por episodio) → `refs` da los `obs_id`; en el informe usar el deslizador o `jvGoto(<µs>)` en la consola.

Reproducir sin proveedor y comparar:
```bash
JOSVISION_FORBID_PROVIDER=1 python -I -m josvision_lab replay --run-dir <ejec> --out <raíz> --run-id replay-1
python -I -m josvision_lab compare <ejec> <raíz>/replay-1          # exit 0 = equivalentes
```
Una discrepancia imprime la ruta del campo (`consumers/paddle.json.trajectory[10][1]: 0.7 != 0.999`) y devuelve 1.

Tercer consumidor (diana) fuera del proyecto: `python -I target_zone_consumer.py --run-dir <ejecución T11>` (activaciones esperadas: 1 100 000 y 2 200 000 µs).

## 4. Tests

```bash
# contra las ruedas instaladas (lo hace el verificador); en desarrollo, contra el código fuente:
cd packages/josvision && PYTHONPATH=src python3 -m pytest -q -p no:cacheprovider --confcutdir=. tests
cd labs/josvision && PYTHONPATH=../../packages/josvision/src:src python3 -m pytest -q -p no:cacheprovider --confcutdir=. tests
python3 labs/josvision/tools/check_plan.py            # plan: ids, dependencias, enlaces, fichas
```
`--confcutdir` evita cargar el `conftest.py` de la raíz, que inserta el repositorio en `sys.path`.

## 5. Límites de recursos, privacidad y retención

* Ventana por pista: ≤ 256 muestras y ≤ 2 s (configurable); memoria del escritor constante (línea a línea). Registro de rechazos: ≤ 200 entradas.
* Sin red, hilos, servidores ni bases de datos. La captura de LAB02 será un proceso aparte y acotado (colas con límite por consumidor).
* Datos: **solo sintéticos** en LAB00. Nunca imágenes, rostros ni identificadores personales en el contrato; futuras grabaciones de voluntarios: carpeta privada fuera de Git y fuera de rutas web (LAB01.1), con permiso por escrito y borrado a petición.
* Retención: ejecuciones de laboratorio son desechables; Git guarda únicamente `evidencia/lab00-resumen.json` (resumen) y fixtures pequeños. `*.jsonl`, `runs/`, `*.mp4` están en `.gitignore`.

## 6. Limpieza segura

Borrar **solo** el directorio de resultados que creaste (`/tmp/opencode/josvision-lab00-*`, `/tmp/opencode/jv-*`) con `rm -r` sobre esa ruta exacta; nunca patrones amplios, nunca el repositorio, `data/`, `motor/` ni `admin/`. No hay estado global que reiniciar.

## 7. Diagnóstico

| Síntoma | Causa probable | Qué hacer |
|---|---|---|
| `IncompleteRunError not_complete` | ejecución interrumpida o sin cerrar | repetir; abrir con `RunReader(dir, require_complete=False)` solo para inspeccionar |
| `checksum_mismatch` | archivo alterado/truncado | restaurar la ejecución; no editar a mano |
| `compare` con diferencias | código o configuración distinta, o archivo manipulado | leer la primera ruta de campo; comprobar `manifest.config` |
| verificador `install` falla | pip sin ruedas, venv con herencia | revisar `results.json → steps.install.stderr` |
| `plan` falla | `estado.json` y fichas desacompasados | la salida lista cada error |
| informe no abre | navegador bloquea `file://` con JSON grande | usar otro navegador; el HTML no necesita red |

## 8. Reversión

Todo es aditivo y vive en `packages/josvision/`, `labs/josvision/`, `docs/josvision/`, `docs/adr/0005–0009`, `docs/specs/51-*` y dos líneas de enlace en `README.md` y `docs/specs/01-requisitos.md`.
Volver al estado anterior = no integrar la rama (o revertir sus commits con `git revert`); nada del sistema facial depende de ello.

## 9. Integración y publicación

**No ejecutadas.** El trabajo está en la rama `work/20261220T193416Z-josvision-motor-de-percepcion-y-plan-de` como avance local pendiente de integración.
La configuración vigente (`.opencode-git-workflow.json`) haría `push` y `bash deploy/ojos/deploy_all.sh` al ejecutar `workflow_finish`. Esta ejecución no lo invoca y no modifica esa configuración.
Efectos reales de integrar: añadir ficheros nuevos y dos enlaces en documentos; el despliegue copiaría código sin referencias desde el motor. No se registra nada en el arranque del motor.

**Prueba frente a despliegue:** una prueba JosVision usa directorios temporales y no toca servicios; un despliegue (futuro) instalaría la rueda en el entorno de cada instancia (laboral y `ojos` por separado) tras LAB06.5 y con aprobación expresa.
