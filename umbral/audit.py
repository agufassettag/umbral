"""Compara el contenido y la semántica de dos versiones físicas en DuckDB."""

import json
from fractions import Fraction
from math import isfinite

import duckdb


# La primera columna es la clave de la entidad, incluso en tablas agregadas.
COLUMNS = {
    "accounts": ("account_id", "platform", "signup_at"),
    "events": ("delivery_id", "event_id", "account_id", "event_at", "event_name", "actor_type"),
    "activation_signals": ("event_id", "account_id", "event_at"),
    "account_activation": ("account_id", "platform", "signup_at", "is_eligible", "is_activated"),
    "activation_by_segment": ("platform", "eligible", "activated", "activation_rate"),
    "activation_global": ("metric", "eligible", "activated", "activation_rate"),
    "signup_volume": ("platform", "signups"),
}
TEXT_FIELDS = {"account_id", "platform", "event_id", "delivery_id", "event_name", "actor_type", "metric"}
INTEGER_TYPES = {"TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT",
                 "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT"}
DATE_TYPES = {"DATE", "TIMESTAMP", "TIMESTAMP_S", "TIMESTAMP_MS", "TIMESTAMP_NS", "TIMESTAMP WITH TIME ZONE"}
SAMPLE_LIMIT = 5
MIN_SEGMENT = 20
GLOBAL_LIMIT = 2
SEGMENT_LIMIT = 5


def ident(name):
    return '"' + name.replace('"', '""') + '"'


def check(check_id, scope, value, detail):
    return {"id": check_id, "scope": scope, "level": "block" if value else "pass",
            "value": value, "detail": detail}


def expected_type(column, actual):
    """Se valida el tipo declarado antes de ejecutar operaciones sobre los valores."""
    if column in TEXT_FIELDS:
        return None if actual == "VARCHAR" else "texto"
    if column in {"signup_at", "event_at"}:
        return None if actual in DATE_TYPES else "fecha o timestamp"
    if column in {"eligible", "activated", "signups"}:
        return None if actual in INTEGER_TYPES else "entero"
    if column in {"is_eligible", "is_activated"}:
        return None if actual == "BOOLEAN" else "booleano"
    if column == "activation_rate":
        numeric = actual in INTEGER_TYPES or actual in {"FLOAT", "DOUBLE"} or actual.startswith("DECIMAL(")
        return None if numeric else "numérico"
    raise ValueError(f"Falta definir el tipo de {column}.")


def inspect_table(conn, table, model, side, checks):
    """Valida la forma y la clave antes de hacer un FULL JOIN que podría multiplicar filas."""
    try:
        description = conn.execute(f"SELECT * FROM {ident(table)} LIMIT 0").description
    except duckdb.Error:
        checks.append(check("relation", model, 1, f"La tabla de {side} no está disponible."))
        return None
    columns = {field[0]: str(field[1]) for field in description}
    missing = set(COLUMNS[model]) - set(columns)
    if missing:
        checks.append(check("columns", model, len(missing),
                            f"Faltan columnas en {side}: " + ", ".join(sorted(missing))))
        return None
    invalid_types = []
    for name in COLUMNS[model]:
        expected = expected_type(name, columns[name])
        if expected:
            invalid_types.append(f"{name}: {columns[name]} (se esperaba {expected})")
    if invalid_types:
        checks.append(check("column_types", model, len(invalid_types),
                            f"Tipos incompatibles en {side}: " + ", ".join(invalid_types)))
        return None
    key = ident(COLUMNS[model][0])
    bad_keys, repeated = conn.execute(f"""
        SELECT count(*) FILTER (WHERE {key} IS NULL OR trim(CAST({key} AS VARCHAR)) = ''),
               count({key}) - count(DISTINCT {key}) FROM {ident(table)}
    """).fetchone()
    checks.append(check("primary_key", model, bad_keys + repeated,
                        f"Clave de {side}: {bad_keys} vacías y {repeated} repeticiones."))
    if bad_keys or repeated:
        return None
    return columns


