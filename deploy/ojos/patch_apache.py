#!/usr/bin/env python3
"""Instala el vhost interno y el include público de /ojos (idempotente)."""
from __future__ import annotations

import os
import shutil
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
APACHE = Path("/etc/apache2")
INCLUDE = "IncludeOptional /etc/apache2/conf-available/rf-ojos-public.conf"
VHOSTS = [APACHE / "sites-available/josue.ink.conf", APACHE / "sites-available/josue.ink-le-ssl.conf"]
PANELS = APACHE / "sites-available/panels-internal.conf"


def backup(path: Path) -> None:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    dst = path.with_name(path.name + f".bak-ojos-{stamp}")
    if path.exists() and not dst.exists():
        shutil.copy2(path, dst)


def ensure_include(path: Path) -> None:
    text = path.read_text()
    if INCLUDE in text:
        return
    marker = "    CustomLog "
    if marker not in text:
        raise SystemExit(f"no encuentro CustomLog en {path}")
    backup(path)
    text = text.replace(marker, f"    {INCLUDE}\n\n{marker}", 1)
    path.write_text(text)
    print(f"[ojos] include añadido a {path}")


def ensure_ws_proxy(path: Path, anchor: str, upstream: str) -> None:
    """Añade el ProxyPass específico de /rf/lab/ws con upgrade=websocket.

    El proxy genérico /rf o /rf/lab no reenvía `Upgrade: websocket`; sin esta
    regla el navegador recibe 426 y el WebSocket JVR1 cierra con el código
    1006. Debe ir antes del ProxyPass genérico (coincidencia más larga).
    """
    if not path.exists():
        return
    text = path.read_text()
    needle = f"    ProxyPass /rf/lab/ws {upstream} upgrade=websocket"
    if needle in text:
        return
    if anchor not in text:
        raise SystemExit(f"no encuentro ancla {anchor!r} en {path}")
    backup(path)
    block = (
        "    # WebSocket JVR1 del laboratorio JosVision: el proxy genérico no\n"
        "    # reenvía Upgrade: websocket (426/1006).\n"
        f"{needle}\n"
        f"    ProxyPassReverse /rf/lab/ws {upstream}\n\n"
    )
    text = text.replace(anchor, block + anchor, 1)
    path.write_text(text)
    print(f"[ojos] WebSocket /rf/lab/ws añadido a {path}")


def main() -> int:
    if os.geteuid() != 0:
        raise SystemExit("ejecuta como root")
    (APACHE / "conf-available/rf-ojos-public.conf").write_text(
        (REPO / "deploy/ojos/rf-ojos-public.conf").read_text()
    )
    (APACHE / "sites-available/rf-ojos-internal.conf").write_text(
        (REPO / "deploy/ojos/rf-ojos-internal.conf").read_text()
    )
    for vhost in VHOSTS:
        if not vhost.exists():
            raise SystemExit(f"falta {vhost}")
        ensure_include(vhost)
        ensure_ws_proxy(vhost, "    ProxyPass /rf http://127.0.0.1:8099/rf",
                        "http://127.0.0.1:8099/rf/lab/ws")
    ensure_ws_proxy(PANELS, "    ProxyPass /rf/lab http://127.0.0.1:8790/rf/lab",
                    "http://127.0.0.1:8790/rf/lab/ws")
    link = APACHE / "sites-enabled/rf-ojos-internal.conf"
    if not link.exists():
        link.symlink_to("../sites-available/rf-ojos-internal.conf")
    print("[ojos] Apache configurado")
    return 0


if __name__ == "__main__":
    sys.exit(main())
