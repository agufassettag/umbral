-- Una publicación lógica puede tener varias entregas por reintentos del SDK.
-- El alias report_shared_v1 corresponde a la misma acción en Android histórico.
WITH deduplicated AS (
    SELECT
        event_id,
        account_id,
        event_at,
        event_name,
        actor_type,
        ROW_NUMBER() OVER (PARTITION BY event_id ORDER BY delivery_id) AS delivery_number
    FROM {{ ref('events') }}
)
SELECT event_id, account_id, event_at
FROM deduplicated
WHERE delivery_number = 1
  AND event_name IN ('report_published', 'report_shared_v1')