def differences(conn, model, old, new, old_cols, new_cols):
    key = COLUMNS[model][0]
    result = {"model": model, "key": [key], "added": None, "removed": None, "modified": None,
              "sampled": [], "comparable": False}
    if (old and not old_cols) or (new and not new_cols) or not (old or new):
        return result
    if old == new:
        result.update(added=0, removed=0, modified=0, comparable=True)
        return result
    previous = ident(old) if old else f"(SELECT * FROM {ident(new)} WHERE FALSE)"
    proposed = ident(new) if new else f"(SELECT * FROM {ident(old)} WHERE FALSE)"
    before_columns = old_cols or new_cols
    after_columns = new_cols or old_cols
    columns = sorted((set(before_columns) | set(after_columns)) - {key})
    changes = []
    for name in columns:
        left = f"b.{ident(name)}" if name in before_columns else "NULL"
        right = f"a.{ident(name)}" if name in after_columns else "NULL"
        # Una columna opcional puede cambiar de tipo. Comparar las representaciones
        # evita que DuckDB intente convertir, por ejemplo, texto libre en entero.
        if name in before_columns and name in after_columns and before_columns[name] != after_columns[name]:
            left, right = f"to_json({left})", f"to_json({right})"
        changes.append(f"({left} IS DISTINCT FROM {right})")
    pk = ident(key)
    delta = f"""
        SELECT coalesce(b.{pk}, a.{pk}) AS row_key,
               CASE WHEN b.{pk} IS NULL THEN 'added' WHEN a.{pk} IS NULL THEN 'removed'
                    WHEN {' OR '.join(changes) or 'FALSE'} THEN 'modified' END AS kind,
               CASE WHEN b.{pk} IS NOT NULL THEN to_json(b) END AS previous,
               CASE WHEN a.{pk} IS NOT NULL THEN to_json(a) END AS proposed
        FROM {previous} AS b FULL OUTER JOIN {proposed} AS a ON a.{pk}=b.{pk}
    """
    result.update(added=0, removed=0, modified=0, comparable=True)
    for kind, count in conn.execute(f"SELECT kind, count(*) FROM ({delta}) WHERE kind IS NOT NULL GROUP BY kind").fetchall():
        result[kind] = count
    sample = conn.execute(f"""
        SELECT row_key, kind, previous, proposed FROM ({delta})
        WHERE kind IS NOT NULL ORDER BY row_key LIMIT ?
    """, [SAMPLE_LIMIT]).fetchall()
    for value, kind, before, after in sample:
        result["sampled"].append({"key": {key: value}, "change": kind,
                                  "before": json.loads(before, parse_constant=str) if before else None,
                                  "after": json.loads(after, parse_constant=str) if after else None})
    return result


def violations(conn, checks, name, scope, sql, detail):
    try:
        count = conn.execute(f"SELECT count(*) FROM ({sql}) AS invalid").fetchone()[0]
        checks.append(check(name, scope, count, detail))
    except duckdb.Error:
        checks.append(check(name, scope, 1, detail + " Tipo de columna incompatible."))


