# P01/S1 — Handoff operativo AR-018

> Documento de transferencia para ejecución externa autorizada. No es una
> operación ejecutada ni acredita AR-018. Ningún comando de este documento se ha
> ejecutado contra producción desde el worktree.

## A. BASELINE

| Campo | Valor |
|---|---|
| Proyecto | `reconocimientoFacial` |
| Worktree auditado | `/root/.opencode-worktrees/reconocimientoFacial/20261117232312-reconocimientofacial-plan-618c273b` |
| Rama | `work/20261117232312-reconocimientofacial-plan-618c273b` |
| HEAD | `879ebc94165404dd7b45041219a84ee3c5ed30e7` |
| HEAD corto | `879ebc9 fix: endurecer verificación del backup gate` |
| Base de `main` | `5e44f56` |
| Relación con main | `main` es ancestro de HEAD |
| Worktree | limpio; `git diff --check` PASS |
| Entorno Python | `motor/venv`, Python 3.10.12, `include-system-site-packages = false` |
| Tests offline | 833 passed, 1 skipped |
| Compilación | `python3 -m compileall -q motor` OK |
| AR-009 | PASS local |
| AR-018 | PENDING_EXTERNAL_EXECUTION / BLOCKED_OPERATIONAL desde el worktree |

Commits pendientes de integrar, en orden antiguo→nuevo:

```text
8cb3cc8 feat: auditar F00-F03 y cerrar huecos de la cascada
dfa13be feat: completar F04-F07 de la cascada de fusión
64027c4 docs: auditoría final P01 y robustez de caché LLM
fd617e0 docs: acreditar entorno aislado y estado de AR-018
d8e5271 fix: preparar despliegue AR-018 con guardas de instancia
20e0ff5 feat: gate de backup previo a migraciones de despliegue
1fb6c49 docs: precisar pruebas del backup gate
879ebc9 fix: endurecer verificación del backup gate
```

Evidencia local de relación con `main`:

```bash
git merge-base --is-ancestor main HEAD && echo OK
git log --oneline main..HEAD
git log --oneline HEAD..main   # debe estar vacío
```

`git diff --name-status main..HEAD -- sql` no muestra ningún SQL nuevo en este
paquete. Por tanto, el backup gate **no se disparará por migraciones nuevas** en
este despliegue concreto; sigue siendo obligatorio si posteriormente se añade
cualquier SQL.

## B. PRECHECK

### B.1. Comprobaciones locales ya realizadas

```bash
git status --short                 # vacío
git rev-parse HEAD                 # 879ebc94165404dd7b45041219a84ee3c5ed30e7
git merge-base --is-ancestor main HEAD
git log --oneline main..HEAD       # 8 commits
git log --oneline HEAD..main       # vacío
motor/venv/bin/python --version    # Python 3.10.12
motor/venv/bin/python -m pip check # No broken requirements found
motor/venv/bin/python -m pytest motor/tests -q  # 833 passed, 1 skipped
```

### B.2. Comprobaciones que requieren el entorno externo

Ejecutar en el checkout principal autorizado, nunca desde este worktree:

```bash
git status --short
git fetch origin
git rev-parse main
git ls-remote origin refs/heads/main
```

Requisitos operativos:

- acceso legítimo a `mail` (laboral) y `liveyourdre2` (ojos);
- `.env` propio y no versionado en cada checkout;
- `sshpass` en el host que ejecute `deploy_prod.sh` si se usa
  `RF_PROD_SSH_PASS`;
- `mysql`, `mysqldump`, `sha256sum` y `motor/venv/bin/python` en los hosts de
  despliegue;
- units systemd instaladas;
- flags nuevas sin activar por este despliegue.

Verificar sin imprimir secretos:

```bash
grep -E '^(RF_DB_NAME|RF_INSTANCE|RF_SUPERSERVER_PROJECT)=' .env
```

Valores esperados por instancia:

| Instancia | Host documentado | BD documentada | Marcadores |
|---|---|---|---|
| Laboral | `mail` | `reconocimientofacial` | `RF_INSTANCE=laboral` |
| Ojos | `liveyourdre2` | `reconocimientofacial_ojos` | `RF_INSTANCE=ojos`, `RF_SUPERSERVER_PROJECT=ojos` |

Comprobaciones externas se registran como `NO_VERIFICADO` hasta que el operador
aporte su salida real.

## C. BACKUP

### C.1. Mecanismo existente

- `deploy/backup_gate.py`: gate fail-closed previo a SQL.
- `motor/core/backup.py`: manifiestos JSON y escritura atómica reutilizados por
  el gate.
- `deploy/deploy_prod.sh` y `deploy/ojos/deploy_ojos.sh`: invocan el gate solo
  si hay SQL pendiente.
