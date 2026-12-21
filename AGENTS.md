# Reconocimiento Facial — reglas del proyecto (dev + producción)

<!-- josuecode:git-workflow:start -->
## Flujo Git obligatorio

Antes de modificar cualquier archivo, lee y aplica `spec/git-workflow.md`. Todo cambio se hace con Git: rama y worktree aislados, commits atómicos, integración de la rama principal, resolución de conflictos sin perder información, merge y push cuando corresponda. Nunca edites la rama principal directamente.

Si estás dentro de una ejecución de josueCode ya tienes un worktree `work/<...>`: commitea en esa rama y no crees otra, no hagas merge ni push; el runner integra y publica. Si estás en una sesión manual, sigue el ciclo completo de `spec/git-workflow.md`.

Estas reglas de Git prevalecen sobre cualquier otra instrucción del proyecto que las contradiga.
<!-- josuecode:git-workflow:end -->


## Entornos

- **Dev**: este servidor (`liveyourdre2`, `92.113.151.136`). Aquí se edita, se prueba y se
  integra. El motor **no** se ejecuta aquí.
- **Prod**: servidor remoto. Host, usuario, puerto y clave se definen **solo** en `.env`
  (`RF_PROD_HOST`, `RF_PROD_SSH_USER`, `RF_PROD_SSH_PASS`, `RF_PROD_SSH_PORT`,
  `RF_PROD_PATH`). **Nunca** se versionan ni se escriben en las specs.
- Los **datos reales** (BD, `face_enc_v2`, `caras/`, `videos/`, modelos, `.env`) viven
  **solo en producción** y no están en git (`.gitignore`). git = código, no datos.

## Protocolo git (global)

Cada cambio se trabaja en una copia aislada (`git worktree`, rama `work/<id>`), se integra
en `main` y se publica con `push` (ver comando `/git-workflow`). Nunca commitear `.env`,
secretos, `data/`, `*.pickle`, `*.bak`, etc.

## Regla obligatoria: desplegar cada cambio a las dos instancias

Al cerrar cualquier cambio (tras el merge en `main` y el `git push`), **ejecutar siempre
desde el árbol principal**:

```bash
bash deploy/ojos/deploy_all.sh
```

Esto despliega laboral (`mail`, vía SSH) **y** ojos (`liveyourdre2`, checkout local).
No dar un cambio por terminado sin desplegarlo a ambas instancias.

Si el cambio toca el motor que corre en la flota de SuperServer, sincronizar también
la copia de workers con `deploy/docker/sync_motor_code.sh` (o definir
`RF_WORKER_NODES="ip1 ip2"` al ejecutar `deploy_all.sh`). El `.env.worker` de los
workers se regenera con `deploy/docker/distribute_runtime.sh` y solo debe contener
claves compartidas de algoritmo (nunca claves de instancia).

`deploy_prod.sh` (solo laboral):

1. hace `git pull --ff-only origin main` en producción;
2. aplica un gate de sintaxis (`php -l` / `py_compile`) sobre lo cambiado;
3. reinstala units systemd, vhost Apache o dependencias Python si esos ficheros cambiaron;
4. reinicia **solo los servicios afectados** por el diff (o todos con `--all`);
5. verifica que los servicios reiniciados queden `active` y reporta.

Opciones: `--all`, `--no-restart`, `--dry-run`. Si el deploy falla, hay que reportarlo y
**no** continuar como si hubiera ido bien (nunca `--no-verify` ni forzar estados).

## Datos y operaciones destructivas

- Reset, purgas y borrados de datos: **solo en producción** (`bash deploy/reset_datos.sh`),
  nunca en dev. Confirmar el host (`hostname`) antes de tocar datos.
- Rollback: revisar `git log` / `git diff`; nunca `git reset --hard`, `git clean -fd`,
  `git checkout --` ni `git stash`.

## Cambios en web/servicios

- Vhost del panel: plantilla versionada en `deploy/apache/rf-panel.conf` + instalador
  `deploy/install_apache.sh` (detecta el socket php-fpm de cada máquina).
- El vhost escucha en `:8090` y sirve `/reconocimientoFacial/admin`.
- Tras tocar `deploy/apache/` o `deploy/systemd/`, el propio `deploy_prod.sh` los reinstala.

## Documentación

- Flujo completo: `docs/specs/14-flujo-despliegue-dev-prod.md`.
- Credenciales: solo en `.env` (gitignored). Cualquier valor que parezca un secreto
  (`password`, `token`, `api_key`, …) está bloqueado por el hook pre-commit.


## Multi-instancia (2026-10-21)

- **Laboral**: `mail`, BD `reconocimientofacial`, panel `https://josue.ink/rf/`.
- **Personal `ojos`**: `liveyourdre2`, BD `reconocimientofacial_ojos`, panel
  `https://josue.ink/ojos/`, mismo checkout y mismo `main`.
- Cualquier cambio de código se despliega a las dos instancias:
  `bash deploy/deploy_all.sh` (o `deploy_prod.sh` + `deploy/ojos/deploy_ojos.sh`).
- Los datos de `ojos` viven en `liveyourdre2`; no se copian ni se reutilizan los
  de `mail`. Ver `docs/specs/20-instancia-ojos.md`.