def contracts(conn, after, checks):
    for model, table in after.items():
        table = ident(table)
        required = [ident(c) for c in COLUMNS[model] if c != "activation_rate"]
        predicates = [f"{col} IS NULL" for col in required]
        predicates += [f"trim(CAST({ident(c)} AS VARCHAR)) = ''" for c in COLUMNS[model] if c in TEXT_FIELDS]
        predicate = " OR ".join(predicates)
        violations(conn, checks, "required_values", model, f"SELECT 1 FROM {table} WHERE {predicate}",
                   "Todas las columnas obligatorias deben tener valor y los textos deben contener caracteres.")
        if model in ("activation_global", "activation_by_segment"):
            violations(conn, checks, "rate_contract", model, f"""
                SELECT 1 FROM {table}
                WHERE eligible < 0 OR activated < 0 OR activated > eligible
                   OR eligible != trunc(eligible) OR activated != trunc(activated)
                   OR NOT isfinite(CAST(eligible AS DOUBLE)) OR NOT isfinite(CAST(activated AS DOUBLE))
                   OR (eligible = 0 AND activation_rate IS NOT NULL)
                   OR (eligible > 0 AND (activation_rate IS NULL OR NOT isfinite(activation_rate)
                       OR activation_rate NOT BETWEEN 0 AND 1
                       OR abs(activation_rate - activated / eligible) > 1e-9))
            """, "Conteos enteros válidos y tasa igual a activadas/elegibles. Sin elegibles la tasa es nula.")
        if model == "activation_global":
            violations(conn, checks, "global_row", model, f"""
                SELECT 1 WHERE (SELECT count(*) FROM {table}) <> 1
                    OR (SELECT count(*) FROM {table} WHERE metric='activation') <> 1
            """, "La tabla global debe contener una sola fila para activation.")
        if model == "account_activation":
            violations(conn, checks, "eligibility", model, f"""
                SELECT 1 FROM {table} WHERE typeof(is_eligible) <> 'BOOLEAN'
                  OR typeof(is_activated) <> 'BOOLEAN' OR (is_activated AND NOT is_eligible)
            """, "Ambas banderas son booleanas. Una cuenta activada debe ser elegible.")
        if model == "signup_volume":
            violations(conn, checks, "signups", model, f"""
                SELECT 1 FROM {table} WHERE signups < 0 OR signups <> trunc(signups)
                   OR NOT isfinite(CAST(signups AS DOUBLE))
            """, "El volumen de altas debe ser un entero no negativo.")

    if "events" in after and "activation_signals" in after:
        violations(conn, checks, "event_origin", "activation_signals", f"""
            SELECT 1 FROM {ident(after['activation_signals'])} AS s
            ANTI JOIN {ident(after['events'])} AS e USING (event_id, account_id, event_at)
        """, "Cada señal debe corresponder a un evento con la misma cuenta y fecha.")
    if "accounts" in after:
        accounts = ident(after["accounts"])
        for model in ("events", "activation_signals", "account_activation"):
            if model in after:
                violations(conn, checks, "account_fk", model, f"""
                    SELECT 1 FROM {ident(after[model])} AS c
                    ANTI JOIN {accounts} AS a USING (account_id)
                """, "Las cuentas referenciadas deben existir en la fuente.")
        if "account_activation" in after:
            violations(conn, checks, "accounts_complete", "account_activation", f"""
                SELECT 1 FROM {accounts} AS a LEFT JOIN {ident(after['account_activation'])} AS c USING (account_id)
                WHERE c.account_id IS NULL OR a.platform IS DISTINCT FROM c.platform
                    OR a.signup_at IS DISTINCT FROM c.signup_at
            """, "Cada cuenta conserva su plataforma y fecha de alta en el modelo.")
        if "signup_volume" in after:
            violations(conn, checks, "signup_totals", "signup_volume", f"""
                SELECT 1 FROM (SELECT platform, count(*) AS expected FROM {accounts} GROUP BY platform) AS e
                FULL JOIN {ident(after['signup_volume'])} AS s USING (platform)
                WHERE expected IS DISTINCT FROM signups
            """, "Las altas por plataforma deben reproducir el volumen de cuentas.")
    if "account_activation" in after:
        for model in ("activation_global", "activation_by_segment"):
            if model not in after:
                continue
            grouped = model == "activation_by_segment"
            dimension = "platform," if grouped else ""
            group = "GROUP BY platform" if grouped else ""
            join = "USING (platform)" if grouped else "ON TRUE"
            violations(conn, checks, "rollup", model, f"""
                SELECT 1 FROM (
                    SELECT {dimension} count(*) FILTER (WHERE is_eligible) AS expected_e,
                           count(*) FILTER (WHERE is_activated) AS expected_a
                    FROM {ident(after['account_activation'])} {group}
                ) AS e FULL JOIN {ident(after[model])} AS s {join}
                WHERE expected_e IS DISTINCT FROM eligible OR expected_a IS DISTINCT FROM activated
            """, "Los conteos publicados deben coincidir con las cuentas individuales.")