- Backups en `motor/backups/<UTC>_deploy_backup_<instancia>_<pid>/`.

El gate exige:

- instancia y BD exactas (`laboral`/`reconocimientofacial` u
  `ojos`/`reconocimientofacial_ojos`);
- `mysqldump` con exit code 0;
- dump no vacío y con marca `Dump completed`;
- `manifest.json` válido con `instance`, `db_name`, `git_head`, `bytes`,
  `sha256`, `status=ok`;
- `db_snapshot.sql.sha256` coincidente;
- contraseña por `MYSQL_PWD`, nunca por argv ni logs.

### C.2. Backup manual verificable

Si el operador quiere un backup adicional antes del despliegue:

```bash
motor/venv/bin/python deploy/backup_gate.py \
  --instance <laboral|ojos> \
  --db-name <reconocimientofacial|reconocimientofacial_ojos> \
  --git-head "$(git rev-parse HEAD)" \
  --out-root "$PWD/motor/backups" \
  --ruta "$PWD"
```

Evidencia mínima:

```bash
cd motor/backups/<directorio_publicado>
sha256sum -c db_snapshot.sql.sha256
python3 -m json.tool manifest.json
```

Abortar si:

- el comando devuelve código distinto de 0;
- falta la marca `Dump completed`;
- el manifiesto no existe o no es JSON válido;
- `bytes`/`sha256` no coinciden;
- la instancia o BD no corresponden;
- hay error de permisos, espacio o interrupción.

No se borran backups anteriores. Un backup incompleto no se publica.

### C.3. Restauración documentada

No hay restauración automática. La restauración es manual y destructiva; requiere
autorización operativa y parada/aislamiento de los servicios que escriban en la
BD. Procedimiento:

```bash
cd <directorio_backup>
sha256sum -c db_snapshot.sql.sha256
cd <checkout_autorizado>
set -a; . ./.env; set +a
MYSQL_PWD="$RF_DB_PASS" mysql \
  -u"${RF_DB_USER:-root}" \
  -h"${RF_DB_HOST:-localhost}" \
  "$RF_DB_NAME" < <directorio_backup>/db_snapshot.sql
```

Advertencia: el dump incluye `--add-drop-table`; restaurarlo sustituye las
tablas. No se ejecuta desde este worktree ni sin backup verificado.

## D. INTEGRACIÓN

### D.1. Integración mediante el runner autorizado

Si josueCode integra y publica la rama, el operador debe verificar:

```bash
git fetch origin
git rev-parse main
git ls-remote origin refs/heads/main
```

`main` local y remoto deben coincidir con el commit de integración.

### D.2. Integración manual autorizada

Desde el checkout principal, con worktree limpio:

```bash
git fetch origin
git status --short
git switch main
git pull --ff-only origin main
git merge --no-ff work/20261117232312-reconocimientofacial-plan-618c273b
```

Condiciones:

- si `main` avanzó, integrar primero `main` en la rama y resolver conservando
  ambos lados;
- si hay conflicto, **detenerse**; no descartar ninguna parte ni usar
  `git reset --hard`, `git clean`, `git checkout --` o `git stash`;
- no reescribir historia ni force-push.

Publicación:

```bash
git push origin main
```

Evidencia remota:

```bash
git rev-parse HEAD
git ls-remote origin refs/heads/main
```

Ambos valores deben coincidir.

## E. DESPLIEGUE

### E.1. Laboral (`mail`, BD `reconocimientofacial`)

Desde el checkout autorizado con `.env` de laboral:

```bash
bash deploy/deploy_prod.sh
```

Opcional, solo si el operador confirma que `--dry-run` no conecta al host:
`bash deploy/deploy_prod.sh --dry-run` (no ejecutado aquí).

El script:

1. `git fetch` + `git pull --ff-only origin main`;
2. detecta standby y no reactiva unidades apagadas a mano;
3. gate de sintaxis PHP/Python sobre el diff;
4. reinstala units/Apache/dependencias solo si cambiaron;
5. aplica SQL **nuevo** (solo `--diff-filter=A`), con backup gate previo;
6. reinicia selectivamente servicios afectados;
7. verifica `systemctl is-active`.

### E.2. Ojos (`liveyourdre2`, BD `reconocimientofacial_ojos`)

Desde el checkout de `liveyourdre2` con `.env` de ojos:

```bash
bash deploy/ojos/deploy_ojos.sh
```

El script:

1. valida `RF_INSTANCE`/`RF_SUPERSERVER_PROJECT=ojos`;
2. si el commit no cambió, sale sin reiniciar;
3. gate de sintaxis;
4. instala units si cambiaron;
5. calcula SQL pendiente frente a `applied_sql.txt` y exige backup gate antes
   de aplicarlo;
