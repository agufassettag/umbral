"""CLI de revisión de modelos SQL y generación del caso de portfolio."""

import argparse
import json
import sys
from pathlib import Path

import duckdb

from .catalog import BlockedPlan, Catalog, CatalogError
from .engine import Engine, EngineError
from .presentation import render_case


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = Path(".runtime") / "umbral.duckdb"


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Umbral · Revisión de cambios SQL")
    sub = parser.add_subparsers(dest="command", required=True)
    demo = sub.add_parser("demo", help="reproducir el incidente en memoria y guardar el caso HTML")
    demo.add_argument("--output", type=Path, default=Path("web/caso.html"))
    commands = {
        "init": "validar y publicar la primera versión",
        "plan": "materializar y auditar un candidato sin publicarlo",
        "report": "consultar toda la evidencia de un plan en JSON",
        "promote": "publicar un candidato aprobado sobre su revisión de origen",
        "rollback": "revertir la revisión indicada y registrar una revisión nueva",
        "status": "consultar la revisión activa y el historial",
        "metrics": "leer la activación por plataforma desde las vistas publicadas",
    }
    for name, help_text in commands.items():
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("--db", type=Path, default=DEFAULT_DB, help="archivo de DuckDB")
        if name in {"init", "plan"}:
            cmd.add_argument("--models", type=Path, default=ROOT / "models")
            cmd.add_argument("--data", type=Path, default=ROOT / "data")
        if name == "plan":
            options = cmd.add_mutually_exclusive_group()
            options.add_argument("--scenario", choices=["base", "broken", "fixed"], default="base")
            options.add_argument("--overlay", type=Path, help="carpeta de reemplazos SQL por nombre")
        if name in {"report", "promote"}:
            cmd.add_argument("plan_id")
        if name == "rollback":
            cmd.add_argument("--expected-revision", type=int, required=True)
            cmd.add_argument("--request-id", required=True, help="identificador único de esta reversión")
    return parser.parse_args(argv)


def make_plan(engine, models, data, scenario, overlay=None):
    if scenario in {"broken", "fixed"}:
        overlay = ROOT / "scenarios" / scenario
    sources = {name: data / f"{name}.csv" for name in ("accounts", "events")}
    return engine.plan(models, sources, scenario=scenario, overlay=overlay)


def make_incident():
    with duckdb.connect(":memory:") as conn:
        engine = Engine(conn)
        catalog = engine.catalog
        baseline = make_plan(engine, ROOT / "models", ROOT / "data", "base")
        catalog.promote(baseline["plan_id"])
        active = catalog.head()
        broken = make_plan(engine, ROOT / "models", ROOT / "data", "broken")
        try:
            catalog.promote(broken["plan_id"])
        except BlockedPlan as exc:
            blocked_attempt = {
                "plan_id": broken["plan_id"],
                "base_revision": broken["base_revision"],
                "active_revision_after": catalog.head()["revision"],
                "reason": str(exc),
            }
        else:
            raise ValueError("El incidente de ejemplo dejó de reproducir la regresión esperada.")
        if catalog.head() != active:
            raise ValueError("La promoción rechazada alteró el dataset publicado.")
        fixed = make_plan(engine, ROOT / "models", ROOT / "data", "fixed")
        release = catalog.promote(fixed["plan_id"])
        catalog.rollback(release["revision"], "ensayo-reversion")
        if catalog.head()["manifest"] != active["manifest"]:
            raise ValueError("La reversión no restauró el manifiesto inicial.")
        return {
            "source": "Datos sintéticos reproducibles",
            "scenarios": {"broken": broken, "fixed": fixed},
            "blocked_attempt": blocked_attempt,
            "history": catalog.history(),
        }


def execute(args):
    if args.command == "demo":
        incident = make_incident()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        render_case(incident, args.output)
        return {"case": str(args.output.resolve()), "revisions": len(incident["history"])}, 0

    if args.command == "init":
        args.db.parent.mkdir(parents=True, exist_ok=True)
    elif not args.db.is_file():
        raise ValueError("No se encontró la base. Ejecutá init con la misma ruta --db.")
    read_only = args.command in {"status", "report", "metrics"}
    with duckdb.connect(str(args.db), read_only=read_only) as conn:
        if args.command == "metrics":
            result = conn.execute("SELECT * FROM published.activation_by_segment ORDER BY platform")
            columns = [column[0] for column in result.description]
            return [dict(zip(columns, row, strict=True)) for row in result.fetchall()], 0
        if args.command in {"init", "plan"}:
            engine = Engine(conn)
            catalog = engine.catalog
        else:
            catalog = Catalog(conn, initialize=False)
        if args.command == "init":
            if catalog.head()["revision"] == 0:
                base = make_plan(engine, args.models, args.data, "base")
                catalog.promote(base["plan_id"])
            return catalog.head(), 0
        if args.command == "plan":
            if catalog.head()["revision"] == 0:
                raise ValueError("Publicá una versión inicial con init antes de comparar.")
            scenario = "custom" if args.overlay else args.scenario
            plan = make_plan(engine, args.models, args.data, scenario, args.overlay)
            report = plan["report"]
            return {
                "plan_id": plan["plan_id"], "base_revision": plan["base_revision"],
                "verdict": report["verdict"], "blocked": plan["blocked"],
                "built": report["engine"]["built"], "reused": report["engine"]["reused"],
            }, 3 if plan["blocked"] else 0
        if args.command == "promote":
            return catalog.promote(args.plan_id), 0
        if args.command == "rollback":
            return catalog.rollback(args.expected_revision, args.request_id), 0
        if args.command == "report":
            plan = catalog.plan(args.plan_id)
            if plan is None:
                raise ValueError("El catálogo no contiene ese plan.")
            return plan, 0
        return {"head": catalog.head(), "history": catalog.history()}, 0


def main(argv=None):
    args = parse_args(argv)
    try:
        payload, code = execute(args)
    except BlockedPlan as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except (CatalogError, EngineError, duckdb.Error, OSError, ValueError) as exc:
        print(f"Umbral · {exc}", file=sys.stderr)
        return 2
    print(json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
