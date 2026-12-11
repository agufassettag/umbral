"""Render de un incidente ya ejecutado. El HTML resultante funciona sin servidor."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from html import escape
from pathlib import Path


TEMPLATE = Path(__file__).resolve().parent.parent / "web" / "caso.template.html"
STATE = {"pass": "Dentro del límite", "warning": "Revisar", "block": "Bloquea"}
CHANGE = {"new": "Nuevo", "direct": "SQL modificado", "downstream": "Dependencia modificada", "unchanged": "Sin cambios"}
ACTION = {"promote": "Promoción", "rollback": "Rollback", "bootstrap": "Versión inicial", "publish": "Publicación"}


def html(value: object) -> str:
    return escape(str(value), quote=True)


def decimal(value: float, digits: int = 2) -> str:
    return f"{value:,.{digits}f}".translate(str.maketrans(".,", ",."))


def count(value: int | None) -> str:
    return "s/d" if value is None else decimal(value, 0)


def rate(value: float | None) -> str:
    return "s/d" if value is None else f"{decimal(value * 100)} %"


def delta(value: float | None) -> str:
    if value is None:
        return "s/d"
    sign = "−" if value < 0 else "+" if value > 0 else ""
    return f"{sign}{decimal(abs(value))} pp"


def group(name: str) -> str:
    return {"global": "Todas las plataformas", "android": "Android", "ios": "iOS", "web": "Web"}.get(name.lower(), name)


def state(level: str) -> str:
    return f'<span class="state {html(level)}">{html(STATE.get(level, level))}</span>'


def _metric(label: str, value: str, note: str, tone: str = "") -> str:
    return f'<div class="metric {tone}"><h4>{html(label)}</h4><p class="number">{html(value)}</p><p>{html(note)}</p></div>'


def _overview(report: dict) -> str:
    segments = report["segments"]
    summary = next((row for row in segments if row["scope"] == "global"), None)
    cohorts = [row for row in segments if row["scope"] == "segment" and row["delta_pp"] is not None]
    # Keep the same platform in view across the incident and its correction.
    focus = next((row for row in cohorts if row["group"].lower() == "android"), None)
    if focus is None and cohorts:
        focus = max(cohorts, key=lambda row: abs(row["delta_pp"]))
    if summary:
        headline = _metric("Cambio global", delta(summary["delta_pp"]), f'{count(summary["before_eligible"])} cuentas elegibles en la base.')
    else:
        headline = _metric("Cambio global", "s/d", "La comparación global no está disponible.")
    if focus:
        headline += _metric(f'Cambio en {group(focus["group"])}', delta(focus["delta_pp"]),
                            f'{count(focus["before_eligible"])} cuentas elegibles en la base.', "segment-focus")
    engine = report["engine"]
    headline += _metric("Modelos reutilizados", f'{len(engine["reused"])} de {len(engine["order"])}',
                        f'{len(engine["built"])} modelos materializados en este plan.')
    return '<div class="metrics">' + headline + '</div>'


def _evidence(report: dict) -> str:
    rows = []
    for row in report["segments"]:
        before = f'{count(row["before_activated"])} / {count(row["before_eligible"])}'
        after = f'{count(row["after_activated"])} / {count(row["after_eligible"])}'
        threshold = row["threshold_pp"]
        limit = "s/d" if threshold is None else f'{decimal(threshold)} pp'
        rows.append(
            f'<tr><th scope="row">{html(group(row["group"]))}</th>'
            f'<td>{rate(row["before_rate"])}<small>{before}</small></td>'
            f'<td>{rate(row["after_rate"])}<small>{after}</small></td>'
            f'<td class="change">{delta(row["delta_pp"])}</td><td>{limit}</td><td>{state(row["level"])}</td></tr>'
        )
    support = report["policy"]["min_segment_eligible"]
    return (
        '<div class="table-scroll" tabindex="0" role="region" aria-label="Resultados por plataforma">'
        '<table><caption class="sr">Activación en siete días. Cada celda indica la tasa y debajo las cuentas activadas sobre las elegibles.</caption>'
        '<thead><tr><th scope="col">Plataforma</th><th scope="col">Base</th><th scope="col">Candidata</th>'
        '<th scope="col">Diferencia</th><th scope="col">Límite</th><th scope="col">Control</th></tr></thead>'
        '<tbody>' + ''.join(rows) + '</tbody></table></div>'
        + f'<p class="table-note">pp = puntos porcentuales. La regla por plataforma requiere al menos {count(support)} cuentas elegibles en cada versión.</p>'
    )


def _dag(engine: dict, scenario: str) -> str:
    """Dibuja cada dependencia en el nivel topológico calculado de su padre."""
    sources, models = engine["sources"], engine["models"]
    nodes = {**sources, **models}
    names = list(sources) + list(engine["order"])
    edges = [(parent, name) for name in engine["order"] for parent in models[name]["parents"]]
    levels: dict[str, int] = {}
    for name in names:
        parents = models[name]["parents"] if name in models else []
        levels[name] = 1 + max((levels[parent] for parent in parents), default=-1)
    columns = [[name for name in names if levels[name] == level] for level in range(max(levels.values()) + 1)]
    # Place children near their parents and keep longer edges above intervening nodes.
    positions = {}
    for column in columns:
        def parent_position(name):
            parents = models[name]["parents"] if name in models else []
            return sum(positions[parent] for parent in parents) / len(parents) if parents else 0

        column.sort(key=parent_position)
        positions.update({name: (i + .5) / len(column) for i, name in enumerate(column)})
    long_edges = [(parent, child) for parent, child in edges if levels[child] > levels[parent] + 1]
    top_margin = len(long_edges) * 14
    max_rows = max(map(len, columns))
    longest = max(map(len, names))
    cell_w = max(124, 14 + longest * 7)
    cell_h, gap_x, step_y, pad = 49, 43, 80, 8
    width = (cell_w + gap_x) * len(columns) - gap_x + 2 * pad
    height = top_margin + (max_rows - 1) * step_y + cell_h + 2 * pad
    points = {}
    for col, column in enumerate(columns):
        for row, name in enumerate(column):
            points[name] = (pad + col * (cell_w + gap_x), pad + top_margin + (row + (max_rows - len(column)) / 2) * step_y)
    marker = "arrow-" + scenario
    chart = [f'<svg class="dag" viewBox="0 0 {width} {height}" style="min-width:{int(width * .72)}px" role="img" aria-label="Grafo de dependencias SQL. La lista de nodos y sus dependencias se detalla debajo.">',
             f'<defs><marker id="{marker}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M 0 0 L 10 5 L 0 10 Z" fill="#7c8581"/></marker></defs>']
    for parent, child in edges:
        x1, y1 = points[parent]
        x2, y2 = points[child]
        x1 += cell_w
        y1 += cell_h / 2
        parents = models[child]["parents"]
        inlet = (parents.index(parent) + 1) / (len(parents) + 1)
        y2 += cell_h * inlet
        mid = (x1 + x2) / 2
        if (parent, child) in long_edges:
            lane = pad + 14 * long_edges.index((parent, child))
            path = f'M {x1} {y1} H {x1 + gap_x / 3} V {lane} H {x2 - gap_x / 3} V {y2} H {x2 - 2}'
        else:
            path = f'M {x1} {y1} C {mid} {y1}, {mid} {y2}, {x2-2} {y2}'
        chart.append(f'<path d="{path}" fill="none" stroke="#7c8581" stroke-width="1.5" stroke-linejoin="round" marker-end="url(#{marker})"/>')
    items = []
    for name in names:
        x, y = points[name]
        node = nodes[name]
        if name in sources:
            tone, label = "source", "Fuente"
        elif node["materialization"] == "reused":
            tone, label = "reused", "Reutilizado"
        else:
            tone, label = "built", "Reconstruido"
        chart.append(
            f'<g class="node {tone}"><rect x="{x}" y="{y}" width="{cell_w}" height="{cell_h}" rx="6"/>'
            f'<text x="{x+8}" y="{y+19}">{html(name)}</text><text class="sub" x="{x+8}" y="{y+36}">{label}</text></g>'
        )
        parents = ', '.join(node.get("parents", []))
        why = CHANGE.get(node.get("change"), node.get("change", ""))
        detail = (f' · depende de {html(parents)}' if parents else '') + (f' · {html(why)}' if why and name in models else '')
        items.append(f'<li><code>{html(name)}</code> · {label}{detail}</li>')
    chart.append('</svg>')
    return ('<div class="dag-scroll" role="region" tabindex="0" aria-label="Grafo desplazable">' + ''.join(chart) +
            '</div><details><summary>Ver dependencias en texto</summary><ul class="node-list">' +
            ''.join(items) + '</ul></details>')


def _details(report: dict) -> str:
    model_rows = []
    samples = []
    for model in report["models"]:
        name = html(model["model"])
        model_rows.append(f'<tr><th scope="row"><code>{name}</code></th><td>{count(model["added"])}</td>'
                          f'<td>{count(model["removed"])}</td><td>{count(model["modified"])}</td></tr>')
        if model.get("sampled"):
            sample = model["sampled"][0]
            snippet = json.dumps(sample, indent=2, ensure_ascii=False)
            samples.append(f'<details class="nested"><summary>Ejemplo de fila de <code>{name}</code></summary><pre>{html(snippet)}</pre></details>')
    checks = ''.join(f'<li><div><code>{html(check["id"])}</code><p>{html(check["detail"])}</p></div>{state(check["level"])}</li>'
                     for check in report["checks"])
    changed_sql = []
    for name, node in report["engine"]["models"].items():
        if node["change"] == "direct" and node.get("sql"):
            if node.get("sql_diff"):
                lines = []
                for line in node["sql_diff"].splitlines():
                    tone = ""
                    if line.startswith("+") and not line.startswith("+++"):
                        tone = "plus"
                    elif line.startswith("-") and not line.startswith("---"):
                        tone = "minus"
                    lines.append(f'<span class="{tone}">{html(line)}</span>')
                displayed = "\n".join(lines)
                label = "Comparar SQL base y candidato"
            else:
                displayed = html(node["sql"])
                label = "SQL candidato"
            changed_sql.append(f'<details><summary>{label} · <code>{html(name)}</code></summary>'
                               f'<pre class="sql-diff"><code>{displayed}</code></pre></details>')
    return (
        ''.join(changed_sql) + '<details><summary>Cambios de filas por modelo</summary><div class="table-scroll" tabindex="0">'
        '<table><thead><tr><th scope="col">Modelo</th><th scope="col">Altas</th><th scope="col">Bajas</th><th scope="col">Modificadas</th></tr></thead><tbody>'
        + ''.join(model_rows) + '</tbody></table></div>' + ''.join(samples) + '</details>'
        + '<details><summary>Todos los controles del plan</summary><ul class="checks">' + checks + '</ul></details>'
    )


def _scenario(payload: dict, key: str) -> str:
    report = payload.get("report", payload)
    blocked = report["blocked"]
    if blocked:
        heading, tone = "Publicación bloqueada", "block"
    elif report["verdict"] == "warning":
        heading, tone = "Apta con observaciones", "warning"
    else:
        heading, tone = "Apta para publicar", "pass"
    block_checks = [check for check in report["checks"] if check["level"] == "block"]
    cause = block_checks[0]["detail"] if block_checks else "Los controles de esta corrida permiten promover el snapshot candidato."
    if blocked and not block_checks:
        segment = next((row for row in report["segments"] if row["level"] == "block"), None)
        if segment and segment["reason"] == "drift":
            cause = (f'La activación en {group(segment["group"])} varió {delta(segment["delta_pp"])}. '
                     f'La regla admite hasta {decimal(segment["threshold_pp"])} pp de variación.')
        else:
            cause = "Una o más reglas del plan impiden promover el snapshot candidato."
    return (
        f'<article class="scenario" id="view-{key}" aria-labelledby="title-{key}">'
        f'<div class="decision {tone}"><div><p class="label">Decisión de publicación</p><h2 id="title-{key}">{heading}</h2></div>'
        f'<p class="decision-detail">{html(cause)}</p></div>' + _overview(report) +
        '<section><h3>El efecto por plataforma</h3><p class="intro">La tasa cuenta las cuentas elegibles que publicaron su primer informe dentro de los siete días del alta. Debajo de cada porcentaje figuran las cuentas activadas sobre las elegibles.</p>'
        + _evidence(report) + '</section><section><h3>Qué se volvió a ejecutar</h3><p class="intro">Las flechas van desde la fuente o modelo hacia el SQL que depende de él. Un cambio de huella invalida sus descendientes.</p>'
        + _dag(report["engine"], key) + '</section><section><h3>Inspeccionar la corrida</h3>' + _details(report) + '</section></article>'
    )


def _history(incident: dict) -> str:
    entries = []
    attempt = incident.get("blocked_attempt", {})
    plans = incident["scenarios"]
    for entry in incident["history"]:
        rev = entry["revision"]
        action = ACTION.get(entry["action"], entry["action"])
        snapshot = str(entry["snapshot_id"])
        if entry["action"] == "rollback":
            title, note = "Reversión al snapshot anterior", "El catálogo registra una revisión nueva para restaurar la versión anterior."
        elif not entry.get("previous_snapshot"):
            title, note = "Publicación de la base", "Esta versión queda disponible para comparar las dos propuestas."
        elif snapshot == plans["fixed"].get("snapshot_id"):
            title, note = "Publicación de la corrección", "La candidata superó los controles y pasó a ser la versión activa."
        else:
            title, note = action, ""
        entries.append(f'<li><span class="revision">r{html(rev)}</span><div><strong>{html(title)}</strong>'
                       f'<p>{html(note)}</p><small>Snapshot <code>{html(snapshot)}</code></small></div></li>')
        if attempt.get("base_revision") == rev:
            entries.append(f'<li class="denied"><span class="revision" aria-label="Rechazo">×</span><div><strong>Propuesta bloqueada</strong>'
                           f'<p>El intento de promoción dejó activa la revisión r{html(attempt["active_revision_after"])}.</p>'
                           f'<small>Plan <code>{html(attempt["plan_id"])}</code></small></div></li>')
    return '<ol class="history">' + ''.join(entries) + '</ol>' if entries else '<p>El catálogo aún no registra publicaciones.</p>'


def render_case(incident: dict, destination: Path) -> None:
    """Exporta las corridas y el historial recibido. No ejecuta planes ni toca el catálogo."""
    scenarios = incident.get("scenarios") if isinstance(incident, Mapping) else None
    if not isinstance(scenarios, Mapping) or not {"broken", "fixed"} <= scenarios.keys():
        raise ValueError("El caso necesita las corridas broken y fixed.")
    serialized = json.dumps(incident, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    # HTML raw-text elements must never contain a literal </script>, even in JSON strings.
    safe_json = serialized.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    pieces = {
        "BROKEN": _scenario(incident["scenarios"]["broken"], "broken"),
        "FIXED": _scenario(incident["scenarios"]["fixed"], "fixed"),
        "HISTORY": _history(incident),
        "INCIDENT": safe_json,
    }
    document = re.sub(r"@@(BROKEN|FIXED|HISTORY|INCIDENT)@@", lambda m: pieces[m[1]], TEMPLATE.read_text(encoding="utf-8"))
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(document, encoding="utf-8")
