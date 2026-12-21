# Reversión (RT)

Sin operaciones destructivas: nunca `git reset --hard`, `clean -fd`, `checkout --`,
`restore` ni `stash`.

## 1. Reversión de código

- Todo el desarrollo está en una rama `work/<ts>-josvision-motor-de-percepcion-rt-00-a-rt`
  (integrada por `workflow_finish`). Para retirarlo:
  ```bash
  git revert <commit-integrado>     # dentro de un worktree/workflow, nunca en main a mano
  ```
- Los cambios son **aditivos**: nuevo paquete `packages/josvision-runtime`, nuevos módulos
  `josvision_lab/{realtime,versioning}.py`, nuevos tests, docs y evidencias. El núcleo
  `packages/josvision` no cambia. Revertir el commit deja el estado anterior operativo.

## 2. Reversión del runtime de laboratorio

- Desactivar: poner `JOSVISION_LABUI_REALTIME=0` en el drop-in de `rf-labui` y
  `systemctl daemon-reload && systemctl restart rf-labui`. Sin runtime el laboratorio
  funciona como antes (el banco de pose en navegador sigue operativo); LAT-01 no podrá
  aprobarse (correcto).
- El servidor rechaza sesiones con `409 REALTIME_DISABLED` cuando está desactivado.
- Las sesiones activas se detienen al parar el servidor (`stop_all()`); el registro está
  en memoria (no se persiste ni toca datos).

## 3. Reversión del servicio opcional `rf-josvision-runtime`

```bash
systemctl disable --now rf-josvision-runtime.service
rm -f /etc/systemd/system/rf-josvision-runtime.service
systemctl daemon-reload
rm -rf /var/lib/josvision-runtime
```
`deploy/runtime/install.sh` nunca se ejecuta desde `deploy_all.sh`; si no se activó, no
hay nada que revertir.

## 4. Reversión de `rf-live`

- Revertir `live/mjpeg-stream.js` restaura `X-Frame-Replaced` y el ffmpeg para camaraip;
  el panel «En Directo» (`/live`) no se ve afectado por los cambios de `/live/latest`.
- Reinicio: `systemctl restart rf-live`.

## 5. Datos y aprobaciones

- No se ha tocado `/var/lib/josvision-labui/lab-state.json` (G1 y GL se conservan) ni
  ninguna base de datos, ni `/var/lib/rf-deploy`.
- No se borran aprobaciones ni intentos al revertir; el historial permanece.
- El modo sintético del runtime de laboratorio nunca aprobó LAT-01; revertir no cambia
  ninguna decisión humana.

## 6. Reanudación

- Reanudar el desarrollo: `python3 labs/josvision/verify_realtime.py --full --out
  /tmp/opencode/<dir-nuevo>` y `python3 labs/josvision/verify_lab00.py --out <dir>`.
- Los worktrees temporales se limpian con `sh ~/.config/opencode/scripts/prune-worktrees.sh`
  (solo integrados, limpios y sin sesión viva).
