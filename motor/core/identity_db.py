"""Operaciones de identidad en la BD (avistamientos) — motor/core/identity_db.py

Contraparte Python de `libs/avistamientos.php`: **una sola semántica** para
fusionar, separar y deshacer personas, de modo que el panel (PHP) y la
consolidación automática (Python) hacen exactamente lo mismo.

Reglas de diseño (spec 34, F4):

- **Nada se borra**: al fusionar, la persona absorbida queda con
  `estado='fusionada'` y `fusionada_en=dst`; sus avistamientos, estancias y fotos
  se mueven y queda un registro por avistamiento en `asignaciones_historial`.
- **Todo es reversible**: `deshacer(historial_id)` aplica el inverso.
- **SQL parametrizado**: las consultas se construyen con un `runner(sql, params)`
  inyectable; en producción usa el helper `mysql` del proyecto y nunca interpola
  valores del usuario.
- **Best-effort**: un fallo de BD se propaga como `IdentityDBError` para que el
  llamador decida (la consolidación registra y sigue con el siguiente par).

El flujo de escritura por defecto usa `mysql` con `--batch` y placeholders
`?` sustituidos por literales escapados en el lado del proyecto (`_q`), porque
el binario `mysql` no acepta parámetros enlazados.
"""
from __future__ import annotations

import json
import os
import subprocess
import time

from motor.core.env import load_env

# Estados válidos de personas y avistamientos (deben coincidir con el SQL).
ESTADOS_PERSONA = ("tentativa", "confirmada", "fusionada")
ESTADOS_AVIST = ("asignado", "tentativo", "sin_rostro")


class IdentityDBError(RuntimeError):
    """Fallo al aplicar una operación de identidad en la BD."""


def _q(valor) -> str:
    """Literal SQL seguro para `mysql` (enlazado manual y explícito).

    Solo se usa con valores internos del sistema (ids, códigos internos, floats,
    enums validados), nunca con texto libre del usuario.
    """
    if valor is None:
        return "NULL"
    if isinstance(valor, bool):
        return "1" if valor else "0"
    if isinstance(valor, (int, float)):
        return repr(valor) if isinstance(valor, float) else str(int(valor))
    texto = str(valor)
    if any(c in texto for c in ("'", "\\", "\0", "\n", "\r", "\x1a")):
        texto = (texto.replace("\\", "\\\\").replace("'", "\\'")
                 .replace("\0", "").replace("\n", " ").replace("\r", " ")
                 .replace("\x1a", ""))
    return "'" + texto + "'"


def _sql_literal(sql: str, params) -> str:
    """Sustituye los `?` de `sql` por literales escapados (en orden)."""
    if not params:
        return sql
    partes = sql.split("?")
    if len(partes) - 1 != len(params):
        raise IdentityDBError(
            f"nº de parámetros ({len(params)}) no coincide con marcadores "
            f"({len(partes) - 1})")
    out = [partes[0]]
    for valor, resto in zip(params, partes[1:]):
        out.append(_q(valor))
        out.append(resto)
    return "".join(out)


# ---------------------------------------------------------------------------
# Runner por defecto (mysql del proyecto)
# ---------------------------------------------------------------------------

def mysql_runner(ruta: str):
    """Devuelve `runner(sql, params) -> list[list[str]]` sobre la BD del proyecto."""

    env = load_env(ruta)
    base = [
        "mysql",
        "-u", env.get("RF_DB_USER", "root"),
        "-p" + env.get("RF_DB_PASS", ""),
        "-h", env.get("RF_DB_HOST", "localhost"),
        env.get("RF_DB_NAME", "reconicimientofacial"),
        "-N", "--batch", "-e",
    ]

    def runner(sql: str, params=None) -> list[list[str]]:
        final = _sql_literal(sql, params or [])
        proc = subprocess.run(base + [final], capture_output=True, text=True)
        if proc.returncode != 0:
            raise IdentityDBError(proc.stderr.strip() or "mysql error")
        return [line.split("\t") for line in proc.stdout.splitlines() if line]

    return runner


