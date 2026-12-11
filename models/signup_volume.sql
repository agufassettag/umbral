-- Rama independiente de la definición de activación. Incluye las altas recientes.
SELECT platform, COUNT(*) AS signups
FROM {{ ref('accounts') }}
GROUP BY platform
