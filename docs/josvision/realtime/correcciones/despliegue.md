# Despliegue

## Mecanismo

`workflow_finish` ejecuta `bash deploy/ojos/deploy_all.sh`
(`deploy_prod.sh` para laboral via SSH + `deploy_ojos.sh` para liveyourdre2) y
`bash deploy/smoke_v44.sh`.

`deploy_ojos.sh` incorpora:

1. `deploy/labui/install.sh`: instala paquetes en `site-packages` del venv
   `/root/.venvs/josvision-runtime`, renderiza `rf-labui.service` con `@PYTHON@` (venv),
   `@MODEL@`, `@EXTRALIBS@`, `JOSVISION_LABUI_REALTIME=1`, `EnvironmentFile=.env`;
   reinicia `rf-labui` y verifica `/rf/lab/api/status`.
2. `deploy/runtime/install.sh --enable`: verifica sha256 del modelo, instala paquetes fuera del
   checkout, renderiza `rf-josvision-runtime.service` (`--manager`, puerto 8795), arranca y exige
   `/readyz` 200. Si el modelo falta o el hash no coincide, NO instala/declara listo.
3. Verificacion de revision cargada (`verify_loaded_revision.py`) contra el checkout.
4. Seleccion de servicios: los cambios en `deploy/systemd/rf-josvision-runtime.service` y
   `deploy/systemd/rf-labui.service` NO entran en la lista de reinicio del motor facial
   (`deploy_ojos.sh` y `deploy_prod.sh` excluyen esas dos unidades).
5. `rf-josvision-runtime` debe quedar `active` y `/readyz` 200; si no, el despliegue falla (exit 6).

## Revision cargada

* `rf-labui`: `env.loaded.revision` + fingerprint de ficheros del laboratorio (capturado al
  arrancar, no re-leido por peticion). `verify_loaded_revision.py` detecta proceso obsoleto.
* `rf-josvision-runtime`: `/var/lib/josvision-runtime/loaded-revision.json` se escribe SOLO tras
  arrancar con readiness (modelo cargado). Contiene revision, fingerprint, config.

## Estado del gate tras el despliegue

Herramientas: `labs/josvision/tools/technical_manifest.py` y `tools/renew_gate.py`
(renovacion tecnica auditada: conserva historial y G1, no fabrica rechazo ni decision humana,
exige revision+fingerprint+checks+motivo, G2 sigue bloqueado, LAT-01 no se aprueba).

Comando ejecutado tras verificar el despliegue:

```bash
python3 labs/josvision/tools/technical_manifest.py --out /tmp/opencode/jv-cor/manifest.json
python3 labs/josvision/tools/renew_gate.py --gate GL   --state /var/lib/josvision-labui/lab-state.json   --revision "$(git rev-parse HEAD)" --manifest /tmp/opencode/jv-cor/manifest.json   --check "pytest runtime 95 passed" --check "pytest lab 217 passed"   --check "pytest cor01/cor03/cor04/cor08 passed" --check "rt_browser_cor REAL_MODEL_E2E ok"   --reason "revision tecnica vigente tras COR-01..COR-08"
```

Comprobacion en vivo: `python3 labs/josvision/verify_realtime_corrections.py --deployment`.

Antes del despliegue (evidencia `cor08-despliegue.json` de esta sesion): `BLOCKED`
—`rf-josvision-runtime inactive`, `rf-labui` sirviendo fingerprint anterior—; el despliegue
efectivo lo realiza `workflow_finish` y se comprueba despues.


## Verificacion real tras el primer despliegue (commit 78ca001)

Ejecutado desde el arbol principal el 2026-12-22 con
`python3 labs/josvision/verify_realtime_corrections.py --deployment`:

| Comprobacion | Resultado |
|---|---|
| `rf-live` / `rf-labui` / `rf-josvision-runtime` | active / active / active |
| `GET 127.0.0.1:8795/readyz` | `ready=true`, `provider_real_available=true`, `model_loaded=true`, `model_hash_ok=true` (sha256 `59929e1d...`) |
| `GET 127.0.0.1:8790/rf/lab/api/status` | `loaded=78ca00167e80...`, `stale=false`, `realtime.enabled=true`, `realtime.ready=true`, `provider_real_available=true` |
| `verify_loaded_revision.py` | OK (revision cargada == disco) |
| Marcador `/var/lib/josvision-runtime/loaded-revision.json` | revision `78ca00167e80...` == disco; escrito tras readiness |
| Servicios del motor facial | sin reinicios por cambios en las unidades del runtime/labui |
| Gate actual | `GL` en `ready`; `G1` accepted; `G2` pending (bloqueado) |

Correccion menor posterior: el gestor del runtime anuncia como `revision` la capturada al
arrancar (`revision_marker`) y no una lectura por peticion; se verifica de nuevo tras el
siguiente despliegue junto con la renovacion tecnica de GL a la revision final.


## Renovacion tecnica de GL ejecutada (revision b12060482b6d)

Ejecutado con `tools/renew_gate.py` sobre `/var/lib/josvision-labui/lab-state.json`:

| Campo | Valor |
|---|---|
| Gate | GL |
| Revision anterior | `af8a33943b7b019ae1bd015b04f2e43d6d06390d` |
| Revision nueva | `b12060482b6d7837744b9e7c5fcbe03b8f3f279b` (desplegada: labui loaded + runtime marker) |
| Fingerprint | `0451b62c8d3a774b...` (manifest reproducible) |
| Historial | `history_count=1` (preparacion anterior conservada) |
| Checks registrados | runtime 95, nucleo 49, laboratorio 223, negativas COR-01, E2E JVR1 real, deployment PASS |
| Estado G1 | `accepted` (3 aprobaciones humanas conservadas) |
| Estado GL | `ready` (LAT-01 `lista_para_probar`) |
| Estado G2 | `pending` (bloqueado) |
| LAT-01 | **NO aprobada** (decision humana pendiente; latencia fisica SIN MEDIR) |
| PER-04 / PER-05 | `bloqueada` |

No se edito `lab-state.json` a mano; la operacion es la de dominio (`LabStore.renew_gate_ready`).


## Estado final verificado (revision cargada por rf-labui: 5ca9cb11fb9f)

`python3 labs/josvision/verify_realtime_corrections.py --deployment` -> **PASS**:

* `rf-live`, `rf-labui`, `rf-josvision-runtime`: active.
* `/readyz`: `ready=true`, proveedor real disponible, modelo cargado, hash ok.
* `/rf/lab/api/status`: `loaded=5ca9cb11fb9f...`, `stale=false`, `realtime.enabled=true`,
  `realtime.ready=true`.
* Marcador del runtime: revision `b12060482b6d` con fingerprint de codigo `290e200c356f...`
  **identico** al fingerprint actual en disco (el codigo del runtime no cambio desde entonces;
  HEAD avanzo solo por documentacion/evidencia). El verificador compara el fingerprint
  (codigo cargado real), no solo el SHA de HEAD.
* GL renovado a `5ca9cb11fb9f...` (la revision efectivamente cargada por rf-labui):
  `history_count=2`, G1 `accepted`, GL `ready`, G2 `pending`, LAT-01 `lista_para_probar`
  y **NO aprobada**, PER-04/PER-05 `bloqueada`.
* `deploy_ojos.sh` solo reinstala `rf-labui` si cambia codigo servido
  (`labs/josvision/src/`, `packages/*/src/`, `deploy/labui/`) o falta la unidad: un
  despliegue sin cambios de codigo no reinicia servicios (T-COR08-08).
