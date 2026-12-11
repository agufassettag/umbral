"""Planificador de versiones SQL reproducibles sobre una conexión local a DuckDB."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from difflib import unified_diff
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from .audit import compare
from .catalog import Catalog


class EngineError(ValueError):
    """El candidato no puede construirse desde las entradas declaradas."""


FORMAT_VERSION = "umbral-snapshot-v1"
PLAN_FORMAT_VERSION = "umbral-plan-v2"
NAME = re.compile(r"[a-z][a-z0-9_]*\Z")
SPECIAL = re.compile(r"""--|/\*|'|"|\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$|\{\{|\}\}""")
BLOCK = re.compile(r"/\*|\*/")
REF = re.compile(r"""\{\{\s*ref\(\s*(['"])([a-z][a-z0-9_]*)\1\s*\)\s*\}\}""")


def digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def skip_block_comment(sql: str, position: int) -> int:
    depth = 1
    for token in BLOCK.finditer(sql, position):
        depth += 1 if token.group() == "/*" else -1
        if depth == 0:
            return token.end()
    raise EngineError("Comentario de bloque sin cerrar.")


def references(sql: str) -> tuple[tuple[int, int, str], ...]:
    """Reconoce ref sólo en código, respetando literales e identificadores SQL."""
    result = []
    pos = 0
    while match := SPECIAL.search(sql, pos):
        token = match.group()
        pos = match.end()
        if token == "--":
            end = sql.find("\n", pos)
            pos = len(sql) if end < 0 else end + 1
        elif token == "/*":
            pos = skip_block_comment(sql, pos)
        elif token in ("{{", "}}"):
            ref = REF.match(sql, match.start())
            if not ref:
                raise EngineError("Plantilla inválida. Se esperaba {{ ref('nombre') }}.")
            result.append((ref.start(), ref.end(), ref.group(2)))
            pos = ref.end()
        else:
            # SQL duplica las comillas para escaparlas dentro de un literal.
            while True:
                end = sql.find(token, pos)
                if end < 0:
                    raise EngineError("Literal o identificador entre comillas sin cerrar.")
                pos = end + len(token)
                if token not in ("'", '"') or not sql.startswith(token, pos):
                    break
                pos += 1
    return tuple(result)


@dataclass(frozen=True)
class Model:
    sql: str
    refs: tuple[tuple[int, int, str], ...]

    @property
    def parents(self) -> list[str]:
        return sorted({name for _, _, name in self.refs})

    def render(self, manifest: dict[str, str]) -> str:
        pieces, end = [], 0
        for start, stop, name in self.refs:
            pieces.extend((self.sql[end:start], '"' + manifest[name] + '"'))
            end = stop
        return "".join(pieces) + self.sql[end:]


def load_models(directory: Path, overlay: Path | None) -> dict[str, Model]:
    paths = {}
    for is_override, folder in ((False, directory), (True, overlay)):
        if folder is None:
            continue
        if not folder.is_dir():
            raise EngineError(f"No existe el directorio de modelos: {folder}")
        for path in sorted(folder.glob("*.sql")):
            name = path.stem
            if not NAME.fullmatch(name):
                raise EngineError(f"Nombre lógico inválido: {name!r}.")
            if is_override and name not in paths:
                raise EngineError(f"El escenario sustituye un modelo inexistente: {name}.")
            paths[name] = path
    if not paths:
        raise EngineError("El directorio de modelos no contiene archivos SQL.")
    result = {}
    for name, path in paths.items():
        try:
            sql = path.read_text(encoding="utf-8-sig")
            result[name] = Model(sql, references(sql))
        except (EngineError, UnicodeError, OSError) as exc:
            raise EngineError(f"Modelo {name}: {exc}") from exc
    return result


