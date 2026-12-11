# Umbral

Umbral evalúa qué cambia en una métrica antes de publicar una nueva versión de sus modelos SQL. La CLI materializa una versión candidata en DuckDB, compara filas y tasas por plataforma y conserva la evidencia junto al plan. Los consumidores siguen leyendo la versión vigente mientras se revisa el cambio.

![Informe de Umbral. La tasa global cae 1,54 puntos, mientras que Android pierde 30 puntos y bloquea la publicación.](docs/caso-android.png)

El **informe interactivo** incluye dos corridas, las filas afectadas, el cambio de SQL y el historial de publicación. Para explorarlo, descargá el HTML desde GitHub con **Download raw file** y abrilo en tu navegador. El informe funciona sin servidor ni conexión. [Informe](web/caso.html) · [Arquitectura y diagramas](docs/arquitectura.md) · [Origen de los datos](data/FUENTE.md)

## Qué pasó

El producto considera activada una cuenta que publica su primer informe en los siete días siguientes al alta. La definición inicial también cuenta publicaciones de procesos automáticos. Una propuesta para excluirlos olvida que un cliente Android antiguo usaba otro nombre para la misma acción.

| Versión | Activadas sobre 520 elegibles | Android, sobre 20 elegibles | Decisión |
| --- | ---: | ---: | --- |
| Original | 312 · 60,00 % | 12 · 60 % | Referencia publicada |
| Propuesta con regresión | 304 · 58,46 % | 6 · 30 % | Bloqueada por plataforma |
| Propuesta corregida | 310 · 59,62 % | 12 · 60 % | Apta para publicar |

La cuenta `acc-android-001` permite seguir el incidente desde las entregas duplicadas del SDK hasta su marca de activación. En `acc-android-016` también desaparece una señal, pero la cuenta conserva otra publicación válida. Eso explica por qué el número de eventos perdidos y el de usuarios afectados pueden ser diferentes. La telemetría y las reglas de publicación son sintéticas.

## Cómo probarlo

Desde la raíz del repositorio, con Python 3.11 o 3.12, este recorrido reproduce el informe. En PowerShell se puede invocar directamente el intérprete del entorno virtual.

```powershell
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt
.venv/Scripts/python -m umbral demo --output web/caso.html
```

En macOS o Linux se usan estos comandos.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m umbral demo --output web/caso.html
```

`demo` usa una base en memoria. Primero intenta publicar la propuesta defectuosa, después publica la corrección y por último revierte el cambio. El resultado incluye tres revisiones y evidencia del intento bloqueado. Solo la instalación de DuckDB necesita acceso a internet.

### Revisar un cambio en una base persistente

Este recorrido usa la ruta predeterminada `.runtime/umbral.duckdb`. Cada comando también admite `--db RUTA` para elegir otro archivo.

```powershell
.venv/Scripts/python -m umbral init
$rota = .venv/Scripts/python -m umbral plan --scenario broken | ConvertFrom-Json
.venv/Scripts/python -m umbral report $rota.plan_id
.venv/Scripts/python -m umbral promote $rota.plan_id
.venv/Scripts/python -m umbral metrics

