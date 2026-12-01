# ADR-0004: Reinicio de P01 tras el cruce con la ejecución de jamonjamon

**Estado:** Aceptado
**Fecha:** 2026-12-01

## Contexto

La ejecución de **P01 — Spec 08 (cascada de fusión F00-F07)** quedó contaminada:
el supervisor de fase recibió y devolvió instrucciones del proyecto
`jamonjamon` (P03). La decisión pendiente registrada en josueCode pedía
explícitamente ejecutar `P03` en el worktree de `jamonjamon`, por lo que el
intento no era recuperable: no se podía distinguir qué partes del trabajo
pertenecían a cada proyecto.

La fase se había ejecutado sobre el baseline `5e44f56` y su trabajo se integró
en `main` con el merge `f325317`. Un commit posterior (`2dac63c`) quedó solo en
la rama del worktree, sin integrar y sin publicar.

## Decisión

- Se descarta por completo el intento de P01, no una parte de él.
- La recuperación se hace con **`git revert -m 1 f325317`**, nunca con
  `reset`, `clean`, `checkout --` ni `stash`. El historial se conserva y el
  árbol resultante es **idéntico** a `5e44f56`.
- Se usa la recuperación oficial de josueCode en modo `restart`, que rechaza el
  gate contaminado, cancela el intento anterior y crea un worktree nuevo a
  partir del baseline registrado.
- El worktree y la rama antiguos se conservan como evidencia forense; no se
  reescriben ni se borran durante la investigación.
- P01 vuelve a ejecutarse desde el principio, con conversación y sesión nuevas.

## Alternativas descartadas

- **Reanudar el intento existente:** más barato, pero arrastra instrucciones y
  estado de otro proyecto y no hay un punto de corte fiable.
- **Borrar la rama y el worktree antiguos:** limpia el repositorio, pero
  destruye la evidencia necesaria para auditar el cruce.
- **`reset --hard` al baseline:** prohibido por el flujo Git del proyecto y
  perdería el registro de lo ejecutado.

## Consecuencias

- El código de producción vuelve al comportamiento de `5e44f56`; los cambios de
  P01 no están activos y no se desplegaron en la instancia laboral.
- La publicación en `origin` sigue pendiente de credenciales en el host de
  desarrollo; el rollback es local hasta que se resuelva.
- Cualquier reanudación futura de P01 parte de un baseline verificado y de una
  conversación limpia, sin historial cruzado.
