"""LAB02.2 · Distribución de muestras (buzones acotados, en el laboratorio).

El núcleo ``packages/josvision`` NO cambia: la API pública de ``Session`` ya distribuye una
misma ``Observation`` a todos los consumidores. Aquí se añade la política de colas acotadas
para el directo de LAB02, sin tocar el núcleo (ver ADR-0011):

* **Estado** (observaciones): política «reemplazar el más antiguo»; se cuentan ``dropped``.
* **Episodios** (eventos): política «sin pérdida silenciosa»; si el buzón está lleno, se
  rechaza explícitamente y se cuenta (``episodes_rejected``), nunca se descarta en silencio.
* **Una inferencia por fotograma seleccionado**: ``SharedInferenceDistributor.process_frame``
  invoca ``pose_fn`` una sola vez por (fuente, generación, fotograma, modelo, configuración,
  ámbito) y comparte el MISMO resultado entre consumidores.
* Dos instalaciones aisladas (dos distribuidores) NO comparten resultado ni caché.
* Reinicio de fuente (nueva ``generation``): nuevo ámbito de reparto, sin reutilizar la caché
  de la generación anterior y sin reiniciar los contadores acumulados.
* Consumidor lento: la cola se satura, se reemplaza lo antiguo y se cuenta el descarte; la
  edad de lo retenido queda acotada por ``capacity * periodo``.
* Desconexión/reconexión de un consumidor: mientras está desconectado no acumula; se cuentan
  los descartes y al reconectar se reanuda sin perder los contadores.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Optional

DROP_OLDEST = "drop_oldest"
NO_SILENT_LOSS = "no_silent_loss"
POLICIES = (DROP_OLDEST, NO_SILENT_LOSS)


class ConsumerMailbox:
    """Buzón acotado de un consumidor: estado y episodios con políticas distintas."""

    def __init__(self, name: str, capacity: int, policy: str = DROP_OLDEST):
        if int(capacity) < 1:
            raise ValueError("capacity debe ser >= 1")
        if policy not in POLICIES:
            raise ValueError(f"política desconocida: {policy}")
        self.name = name
        self.capacity = int(capacity)
        self.policy = policy
        self._state: deque = deque()
        self._episodes: deque = deque()
        self.connected = True
        self.reconnects = 0
        self.offered = 0
        self.dropped = 0
        self.overflow_rejected = 0
        self.episodes_offered = 0
        self.episodes_rejected = 0
        self.episodes_delivered = 0

    def disconnect(self) -> None:
        self.connected = False

    def reconnect(self) -> None:
        if not self.connected:
            self.reconnects += 1
        self.connected = True

    def offer(self, item: Any) -> bool:
        """Ofrece una observación de estado. Devuelve ``True`` si quedó en el buzón."""
        self.offered += 1
        if not self.connected:
            self.dropped += 1
            return False
        if len(self._state) >= self.capacity:
            if self.policy == DROP_OLDEST:
                self._state.popleft()
                self.dropped += 1
            else:  # NO_SILENT_LOSS: se rechaza explícitamente lo nuevo, se cuenta
                self.overflow_rejected += 1
                return False
        self._state.append(item)
        return True

    def offer_episode(self, event: Any) -> bool:
        """Ofrece un episodio con «sin pérdida silenciosa»: rechazo explícito y contado."""
        self.episodes_offered += 1
        if not self.connected or len(self._episodes) >= self.capacity:
            self.episodes_rejected += 1
            return False
        self._episodes.append(event)
        return True

    def drain(self, handler: Optional[Callable] = None) -> list:
        items = list(self._state)
        self._state.clear()
        if handler is not None:
            for it in items:
                handler(it)
        return items

    def drain_episodes(self, handler: Optional[Callable] = None) -> list:
        items = list(self._episodes)
        self._episodes.clear()
        if handler is not None:
            for it in items:
                handler(it)
        self.episodes_delivered += len(items)
        return items

    def pending(self) -> int:
        return len(self._state)

    def max_age_us(self, now_us: int) -> Optional[int]:
        """Edad máxima de lo retenido (observaciones tienen ``t_origin_us``)."""
        ages = [int(now_us) - int(getattr(it, "t_origin_us")) for it in self._state
                if getattr(it, "t_origin_us", None) is not None]
        return max(ages) if ages else None

    def counters(self) -> dict:
        return {
            "name": self.name, "capacity": self.capacity, "policy": self.policy,
            "connected": self.connected, "reconnects": self.reconnects,
            "offered": self.offered, "dropped": self.dropped,
            "overflow_rejected": self.overflow_rejected, "pending": len(self._state),
            "episodes_offered": self.episodes_offered,
            "episodes_rejected": self.episodes_rejected,
            "episodes_delivered": self.episodes_delivered, "episodes_pending": len(self._episodes),
        }


@dataclass(frozen=True)
class ShareKey:
    source_id: str
    generation: int
    frame_key: str
    model: str
    config: str
    scope: str


class SharedInferenceDistributor:
    """Reparte una inferencia compartida por fotograma seleccionado entre consumidores."""

    def __init__(self, *, model: str = "injected-pose", config: str = "",
                 scope: str = "lab02", cache_size: int = 16):
        self.model = model
        self.config = config
        self.scope = scope
        self.cache_size = int(cache_size)
        self._cache: dict = {}
        self.mailboxes: dict = {}
        self.selected_frames = 0
        self.inferences = 0
        self.shared_hits = 0
        self.generations_seen: list = []

    def add_consumer(self, name: str, capacity: int, policy: str = DROP_OLDEST) -> ConsumerMailbox:
        mb = ConsumerMailbox(name, capacity, policy)
        self.mailboxes[name] = mb
        return mb

    def remove_consumer(self, name: str) -> None:
        self.mailboxes.pop(name, None)

    def disconnect(self, name: str) -> None:
        self.mailboxes[name].disconnect()

    def reconnect(self, name: str) -> None:
        self.mailboxes[name].reconnect()

    def process_frame(self, *, source_id: str, generation: int, frame_key: str,
                      pose_fn: Callable[[], Any], event: Any = None) -> Any:
        """Una inferencia por fotograma seleccionado; el resto del reparto es copia de la misma observación."""
        if generation not in self.generations_seen:
            self.generations_seen.append(int(generation))
        key = ShareKey(source_id, int(generation), str(frame_key), self.model, self.config, self.scope)
        obs = self._cache.get(key)
        if obs is not None:
            self.shared_hits += 1
        else:
            obs = pose_fn()
            self.inferences += 1
            self.selected_frames += 1
            self._cache[key] = obs
            while len(self._cache) > self.cache_size:
                self._cache.pop(next(iter(self._cache)))
        self.distribute(obs, event=event)
        return obs

    def distribute(self, obs: Any, event: Any = None) -> dict:
        result = {}
        for name, mb in self.mailboxes.items():
            accepted = mb.offer(obs)
            ev_ok = None
            if event is not None:
                ev_ok = mb.offer_episode(event)
            result[name] = {"state_accepted": accepted, "episode_accepted": ev_ok}
        return result

    def summary(self) -> dict:
        consumers = {n: mb.counters() for n, mb in self.mailboxes.items()}
        return {
            "model": self.model, "config": self.config, "scope": self.scope,
            "selected_frames": self.selected_frames, "inferences": self.inferences,
            "shared_hits": self.shared_hits,
            "inferences_per_selected_frame": (
                (self.inferences / self.selected_frames) if self.selected_frames else None
            ),
            "generations_seen": list(self.generations_seen),
            "consumers": consumers,
        }


def parse_mailbox_specs(specs) -> list:
    """``"nombre:capacidad[:politica]"`` -> ``[(nombre, capacidad, politica)]``."""
    out = []
    for spec in specs or []:
        parts = str(spec).split(":")
        if len(parts) < 2 or len(parts) > 3:
            raise ValueError(f"especificación de buzón inválida: {spec!r} (usa nombre:capacidad[:politica])")
        name, cap = parts[0], int(parts[1])
        policy = parts[2] if len(parts) == 3 else DROP_OLDEST
        if policy not in POLICIES:
            raise ValueError(f"política desconocida en buzón {spec!r}: {policy}")
        out.append((name, cap, policy))
    return out


class MailboxFanoutConsumer:
    """Consumidor de laboratorio que reparte cada muestra/evento a buzones acotados (LAB02.2).

    Se registra en ``Session`` (necesita ``observations`` y ``arm.episodes``) para conectar
    los buzones de LAB02.2 con la ejecución en vivo de ``live-run``.
    """

    needs = ("observations", "arm.episodes")
    name = "mailboxes"

    def __init__(self, specs, name: str = "mailboxes"):
        self.name = name
        self.distributor = SharedInferenceDistributor(model="live", config="live-run", scope="lab02")
        for n, cap, policy in parse_mailbox_specs(specs):
            self.distributor.add_consumer(n, capacity=cap, policy=policy)
        self.samples_offered = 0
        self.events_offered = 0

    @property
    def mailboxes(self) -> dict:
        return self.distributor.mailboxes

    def on_sample(self, obs, ctx) -> None:
        self.samples_offered += 1
        for mb in self.mailboxes.values():
            mb.offer(obs)

    def on_event(self, event) -> None:
        self.events_offered += 1
        for mb in self.mailboxes.values():
            mb.offer_episode(event)

    def summary(self) -> dict:
        return {n: mb.counters() for n, mb in self.mailboxes.items()}

    def result(self) -> dict:
        return {"consumer": self.name, "samples_offered": self.samples_offered,
                "events_offered": self.events_offered, "mailboxes": self.summary()}
