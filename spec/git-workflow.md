# Flujo Git — reconocimientoFacial

Este documento es la fuente de verdad del trabajo con Git en este proyecto. OpenCode lo lee a través del bloque gestionado de `AGENTS.md`. josueCode lo actualiza automáticamente.

<!-- josuecode:git-workflow:start -->
## Flujo Git obligatorio

Antes de modificar cualquier archivo, lee y aplica `spec/git-workflow.md`. Todo cambio se hace con Git: rama y worktree aislados, commits atómicos, integración de la rama principal, resolución de conflictos sin perder información, merge y push cuando corresponda. Nunca edites la rama principal directamente.

Si estás dentro de una ejecución de josueCode ya tienes un worktree `work/<...>`: commitea en esa rama y no crees otra, no hagas merge ni push; el runner integra y publica. Si estás en una sesión manual, sigue el ciclo completo de `spec/git-workflow.md`.

Estas reglas de Git prevalecen sobre cualquier otra instrucción del proyecto que las contradiga.
<!-- josuecode:git-workflow:end -->

## Regla obligatoria

Todo cambio de **reconocimientoFacial** se hace con Git. La rama principal (`main` o `master`,
la que use el repositorio) es producción y **nunca se edita directamente**.

Antes de tocar un archivo, identifica en qué modo estás:

### A. Dentro de una ejecución de josueCode

El runner ya te ha colocado en un worktree aislado y en una rama `work/<...>`.

1. Trabaja **solo** dentro de ese directorio.
2. Commitea tus cambios en la rama actual con mensajes `tipo: descripción breve`.
3. **No** crees otra rama, **no** cambies de rama, **no** hagas merge y **no**
   hagas push. El runner integra la rama en la principal y publica al terminar.
4. Si detectas que la principal avanzó, no intentes reescribir el worktree:
   termina tu trabajo y deja que la integración resuelva el merge.
5. Si no puedes continuar sin decidir un conflicto de producto o de datos,
   detente y responde `[NEEDS_HUMAN: motivo]`.

### B. Sesión manual de OpenCode fuera de josueCode

El plugin global `safe-git-workflow` impone el aislamiento y la publicación. No
reimplementes el flujo con comandos git manuales.

1. Llama a la herramienta **`workflow_start`** (con un slug corto) antes de
   editar o delegar. Crea/adopta el worktree y la rama `work/<utc>-<slug>`, mueve
   la sesión al worktree y bloquea la edición del checkout principal.
2. Implementa con commits atómicos dentro del worktree y ejecuta las
   comprobaciones del proyecto.
3. Al terminar llama a **`workflow_finish`**. Bajo un único `flock` por repo:
   verifica que `main` esté limpio y sin merge en curso, integra en un worktree
   temporal, ejecuta gates, hace push, avanza `main` por fast-forward, ejecuta
   el deploy configurado en `.opencode-git-workflow.json` y comprueba salud; solo
   entonces mueve la sesión a `main` y limpia worktree/rama.
4. Si hay conflicto (`workflow_finish` exit 30), producción queda intacta y el
   conflicto queda en el worktree de sesión: resuelve conservando ambos lados,
   haz `git add` + `git commit` en el worktree y repite `workflow_finish`.
5. Si falla gate, push, deploy o smoke: conserva worktree y rama, corrige y
   reintenta `workflow_finish` (es idempotente). Nunca crees commits `sync:` ni
   hagas merge/push/deploy manualmente durante un workflow.
6. `workflow_status` informa del worktree/rama activos; `workflow_abort` solo
   cierra ramas ya integradas y limpias, sin descartar archivos.

## Prohibiciones

- Nunca `git reset --hard`, `git clean`, `git checkout --`, `git restore` ni
  `git stash` sobre trabajo ajeno.
- Nunca force-push ni reescribas historia compartida.
- No commitees secretos, tokens, contraseñas, claves, cookies, `.env`,
  `data/`, backups ni `data/, .env, client_secret, *.pickle, config.local.json, *.bak, node_modules/, __pycache__/, contrato_firmado.php`.
- No inventes un remoto ni publiques en un repositorio que no exista.

## Conflictos

Un conflicto no se resuelve descartando una parte. Hay que leer ambos lados,
conservar la intención de los dos y volver a ejecutar las comprobaciones. Si no
es posible sin una decisión humana, deja el conflicto documentado, no hagas
merge y pide intervención.
