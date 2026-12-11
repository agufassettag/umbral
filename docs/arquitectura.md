# Arquitectura de Umbral

Un equipo quiere contar solo las publicaciones hechas por personas al medir la activación de su producto. El cambio parece pequeño. En la demostración, una primera versión de la consulta pierde la mitad de las activaciones de Android. Umbral permite inspeccionar qué filas cambiaron, qué regla impide publicar y qué información seguiría viendo el tablero en cada paso.

## Del archivo a la vista que consulta el tablero

```mermaid
flowchart LR
    A["CSV de cuentas y entregas"] --> P["Planificador Python"]
    M["Modelos SQL y referencias ref"] --> P
    S["Cambio de escenario"] --> P
    P -->|grafo y huellas| T["Tablas físicas versionadas en DuckDB"]
    T --> D["Comparación de filas y controles de activación"]
    H["Manifiesto vigente"] --> D
    D --> R["Plan con informe y manifiesto candidato"]
    R -->|promoción autorizada| C["Catálogo de revisiones"]
    C --> H
    C --> V["Vistas published"]
    T --> V
    V --> Q["Consultas del consumidor"]
```

Los componentes comparten un archivo DuckDB. Cada entrada del manifiesto asocia un nombre lógico con una tabla física. Así, el consumidor puede seguir consultando `published.activation_by_segment` mientras se construye una propuesta sobre tablas distintas. La preparación de un plan y su publicación son dos operaciones transaccionales separadas.

| Decisión | Efecto observable |
| --- | --- |
| Identificar cada fuente por su contenido | Un cambio en los bytes del CSV produce una versión diferente, incluso cuando se conserva el nombre del archivo. |
| Obtener el orden de ejecución desde las referencias SQL | El planificador resuelve primero cada dependencia. La huella de un modelo incorpora su SQL y las huellas de sus padres. Un cambio en una fuente también alcanza a las transformaciones que la consumen indirectamente. |
| Conservar tablas identificadas por huella | Dos planes pueden compartir una materialización existente. Una reconstrucción completa volvería a ejecutar incluso la rama `signup_volume`, que solo depende de las cuentas. |
| Guardar el informe junto al manifiesto | También queda evidencia de un candidato bloqueado. Es posible volver a inspeccionar las diferencias que impidieron promoverlo. |

El motor copia los CSV a un directorio temporal y calcula SHA-256 sobre las mismas copias que lee DuckDB. La huella física incluye la versión de DuckDB, la del formato interno y el nombre lógico. En el SQL también cuentan los espacios y los comentarios tras normalizar los saltos de línea. Las referencias se reconocen fuera de literales y comentarios. Un ciclo o un padre desconocido impide planificar. El ID del plan incorpora la revisión y el snapshot de partida, el escenario, las huellas físicas y el hash del código de auditoría. Por eso cambiar una regla permite volver a evaluar las mismas tablas. [Planificador y materialización](../umbral/engine.py)

El contrato de ejecución supone modelos locales de confianza y tablas físicas gestionadas por Umbral. Cada modelo usa una consulta `SELECT` con sus dependencias declaradas. El motor rechaza las referencias a tablas ajenas al modelo, las funciones de tabla, el muestreo y las funciones identificadas como volátiles o dependientes del contexto. El corte fijo en UTC hace reproducible la elegibilidad de las cuentas.

El cambio en `activation_signals` alcanza a `account_activation` y a sus dos agregados, `activation_global` y `activation_by_segment`. La rama de altas por plataforma se puede comprobar con su huella y con su tabla física. Una huella identifica los insumos de construcción. Verificar que el resultado conserva el significado de la métrica requiere controles adicionales.

## Cómo se decide si un plan se puede publicar

1. **Estructura y granularidad.** Cada relación tiene columnas requeridas y una clave declarada. Una clave vacía o repetida bloquea la propuesta e impide comparar esa relación. Esto evita que dos filas para una misma cuenta multipliquen las diferencias al hacer el cruce.
2. **Cambios por clave.** Si los dos manifiestos apuntan a la misma tabla inmutable, el comparador informa cero cambios directamente. Para tablas diferentes, un `FULL OUTER JOIN` en DuckDB empareja las dos versiones. `IS DISTINCT FROM` permite distinguir entre un nulo y un valor. El informe guarda los totales de altas, bajas y modificaciones, además de hasta cinco ejemplos ordenados por clave con la fila anterior y la propuesta.
3. **Coherencia del candidato.** Se comprueban las referencias a cuentas, la pertenencia de las activaciones a la cohorte elegible y la correspondencia entre los conteos individuales, los agregados por plataforma y el total. Una tasa con denominador cero debe ser nula.
4. **Política de publicación.** Un cambio absoluto superior a dos puntos porcentuales en el total o a cinco en una plataforma con al menos veinte elegibles en ambos lados bloquea el plan. Una plataforma nueva o con soporte insuficiente genera una advertencia. La desaparición de un grupo que alcanzaba el mínimo o la caída de su soporte por debajo de veinte lo bloquea. En la primera carga se verifican los contratos y se establece la referencia para las próximas comparaciones. [Comparador y política](../umbral/audit.py)

## Qué se construye en el caso Android

El generador entrega 532 cuentas ficticias y 1.527 entregas. Algunas entregas son reintentos del mismo evento. El modelo `activation_signals` conserva la primera por `event_id` según `delivery_id`. El modelo `account_activation` cuenta una cuenta como activada si tuvo alguna publicación en los siete días desde el alta, incluyendo el instante inicial y excluyendo el final. Solo participan en la tasa las 520 cuentas con la ventana completa al 1 de marzo de 2026 a las 00:00 UTC. [Definición de la cohorte](../models/account_activation.sql) · [Generador reproducible](../data/generate.py)