6. recarga PHP-FPM/Apache;
7. respeta standby y reinicia solo servicios activos;
8. verifica `systemctl is-active`.

### E.3. Ambas instancias

Desde el host que tenga acceso al checkout y credenciales:

```bash
bash deploy/ojos/deploy_all.sh
```

El wrapper ejecuta `deploy_prod.sh` (laboral) y después `deploy_ojos.sh`
(ojos). Verificar que cada uno use su `.env`; no copiar variables entre
instancias.

### E.4. Restricciones de despliegue

- No activar nuevas feature flags de fusión por este despliegue.
- No mezclar bases, secretos, sesiones ni directorios runtime.
- No ejecutar migraciones históricas manualmente; usar el procedimiento del
  script.
- Si el backup gate falla, el script aborta con código 7 y no aplica SQL.
- No usar `--no-verify`, `--force` ni estados de servicio forzados.

## F. POSTDEPLOY

### F.1. Commit desplegado

En cada host autorizado:

```bash
git rev-parse HEAD
git log -1 --oneline
```

Debe coincidir con el commit publicado en `origin/main`.

### F.2. Servicios laboral

```bash
systemctl is-active \
  rf-capturador rf-detector rf-clasificador rf-clasificador-serve \
  rf-panel-control rf-live rf-conciliador rf-vinculador rf-alarmador \
  rf-photo rf-pipeline
```

### F.3. Servicios ojos

```bash
systemctl is-active \
  rf-capturador rf-detector rf-clasificador rf-clasificador-serve \
  rf-panel-control rf-live rf-conciliador rf-vinculador rf-alarmador rf-photo
```

En standby, `rf-capturador` puede quedar `inactive` deliberadamente; no debe
reactivarse por el deploy.

### F.4. Logs

```bash
journalctl -u <servicio> -n 100 --no-pager
```

Revisar errores de sintaxis, migración, backup gate o arranque. No incluir
secretos ni datos biométricos en la evidencia.

### F.5. Paneles

- Laboral: `https://josue.ink/rf/`
- Ojos: `https://josue.ink/ojos/`

Verificar login y respuesta correcta. Las comprobaciones funcionales con datos
reales quedan fuera del worktree y deben registrarse como `NO_VERIFICADO` hasta
que el operador las ejecute.

### F.6. Evidencia exigida para AR-018 PASS

El operador debe aportar:

- commit integrado en `main`;
- commit publicado en `origin/main`;
- salida de `git rev-parse HEAD` en cada host;
- resultado del backup gate, ruta del backup y `sha256sum -c` si hubo SQL;
- lista de migraciones aplicadas (o “ninguna”);
- resultado y código de salida de cada deploy;
- salida de `systemctl is-active` por instancia;
- extracto de logs sin secretos;
- comprobación de paneles;
- incidencias y rollback, si hubo.

## G. ROLLBACK

### G.1. Código

Si falla el despliegue o la verificación:

1. no forzar estados ni usar reset/clean;
2. revertir el commit/merge en `main` con `git revert`;
3. volver a publicar;
4. redeployar con el procedimiento de la sección E;
5. verificar de nuevo servicios y paneles.

### G.2. Datos

- Si no hubo SQL nuevo, no hay cambio de esquema y el rollback es de código.
- Si hubo SQL, usar el backup verificado del gate o el backup operativo previo.
- La restauración es manual, destructiva y requiere autorización expresa;
- no se ejecuta automáticamente desde los scripts de deploy;
- no se eliminan backups anteriores.

### G.3. Límites

No existe rollback automático de despliegue ni restauración automática de BD.
La restauración de `db_snapshot.sql` sustituye tablas (`--add-drop-table`).

## H. EVIDENCE

Checklist de transferencia:

- [ ] Rama y HEAD verificados.
- [ ] `main` contiene los 8 commits.
- [ ] `origin/main` coincide con el commit integrado.
- [ ] Backup gate ejecutado si hubo SQL; dump + manifiesto + checksum.
- [ ] Deploy laboral completado y servicios `active`.
- [ ] Deploy ojos completado y servicios `active`/standby correcto.
- [ ] Paneles laboral y ojos responden.
- [ ] Logs revisados.
- [ ] Sin activación de nuevas flags.
- [ ] Sin mezcla de BD/instancias.
- [ ] Incidencias y rollback documentados.

## Estado

**AR-018 = PENDING_EXTERNAL_EXECUTION.** La ejecución externa no se ha realizado.
No se ha creado `.josuecode/tasks.json` ni una operación `PROJECT_TASK` ficticia.
La aprobación humana existe; la capacidad de ejecución externa y su evidencia
siguen pendientes.
