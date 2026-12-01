"""Banco offline para comparar estrategias de muestreo — motor/scripts/stream_bench/

Contenido (módulos sin efectos al importar, para que pytest los use):

- `bench.py`: lectura de clips del banco, replay con las estrategias y agregación de métricas.
- `build_bench.py`: grabación de clips desde RTSP hacia `motor/sandbox_stream/banco/`.
- `make_reference.py`: genera la referencia automática (`face_every=1`) para un clip.
- `build_bench.py` deja un `manifest.json` con la lista de clips.

El banco vive en `motor/sandbox_stream/` (gitignored): datos, no código.
"""
