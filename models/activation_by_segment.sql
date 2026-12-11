SELECT
    platform,
    COUNT(*) FILTER (WHERE is_eligible) AS eligible,
    COUNT(*) FILTER (WHERE is_activated) AS activated,
    activated::DOUBLE / NULLIF(eligible, 0) AS activation_rate
FROM {{ ref('account_activation') }}
GROUP BY platform