class IdentityDB:
    """Operaciones de identidad sobre avistamientos (fusionar/separar/deshacer)."""

    def __init__(self, runner, *, clock=time.time):
        self.run = runner
        self.clock = clock

    # -- consultas -----------------------------------------------------

    def persona_id(self, cod_interno: str) -> int | None:
        filas = self.run("SELECT id FROM personas WHERE cod_interno = ? LIMIT 1",
                         [cod_interno])
        return int(filas[0][0]) if filas else None

    def persona_estado(self, persona_id: int) -> str | None:
        filas = self.run("SELECT estado FROM personas WHERE id = ? LIMIT 1",
                         [persona_id])
        return filas[0][0] if filas else None

    def persona_fusionada_en(self, persona_id: int) -> int | None:
        """Id del destino si la persona está fusionada, o None si está viva."""
        filas = self.run(
            "SELECT estado, fusionada_en FROM personas WHERE id = ? LIMIT 1",
            [persona_id])
        if not filas:
            return None
        fila = filas[0]
        estado = fila[0] if len(fila) > 0 else None
        destino = fila[1] if len(fila) > 1 else None
        if estado != "fusionada" or destino in (None, "", "NULL"):
            return None
        try:
            return int(destino)
        except (TypeError, ValueError):
            return None

    def canonical(self, persona_id: int) -> int | None:
        """Sigue la cadena `fusionada_en` hasta la persona viva.

        Devuelve el id de la identidad viva que representa a `persona_id`, o
        `None` si el id no existe o si la cadena forma un ciclo (estado ya
        corrupto que no debe seguirse fusionando).
        """
        vistos: set[int] = set()
        actual = int(persona_id)
        while True:
            if actual in vistos:
                return None          # ciclo: no hay canónico fiable
            vistos.add(actual)
            if self.persona_id_ok(actual) is None:
                return None
            destino = self.persona_fusionada_en(actual)
            if destino is None:
                return actual        # persona viva
            actual = destino

    def vivas(self) -> list[int]:
        """Ids de personas no fusionadas (las únicas que se listan/cuentan)."""
        return [int(r[0]) for r in self.run(
            "SELECT id FROM personas WHERE estado <> 'fusionada'")]

    def avistamientos_de(self, persona_id: int) -> list[int]:
        return [int(r[0]) for r in self.run(
            "SELECT id FROM avistamientos WHERE persona_id = ?", [persona_id])]

    def avistamientos_estado_de(self, persona_id: int) -> dict[int, str]:
        """`{avistamiento_id: estado}` de los avistamientos de una persona."""
        out: dict[int, str] = {}
        for fila in self.run(
                "SELECT id, estado FROM avistamientos WHERE persona_id = ?",
                [int(persona_id)]):
            try:
                aid = int(fila[0])
            except (TypeError, ValueError, IndexError):
                continue
            out[aid] = str(fila[1]) if len(fila) > 1 and fila[1] else "asignado"
        return out

    # -- historial -----------------------------------------------------

    def _historial(self, avistamiento_id, antes, despues, fuente, score,
                   detalle: dict | None = None) -> int:
        self.run(
            "INSERT INTO asignaciones_historial "
            "(avistamiento_id, persona_antes, persona_despues, fuente, score, detalle) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [avistamiento_id, antes, despues, fuente, score,
             json.dumps(detalle or {}, ensure_ascii=False)])
        filas = self.run("SELECT LAST_INSERT_ID()")
        try:
            return int(filas[0][0])
        except (IndexError, ValueError):
            return 0

    # -- fusionar ------------------------------------------------------

    def fusionar(self, src: int, dst: int, *, fuente: str = "consolidacion",
                 score: float | None = None) -> dict:
        """Mueve `src` a `dst`. NO borra: `src` queda `fusionada`.

        Devuelve `{avistamientos, estancias, historial_ids}`.
        """
        if int(src) == int(dst):
            raise IdentityDBError("no se puede fusionar una persona consigo misma")
        src, dst = int(src), int(dst)
        if self.persona_id_ok(src) is None:
            raise IdentityDBError(f"origen {src} no existe")
        if self.persona_estado(src) == "fusionada":
            # El origen ya fue absorbido por otra identidad: fusionarlo otra vez
            # reabre la cadena y es el germen de los ciclos (A->B->A).
            raise IdentityDBError(f"origen {src} ya está fusionada")
        # Resolver el destino a su persona VIVA. Si `dst` ya fue fusionada, se
        # redirige al canónico final; si la cadena vuelve al origen, es un ciclo.
        canon = self.canonical(dst)
        if canon is None:
            raise IdentityDBError(
                f"destino {dst} forma un ciclo de fusiones; no se fusiona")
        if canon == src:
            raise IdentityDBError(
                f"fusionar {src}->{dst} crearía un ciclo (canónico {canon})")
        dst = canon
        movidos = self.avistamientos_de(src)
        estados_antes = self.avistamientos_estado_de(src)
        hist = []
        for av in movidos:
            self.run("UPDATE avistamientos SET persona_id = ?, "
                     "estado = CASE WHEN estado = 'tentativo' THEN 'asignado' "
                     "ELSE estado END WHERE id = ?", [dst, av])
            hist.append(self._historial(av, src, dst, fuente, score,
                                        {"op": "fusionar", "src": src, "dst": dst}))
        n_est, estancia_ids = self._mover_estancias(src, dst)
        self._mover_restricciones(src, dst)
        self.run("UPDATE personas SET estado = 'fusionada', fusionada_en = ? "
                 "WHERE id = ?", [dst, src])
        # La persona destino hereda lo que hubiera quedado tentativo en origen.
        # `confirmada_en` es DATETIME: usar NOW() del servidor, nunca un epoch
        # float (`time.time()`), que MySQL rechaza con error 1292 y dejaba la
        # fusión a medias (estado movido, destino sin confirmar, excepción).
        # También una fusión manual (`humano`): el operador acaba de confirmar
        # que ambas fichas son la misma persona.
        self.run("UPDATE personas SET estado = 'confirmada', confirmada_en = NOW() "
                 "WHERE id = ? AND estado = 'tentativa' "
                 "AND ? IN ('consolidacion', 'humano')",
                 [dst, fuente])
        # Detalle para el journal del panel (poder deshacer la fusión exacta).
        return {"avistamientos": len(movidos), "estancias": n_est,
                "historial_ids": hist,
                "avistamiento_ids": movidos,
                "estancia_ids": estancia_ids,
                "avistamientos_prev": [[int(a), estados_antes.get(int(a), "asignado")]
                                       for a in movidos]}

    def renombrar_cod(self, pid: int, cod_nuevo: str) -> bool:
        """Cambia `cod_interno` de una persona sin tocar sus referencias.

        Se usa al fusionar cuando la persona superviviente (por galería) aún no
        tenía fila en BD pero la absorbida sí: en lugar de borrar y recrear (que
        perdería estancias, fotos y avistamientos), se conserva la fila y se le
        pone el código que sobrevive. No borra nada.
        """
        pid = int(pid)
        cod_nuevo = str(cod_nuevo or "").strip()
        if not cod_nuevo:
            return False
        if self.persona_id_ok(pid) is None:
            return False
        existente = self.persona_id(cod_nuevo)
        if existente is not None and int(existente) != pid:
            # Ya hay otra fila con ese código: no se renombra (evita duplicar).
            return False
        self.run("UPDATE personas SET cod_interno = ? WHERE id = ?",
                 [cod_nuevo, pid])
        return True

    def persona_id_ok(self, pid: int) -> int | None:
        filas = self.run("SELECT id FROM personas WHERE id = ? LIMIT 1", [pid])
        return int(filas[0][0]) if filas else None

    def _mover_estancias(self, src: int, dst: int) -> tuple[int, list[int]]:
        filas = self.run("SELECT COUNT(*) FROM estancias WHERE persona_id = ?", [src])
        n = int(filas[0][0]) if filas else 0
        ids: list[int] = []
        if n:
            try:
                for f in self.run("SELECT id FROM estancias WHERE persona_id = ?", [src]):
                    try:
                        ids.append(int(f[0]))
                    except (TypeError, ValueError, IndexError):
                        continue
            except Exception:  # noqa: BLE001 — el detalle es opcional
                ids = []
            self.run("UPDATE estancias SET persona_id = ? WHERE persona_id = ?",
                     [dst, src])
        return n, ids

    def _mover_restricciones(self, src: int, dst: int) -> None:
        """Las restricciones siguen a la persona superviviente.

        `UPDATE IGNORE`: si el destino ya tiene una restricción del mismo tipo
        contra la misma contraparte, la clave única `uq_restr_par` haría fallar
        el UPDATE a mitad de la fusión; se conserva la del destino y se limpia
        la duplicada en el borrado de autorestricciones.
        """
        self.run("UPDATE IGNORE restricciones_identidad SET a_id = ? "
                 "WHERE a_tipo = 'persona' AND a_id = ?", [dst, src])
        self.run("UPDATE IGNORE restricciones_identidad SET b_id = ? "
                 "WHERE b_tipo = 'persona' AND b_id = ?", [dst, src])
        # Si el destino ya tenía la misma restricción (IGNORE), la fila del
        # origen queda apuntando a una persona fusionada: se retira.
        self.run("DELETE FROM restricciones_identidad "
                 "WHERE (a_tipo = 'persona' AND a_id = ?) OR "
                 "(b_tipo = 'persona' AND b_id = ?)", [src, src])
        # Autorestricciones creadas por la propia fusión no tienen sentido.
        self.run("DELETE FROM restricciones_identidad WHERE a_tipo='persona' "
                 "AND b_tipo='persona' AND a_id = b_id")

    # -- separar -------------------------------------------------------

    def separar(self, persona: int, avistamiento_ids: list[int], *,
                fuente: str = "humano", cod_nuevo: str | None = None,
                local_id: int = 1) -> int | None:
        """Crea una persona nueva y le mueve los avistamientos indicados."""
        persona = int(persona)
        ids = [int(a) for a in (avistamiento_ids or [])]
        if not ids:
            return None
        # `confirmada_en` es DATETIME: NOW() del servidor (ver `fusionar`).
        self.run("INSERT INTO personas (local_id, nombre, cod_interno, estado, "
                 "confirmada_en) VALUES (?, '', ?, 'confirmada', NOW())",
                 [local_id, cod_nuevo or self._nuevo_codigo()])
        filas = self.run("SELECT LAST_INSERT_ID()")
        nueva = int(filas[0][0])
        for av in ids:
            self.run("UPDATE avistamientos SET persona_id = ?, estado = 'asignado' "
                     "WHERE id = ? AND persona_id = ?", [nueva, av, persona])
            self._historial(av, persona, nueva, fuente, None,
                            {"op": "separar", "persona": persona, "nueva": nueva})
        self._restringir(persona, nueva, tipo="nunca_unir", origen="humano",
                         fuerza="dura")
        return nueva

    @staticmethod
    def _nuevo_codigo() -> str:
        import secrets
        import string

        alfabeto = string.ascii_letters + string.digits
        return "".join(secrets.choice(alfabeto) for _ in range(25))

    def _restringir(self, a: int, b: int, *, tipo: str, origen: str,
                    fuerza: str = "dura", local_id: int = 1) -> None:
        lo, hi = sorted((int(a), int(b)))
        self.run("INSERT IGNORE INTO restricciones_identidad "
                 "(local_id, tipo, a_tipo, a_id, b_tipo, b_id, origen, fuerza) "
                 "VALUES (?, ?, 'persona', ?, 'persona', ?, ?, ?)",
                 [local_id, tipo, lo, hi, origen, fuerza])

    # -- deshacer ------------------------------------------------------

    def deshacer(self, historial_id: int) -> bool:
        """Aplica el inverso de una fusión/separación registrada."""
        filas = self.run("SELECT avistamiento_id, persona_antes, persona_despues "
                         "FROM asignaciones_historial WHERE id = ?", [historial_id])
        if not filas:
            return False
        av, antes, despues = filas[0]
        av = int(av) if av else None
        antes = int(antes) if antes not in (None, "NULL", "") else None
        despues = int(despues) if despues not in (None, "NULL", "") else None
        if av is None:
            return False
        self.run("UPDATE avistamientos SET persona_id = ? WHERE id = ?", [antes, av])
        if antes is not None:
            # La persona restaurada vuelve a estar viva si estaba fusionada.
            self.run("UPDATE personas SET estado = 'confirmada', fusionada_en = NULL "
                     "WHERE id = ? AND estado = 'fusionada'", [antes])
        self._historial(av, despues, antes, "humano", None,
                        {"op": "deshacer", "historial": historial_id})
        return True


def abrir(ruta: str) -> IdentityDB:
    """IdentityDB sobre la BD configurada en el `.env` del proyecto."""
    return IdentityDB(mysql_runner(ruta))