def order_models(models: dict[str, Model], sources: Mapping) -> list[str]:
    if any(not isinstance(name, str) or not NAME.fullmatch(name) for name in sources):
        raise EngineError("Los nombres de fuentes deben usar minúsculas, números o guiones bajos.")
    if models.keys() & sources.keys():
        raise EngineError("Una fuente y un modelo comparten el mismo nombre.")
    graph = TopologicalSorter()
    for name, model in sorted(models.items()):
        unknown = set(model.parents) - models.keys() - sources.keys()
        if unknown:
            raise EngineError(f"Referencia desconocida en {name}: {', '.join(sorted(unknown))}.")
        graph.add(name, *(parent for parent in model.parents if parent in models))
    try:
        return list(graph.static_order())
    except CycleError as exc:
        raise EngineError("Ciclo de modelos: " + " → ".join(exc.args[1])) from exc


def capture_sources(sources: Mapping[str, Path | str], directory: Path):
    """La huella y la lectura de DuckDB comparten exactamente la misma copia."""
    metadata = {}
    for name, path in sorted(sources.items()):
        copy = directory / (name + ".csv")
        with Path(path).open("rb") as source, copy.open("wb") as output:
            shutil.copyfileobj(source, output)
        with copy.open("rb") as captured:
            checksum = hashlib.file_digest(captured, "sha256").hexdigest()
        fingerprint = digest([FORMAT_VERSION, duckdb.__version__, "csv", name, checksum])
        metadata[name] = {"content_sha256": checksum, "fingerprint": fingerprint}
    return metadata


def versions(models, source_info, order):
    fingerprints = {name: item["fingerprint"] for name, item in source_info.items()}
    model_info = {}
    for name in order:
        model = models[name]
        sql_hash = hashlib.sha256(model.sql.encode("utf-8")).hexdigest()
        parents = {parent: fingerprints[parent] for parent in model.parents}
        fingerprint = digest([FORMAT_VERSION, duckdb.__version__, "sql", name, sql_hash, parents])
        fingerprints[name] = fingerprint
        model_info[name] = {
            "sql": model.sql, "sql_hash": sql_hash, "parents": model.parents, "fingerprint": fingerprint,
        }
    return fingerprints, model_info


def classify(item: dict, previous: dict | None, direct_field: str) -> str:
    if previous is None:
        return "new"
    if item[direct_field] != previous[direct_field]:
        return "direct"
    return "unchanged" if item["fingerprint"] == previous["fingerprint"] else "downstream"


def sql_diff(name: str, previous: str, candidate: str) -> str:
    lines = unified_diff(
        previous.splitlines(keepends=True), candidate.splitlines(keepends=True),
        fromfile=f"activo/{name}.sql", tofile=f"candidato/{name}.sql",
    )
    result = []
    for line in lines:
        result.append(line.removesuffix("\n"))
        if not line.endswith("\n"):
            result.append(r"\ No newline at end of file")
    return "\n".join(result)