$corregida = .venv/Scripts/python -m umbral plan --scenario fixed | ConvertFrom-Json
$publicada = .venv/Scripts/python -m umbral promote $corregida.plan_id | ConvertFrom-Json
.venv/Scripts/python -m umbral metrics
.venv/Scripts/python -m umbral rollback --expected-revision $publicada.revision --request-id ensayo-01
.venv/Scripts/python -m umbral status
```

`plan` guarda el informe incluso si quedan reglas bloqueantes. Tanto el plan bloqueado como el intento de promoverlo devuelven el código de salida **3**, de modo que un job de CI puede detenerse e inspeccionar el identificador devuelto por `plan`. El código **0** indica éxito y **2** indica un comando inválido, un error de ejecución o una base desactualizada. Una promoción repetida del mismo plan devuelve el registro de su primera publicación. Para publicar de nuevo después de una reversión, se crea un plan sobre la nueva revisión.

Para revisar SQL propio, copiá un modelo de `models/` a otra carpeta con el mismo nombre de archivo, editalo y pasá la carpeta a `plan --overlay RUTA`. `plan --models RUTA --data RUTA` también admite un juego completo de modelos y fuentes con los contratos de este caso. Los archivos SQL son entradas de desarrollo de confianza. Las referencias entre relaciones se escriben como `{{ ref('accounts') }}`.

### Qué ve un consumidor

Un tablero o un cliente de DuckDB puede leer la revisión activa con una consulta estable, antes y después de la promoción. La CLI `metrics` ejecuta esta misma lectura.

```sql
SELECT platform, eligible, activated, activation_rate
FROM published.activation_by_segment
ORDER BY platform;
```

El cambio se prepara en tablas físicas separadas. La promoción actualiza las vistas y el historial en una transacción. Si otro plan ya modificó la revisión activa, el candidato necesita volver a evaluarse. La reversión vuelve a apuntar a las tablas de la versión anterior y deja registrada una revisión nueva.

## Dónde revisar el código

| Pieza | Decisión que se puede inspeccionar |
| --- | --- |
| [Modelos de activación](models/account_activation.sql) | Ventana de siete días, elegibilidad y relación entre cuentas y señales. |
| [Planificador](umbral/engine.py) | Grafo de referencias y huellas de modelos, padres y archivos de origen. Una rama intacta puede compartir su tabla física con la referencia. |
| [Comparador y reglas](umbral/audit.py) | Comparación por clave, muestras antes/después, consistencia de agregados, soporte de cada segmento y umbrales en puntos porcentuales. |
| [Catálogo de publicación](umbral/catalog.py) | Transacciones, comparación de la revisión esperada, vistas estables, idempotencia e historial de reversiones. |
| [Prueba de la CLI](tests/test_cli.py) | Distintos procesos usan la misma base para ensayar rechazo, publicación, lectura y reversión. |

## Verificación y alcance

Las pruebas ejecutan la CLI en procesos separados contra el mismo archivo DuckDB. Cubren, entre otros casos, claves duplicadas, revisiones obsoletas, reintentos y reversión. En cada cambio, GitHub Actions ejecuta la suite y comprueba que regenerar los datos y el informe reproduce los archivos incluidos. [Pruebas](tests/) · [Workflow](.github/workflows/pruebas.yml)

```powershell
.venv/Scripts/python -m unittest discover -s tests -v
```

En macOS o Linux, ejecutá `.venv/bin/python -m unittest discover -s tests -v`. Para reconstruir las dos fuentes CSV usá `python data/generate.py`.

El catálogo admite un escritor local y modelos SQL de confianza. Comparar exactamente por clave requiere leer las dos relaciones, aunque solo se guarden cinco filas de ejemplo. Los umbrales y la mezcla de plataformas pertenecen a una muestra sintética. Un error presente en las dos definiciones puede dar una diferencia de cero.

## Referencias de diseño

SQLMesh describe entornos que apuntan a versiones físicas de modelos y planes que identifican los cambios indirectos. Umbral toma esa idea para revisar una métrica de producto en un único archivo DuckDB. El cálculo de huellas, el planificador y el catálogo están implementados en este proyecto. [Planes de SQLMesh](https://sqlmesh.readthedocs.io/en/stable/concepts/plans/)

El proyecto abierto data-diff, de Datafold, documentó estrategias para comparar tablas por su contenido. Umbral usa una comparación exacta dentro de una misma base y conecta las diferencias con cuentas, plataformas y una decisión de publicación. [Repositorio de data-diff](https://github.com/datafold/data-diff) · [Descripción de sus algoritmos](https://github.com/datafold/data-diff/blob/master/docs/technical-explanation.md)
