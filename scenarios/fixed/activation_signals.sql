-- Reconoce ambos nombres de publicación y excluye actores automáticos.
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
  AND actor_type = 'human'
