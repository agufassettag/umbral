-- Cohorte madura al cierre congelado. El instante exacto del día 7 ya queda fuera.
WITH cohorts AS (
    SELECT
        account_id,
        platform,
        signup_at,
        signup_at + INTERVAL '7 days' AS window_end,
        signup_at + INTERVAL '7 days' <= TIMESTAMPTZ '2026-03-01 00:00:00+00' AS is_eligible
    FROM {{ ref('accounts') }}
)
SELECT
    c.account_id,
    c.platform,
    c.signup_at,
    c.is_eligible,
    c.is_eligible AND COUNT(s.event_id) > 0 AS is_activated
FROM cohorts AS c
LEFT JOIN {{ ref('activation_signals') }} AS s
    ON s.account_id = c.account_id
    AND s.event_at >= c.signup_at
    AND s.event_at < c.window_end
GROUP BY c.account_id, c.platform, c.signup_at, c.is_eligible