def walk_sql_nodes(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_sql_nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_sql_nodes(child)


class Engine:
    def __init__(self, conn: duckdb.DuckDBPyConnection):
        self.conn = conn
        self.conn.execute("SET TimeZone = 'UTC'")
        self.catalog = Catalog(conn)
        self.unstable = {row[0] for row in conn.execute("""
            SELECT DISTINCT function_name FROM duckdb_functions()
            WHERE stability IN ('VOLATILE', 'CONSISTENT_WITHIN_QUERY')
        """).fetchall()}

    def _check_select(self, sql: str, allowed: set[str]) -> None:
        statements = self.conn.extract_statements(sql)
        if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
            raise EngineError("Cada modelo debe contener una única consulta SELECT.")
        ast = json.loads(self.conn.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()[0])
        if ast["error"]:
            raise EngineError(ast.get("error_message", "Consulta SQL no admitida."))
        for node in walk_sql_nodes(ast["statements"]):
            if node.get("type") == "TABLE_FUNCTION" or node.get("sample") is not None:
                raise EngineError("Usá fuentes declaradas con ref; las funciones de tabla y el muestreo no son reproducibles aquí.")
            if node.get("function_name", "").lower() in self.unstable:
                raise EngineError("Función no determinista: " + node["function_name"])
            columns = node.get("column_names", [])
            if len(columns) == 1 and columns[0].lower() in {
                "current_timestamp", "current_date", "current_time", "localtimestamp", "localtime",
                "current_user", "session_user", "current_catalog", "current_schema",
            }:
                raise EngineError("La consulta depende del contexto de ejecución: " + columns[0])
        unexpected = self.conn.get_table_names(sql) - allowed
        if unexpected:
            raise EngineError("Usá ref para declarar las tablas: " + ", ".join(sorted(unexpected)))

    def plan(self, models_dir: Path | str, sources: Mapping[str, Path | str], *,
             scenario: str = "custom", overlay: Path | str | None = None) -> dict:
        """Materializa y audita un candidato. La publicación es una operación explícita."""
        models = load_models(Path(models_dir), Path(overlay) if overlay is not None else None)
        order = order_models(models, sources)
        try:
            with TemporaryDirectory(prefix="umbral-input-") as tmp:
                staged = Path(tmp)
                source_info = capture_sources(sources, staged)
                fingerprints, model_info = versions(models, source_info, order)
                with self.catalog.transaction():
                    return self._build(models, order, scenario, staged, source_info, model_info, fingerprints)
        except (OSError, duckdb.Error) as exc:
            raise EngineError(f"No se pudo construir el candidato: {exc}") from exc

    def _build(self, models, order, scenario, staged, source_info, model_info, fingerprints):
        head = self.catalog.head()
        policy_source = Path(__file__).with_name("audit.py").read_text(encoding="utf-8-sig")
        policy = hashlib.sha256(policy_source.encode("utf-8")).hexdigest()
        plan_key = [PLAN_FORMAT_VERSION, head["revision"], head["snapshot_id"], scenario, fingerprints, policy]
        plan_id = "plan_" + digest(plan_key)[:24]
        existing = self.catalog.plan(plan_id)
        if existing is not None:
            return existing

        previous = self.catalog.plan(head["snapshot_id"]) if head["snapshot_id"] else None
        old_engine = previous["report"].get("engine", {}) if previous else {}
        manifest = {name: "um_" + fingerprint for name, fingerprint in fingerprints.items()}
        tables = {r[0] for r in self.conn.execute("""
            SELECT table_name FROM information_schema.tables WHERE table_catalog = current_database()
            AND table_schema = 'main' AND table_type = 'BASE TABLE'
        """).fetchall()}
        for name, item in source_info.items():
            physical = manifest[name]
            item["change"] = classify(item, old_engine.get("sources", {}).get(name), "content_sha256")
            item["materialization"] = "reused" if physical in tables else "built"
            if physical not in tables:
                self.conn.execute(f'CREATE TABLE "{physical}" AS SELECT * FROM read_csv_auto(?, header=true, sample_size=-1)',
                                  [str(staged / (name + ".csv"))])
        for name in order:
            item = model_info[name]
            physical = manifest[name]
            old_model = old_engine.get("models", {}).get(name)
            item["change"] = classify(item, old_model, "sql_hash")
            item["sql_diff"] = sql_diff(name, old_model["sql"], item["sql"]) if item["change"] == "direct" else ""
            item["materialization"] = "reused" if physical in tables else "built"
            if physical not in tables:
                sql = models[name].render(manifest)
                try:
                    self._check_select(sql, {manifest[p] for p in item["parents"]})
                    self.conn.execute(f'CREATE TABLE "{physical}" AS ' + sql)
                except (duckdb.Error, EngineError) as exc:
                    raise EngineError(f"Modelo {name}: {exc}") from exc

        report = compare(self.conn, head["manifest"], manifest)
        report["engine"] = {
            "scenario": scenario, "sources": source_info, "models": model_info, "order": order,
            "fingerprints": fingerprints, "policy_hash": policy, "plan_format": PLAN_FORMAT_VERSION,
            "built": [name for name in order if model_info[name]["materialization"] == "built"],
            "reused": [name for name in order if model_info[name]["materialization"] == "reused"],
        }
        return self.catalog.stage(plan_id, head["revision"], head["snapshot_id"],
                                  manifest, report, blocked=report["blocked"])
