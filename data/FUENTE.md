# Datos y definición de activación

Los archivos simulan la telemetría de un SaaS de informes al **1 de marzo de 2026 a las 00:00 UTC**. Las cuentas, los eventos, la mezcla de plataformas y las tasas fueron diseñados para el ejercicio. Se pueden regenerar desde el directorio del proyecto con `python data/generate.py`. El generador escribe en UTF-8, con terminaciones LF e identificadores estables.

| Archivo | Grano | Contenido |
| --- | --- | --- |
| `accounts.csv` | Una fila por cuenta | 532 altas, con plataforma inicial y fecha UTC. |
| `events.csv` | Una fila por entrega del SDK | 1.527 entregas, correspondientes a 1.506 eventos lógicos. Incluyen nombre de acción, actor y fecha UTC. |

Una cuenta entra en el denominador al completar siete días desde su alta. Para activarse debe tener al menos una publicación dentro de la ventana que incluye el instante de alta y excluye el cierre del séptimo día. Las 12 cuentas todavía inmaduras conservan su fila en el modelo intermedio. Sus marcas de elegibilidad y activación quedan en falso hasta completar la ventana. Sus altas sí cuentan en `signup_volume`.

El SDK actual emite `report_published`. Un cliente Android anterior enviaba `report_shared_v1` para la misma acción. Cada `event_id` conserva su identidad al retransmitirse, con un `delivery_id` distinto y carga idéntica. La definición vigente acepta ambos nombres y toma una sola señal por evento lógico. El cambio solicitado consiste en contar únicamente las publicaciones de personas. La variante `broken` pierde el alias al incorporar el filtro. La variante `fixed` conserva ambos nombres.

## Resultado reproducible

La tasa es cuentas activadas divididas por cuentas maduras. La diferencia entre dos tasas se expresa en puntos porcentuales.

| Plataforma | Cuentas maduras | Base | Cambio con regresión | Cambio corregido |
| --- | ---: | ---: | ---: | ---: |
| Android | 20 | 12 | 6 | 12 |
| iOS | 100 | 60 | 59 | 59 |
| Web | 400 | 240 | 239 | 239 |
| **Total activadas** | **520** | **312** | **304** | **310** |

En el escenario con regresión, la tasa global baja de 60 % a 58,46 % y Android baja de 60 % a 30 %. En el corregido, el cambio global de 60 % a 59,62 % corresponde a dos cuentas que solo publicaron por automatización.

## Filas para auditar

| Cuenta | Caso | Qué comprobar |
| --- | --- | --- |
| `acc-android-001` | Alias histórico con retransmisión y segunda publicación | Dos eventos lógicos de publicación de una misma cuenta. Se activa con la base y el cambio corregido. |
| `acc-android-016` | Alias y nombre actual | Perder un evento de esta cuenta mantiene su activación porque también publicó con el nombre actual. |
| `acc-web-003`, `acc-ios-003` | Solo publica la automatización | Desaparecen del numerador en ambas variantes. |
| `acc-web-001`, `acc-web-002` | Publicación al alta y un segundo antes del cierre | Ambas entran en la ventana. |
| `acc-web-004`, `acc-web-005` | Publicación al cierre exacto y registro importado previo al alta | Ambas quedan fuera de la ventana. |
| `acc-web-400` | Cumple siete días exactamente al corte | Entra en el denominador. |
| `acc-web-401` | Cuenta reciente con publicación humana | Queda fuera de la cohorte madura. |

Los resultados dependen de una muestra construida para exhibir estos comportamientos. Los volúmenes y umbrales de la demostración no se estimaron a partir de clientes reales.