| Versión | Todas las plataformas | Android | Qué cambió en las señales |
| --- | --- | --- | --- |
| Base publicada | 312 / 520 · 60,00 % | 12 / 20 · 60 % | Reconoce los dos nombres de publicación y cuenta los actores automáticos. |
| Propuesta bloqueada | 304 / 520 · 58,46 % | 6 / 20 · 30 % | Filtra por actor humano y solo conserva el nombre nuevo del evento. |
| Propuesta corregida | 310 / 520 · 59,62 % | 12 / 20 · 60 % | Conserva el filtro humano y reconoce también `report_shared_v1`. |

La propuesta pierde 1,54 puntos porcentuales en el total y 30 en Android. Una sola cuenta de Android representa cinco puntos porque el denominador es 20. Por ejemplo, `acc-android-001` publicó con el nombre histórico del evento y se recupera al reponer el alias. El cambio válido se puede comprobar por separado en `acc-web-003` y `acc-ios-003`, cuyas publicaciones automáticas dejan de contar. [Propuesta inicial](../scenarios/broken/activation_signals.sql) · [Corrección](../scenarios/fixed/activation_signals.sql)

## Publicar y volver a la revisión anterior

```mermaid
sequenceDiagram
    actor Operador
    participant U as Umbral
    participant D as DuckDB
    Operador->>U: Preparar propuesta desde la revisión 1
    U->>D: Capturar revisión y snapshot vigentes
    U->>D: Materializar o reutilizar tablas en orden de dependencias
    U->>D: Comparar base y candidato y registrar informe y manifiesto
    alt Falla la regla de Android
        Operador->>U: Promover propuesta
        U-->>Operador: Bloqueada con evidencia
    else Corrección aprobada
        Operador->>U: Promover corrección
        U->>D: Verificar base y publicar vistas, revisión 2 e historial
        D-->>Operador: Corrección publicada
        Operador->>U: Revertir revisión 2 con ID de solicitud
        U->>D: Verificar revisión y publicar el manifiesto anterior como revisión 3
        D-->>Operador: Vistas restauradas
    end
```

La comparación y actualización condicional (*compare-and-swap*, CAS) comprueba el número de revisión y el identificador del snapshot. Si dos propuestas parten de la revisión 1 y una se publica primero, la segunda debe planificarse de nuevo. Incluso al volver a las tablas originales, la revisión 3 permite distinguir ese estado de la revisión 1. Cada promoción se identifica por su plan y cada reversión por su solicitud y revisión esperada. Un reintento devuelve el despliegue original. El cambio de vistas, el puntero vigente y el registro del despliegue comparten la transacción. [Catálogo](../umbral/catalog.py) · [Pruebas de revisión obsoleta, reversión y reintento](../tests/test_catalog.py)

## Alcance de la evidencia

Los datos fabricados fijan la mezcla de plataformas, los actores y los seis usuarios afectados por el alias. Permiten repetir el diagnóstico y verificar el resultado exacto. Inferir una caída real de producto requeriría auditar la instrumentación, la cobertura del SDK y la composición de las cohortes. El corte congelado también supone que las entregas disponibles representan el estado a evaluar.

En este caso las reglas comparan dos definiciones sobre los mismos datos. Sus tolerancias expresan una política de publicación. Un defecto compartido por ambas definiciones podría producir un delta de cero. En fuentes operativas, además, quien entrega los archivos debe garantizar que cuentas y eventos corresponden al mismo corte. La copia temporal captura los archivos en sucesión.

## Costo del diseño actual

Construir el grafo requiere recorrer modelos y dependencias. Calcular las huellas exige leer el SQL y los archivos de entrada. El costo de reconstrucción depende de las consultas de la rama invalidada. La auditoría tiene otro costo incluso cuando se reutilizan tablas. Para dos versiones de tamaños `n` y `m`, la comparación exacta por clave debe inspeccionar ambas relaciones. Un hash join requiere en promedio trabajo proporcional a `n + m` con claves únicas y suficiente memoria. El tamaño de las filas, las columnas comparadas, el conteo de claves distintas y el ordenamiento de la muestra también influyen. El auditor ejecuta consultas separadas para contar las diferencias y obtener ejemplos. Limitar el informe a cinco ejemplos por modelo acota su tamaño, aunque sigue siendo necesario buscar todas las diferencias.

## Evolución para un entorno con mayor volumen

Una evaluación con cargas reales empezaría midiendo por modelo los bytes escaneados, el tiempo de materialización, la memoria utilizada durante las comparaciones y el almacenamiento que retienen las revisiones. Si el costo se concentra en datos históricos estables, se podrían versionar particiones y comparar primero las que cambiaron. Esa estrategia necesitaría reglas de invalidación para correcciones tardías y ventanas que crucen particiones.

La implementación está pensada para un escritor local. Para publicar desde varios procesos en la nube haría falta coordinar la escritura y elegir un almacén cuyo mecanismo de publicación ofrezca las garantías de revisión y atomicidad que requieren los consumidores. Una política de retención debería preservar todas las tablas alcanzables desde las revisiones que aún admiten reversión.

SQLMesh documenta el uso de huellas, tablas físicas y entornos lógicos para planificar y publicar cambios de modelos. El proyecto abierto *data-diff* de Datafold ofrece una referencia para comparar tablas dentro de una base o entre bases. En Umbral las transformaciones y comparaciones se ejecutan directamente en DuckDB. [Planes en SQLMesh](https://sqlmesh.readthedocs.io/en/stable/concepts/plans/) · [Repositorio de data-diff](https://github.com/datafold/data-diff)