def metric_rows(conn, table, key):
    if not table:
        return {}
    sql = f"""SELECT {ident(key)}, try_cast(eligible AS BIGINT), try_cast(activated AS BIGINT),
                     try_cast(activation_rate AS DOUBLE) FROM {ident(table)} ORDER BY 1"""
    return {group: (eligible, activated, rate if rate is not None and isfinite(rate) else None)
            for group, eligible, activated, rate in conn.execute(sql).fetchall()}


def segment(scope, group, previous, proposed, bootstrap):
    limit = GLOBAL_LIMIT if scope == "global" else SEGMENT_LIMIT
    old_e, old_a, old_rate = previous or (None, None, None)
    new_e, new_a, new_rate = proposed or (None, None, None)
    delta = None
    if old_e and new_e and old_a is not None and new_a is not None:
        delta = 100 * (Fraction(new_a, new_e) - Fraction(old_a, old_e))
    if bootstrap:
        level, reason = "pass", "baseline"
    elif proposed is None:
        level = "block" if scope == "global" or (old_e or 0) >= MIN_SEGMENT else "warning"
        reason = "removed"
    elif previous is None:
        level, reason = "warning", "added"
    elif not new_e and old_e and (scope == "global" or old_e >= MIN_SEGMENT):
        level, reason = "block", "coverage_lost"
    elif scope == "segment" and (old_e or 0) >= MIN_SEGMENT > (new_e or 0):
        level, reason = "block", "coverage_lost"
    elif delta is None or (scope == "segment" and min(old_e, new_e) < MIN_SEGMENT):
        level, reason = "warning", "insufficient_coverage"
    elif abs(delta) > limit:
        level, reason = "block", "drift"
    else:
        level, reason = "pass", "within_threshold"
    return {"scope": scope, "group": group, "before_eligible": old_e, "after_eligible": new_e,
            "before_activated": old_a, "after_activated": new_a, "before_rate": old_rate,
            "after_rate": new_rate, "delta_pp": round(float(delta), 6) if delta is not None else None,
            "threshold_pp": limit, "level": level, "reason": reason}


def compare(conn, before, after):
    """Genera un informe JSON. No modifica tablas ni presupone el escenario bajo prueba."""
    checks, models, segments = [], [], []
    old_valid, new_valid = {}, {}
    for model in COLUMNS:
        old, new = before.get(model), after.get(model)
        if not new:
            checks.append(check("missing_table", model, 1, "Falta el modelo en la versión propuesta."))
        new_cols = inspect_table(conn, new, model, "propuesta", checks) if new else None
        old_cols = new_cols if old == new else None
        if old and old != new:
            old_cols = inspect_table(conn, old, model, "referencia", checks)
        if old_cols:
            old_valid[model] = old
        if new_cols:
            new_valid[model] = new
        try:
            diff = differences(conn, model, old, new, old_cols, new_cols)
        except duckdb.Error:
            checks.append(check("row_comparison", model, 1, "No se pueden comparar los tipos de ambas versiones."))
            diff = differences(conn, model, None, None, None, None)
        models.append(diff)
    contracts(conn, new_valid, checks)
    for model, scope in (("activation_global", "global"), ("activation_by_segment", "segment")):
        key = COLUMNS[model][0]
        old_rows = metric_rows(conn, old_valid.get(model), key)
        new_rows = metric_rows(conn, new_valid.get(model), key)
        invalid_relation = (model in before and model not in old_valid) or (model in after and model not in new_valid)
        for group in sorted(old_rows.keys() | new_rows.keys()):
            row = segment(scope, "global" if scope == "global" else group,
                          old_rows.get(group), new_rows.get(group), not before)
            if invalid_relation:
                row.update(level="block", reason="invalid_relation")
            segments.append(row)
    levels = {row["level"] for row in checks + segments}
    verdict = "blocked" if "block" in levels else "warning" if "warning" in levels else "passed"
    return {"blocked": verdict == "blocked", "verdict": verdict, "checks": checks,
            "models": models, "segments": segments,
            "policy": {"global_pp": GLOBAL_LIMIT, "segment_pp": SEGMENT_LIMIT,
                       "min_segment_eligible": MIN_SEGMENT, "sample_limit": SAMPLE_LIMIT}}
