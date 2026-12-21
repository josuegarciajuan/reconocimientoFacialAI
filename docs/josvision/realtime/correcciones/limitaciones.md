# Limitaciones y lo que NO se acredita

1. **Latencia fisica completa**: SIN MEDIR. Ningun numero de software (ni la confirmacion del
   navegador) se presenta como latencia fisica.
2. **Seguimiento corporal humano**: BLOQUEADO. No hay video humano autorizado en el repositorio;
   el modelo real se ejecuto sobre escenas artificiales. `no_subject` no se usa como buen
   rendimiento de seguimiento.
3. **Pruebas prolongadas**: 60 s ejecutados; 600/900/900/3600 s NOT_RUN (comandos disponibles).
4. **Oraculo geometrico independiente de desplazamiento** (T-COR06-03..05): NOT_RUN. La
   asociacion se garantiza por construccion (un unico mensaje JVR1 con `frame`+`pose`+payload) y
   se prueba a nivel de motor/transporte, pero no con la prueba negativa de coordenadas desplazadas.
5. **RTSP**: adaptador `rtsp_ffmpeg` existente, pero no se levanto servidor RTSP aislado en este
   host (T-COR03-13 BLOCKED).
6. **RF laboral remoto**: la resolucion de camaras en servidor usa `JOSVISION_CAMERA_SOURCES`;
   por defecto solo la instancia local (Ojos). Para RF laboral hay que configurar su `live_base`
   y token en `.env` del servidor del laboratorio; sin ello devuelve `instance_not_configured`
   (nunca reutiliza el live local).
7. **Emisor de la webcam del portatil** (bridge externo): fuera del repositorio. El runtime mide
   FPS de entrada y marca `SOURCE_TIMING_UNKNOWN`; no se atribuye el retraso al emisor sin datos.
   La instrumentacion necesaria (timestamps de captura) se documenta en `cor03-fuentes`.
8. **Host compartido** (load medio-alto): las cifras de FPS no son extrapolables a hardware dedicado.
9. **LAT-01 no aprobada**; G2 bloqueado; PER-04/PER-05 bloqueadas.
