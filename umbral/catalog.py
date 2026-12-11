"""Persistent, transactional release catalog for one DuckDB writer connection."""

from __future__ import annotations

import json
import re
from contextlib import contextmanager

import duckdb


class CatalogError(ValueError):
    """The requested operation would violate the release contract."""


class StalePlan(CatalogError):
    """The active deployment changed after the plan captured its base."""


class BlockedPlan(CatalogError):
    """The candidate failed its promotion gates."""


SCHEMA = """
CREATE SCHEMA IF NOT EXISTS umbral_catalog;
CREATE SCHEMA IF NOT EXISTS published;

CREATE TABLE IF NOT EXISTS umbral_catalog.snapshots (
    snapshot_id VARCHAR PRIMARY KEY,
    manifest_json VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS umbral_catalog.plans (
    plan_id VARCHAR PRIMARY KEY REFERENCES umbral_catalog.snapshots(snapshot_id),
    base_revision BIGINT NOT NULL CHECK (base_revision >= 0),
    base_snapshot VARCHAR REFERENCES umbral_catalog.snapshots(snapshot_id),
    report_json VARCHAR NOT NULL,
    blocked BOOLEAN NOT NULL
);

CREATE TABLE IF NOT EXISTS umbral_catalog.deployments (
    revision BIGINT PRIMARY KEY CHECK (revision > 0),
    snapshot_id VARCHAR NOT NULL REFERENCES umbral_catalog.snapshots(snapshot_id),
    previous_snapshot VARCHAR REFERENCES umbral_catalog.snapshots(snapshot_id),
    action VARCHAR NOT NULL CHECK (action IN ('promote', 'rollback')),
    request_id VARCHAR NOT NULL,
    UNIQUE(action, request_id)
);

CREATE TABLE IF NOT EXISTS umbral_catalog.head (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    revision BIGINT NOT NULL CHECK (revision >= 0),
    snapshot_id VARCHAR REFERENCES umbral_catalog.snapshots(snapshot_id)
);
INSERT INTO umbral_catalog.head
    SELECT 1, 0, NULL WHERE NOT EXISTS (SELECT 1 FROM umbral_catalog.head);
"""

DEPLOYMENT_COLUMNS = "revision, snapshot_id, previous_snapshot, action, request_id"
PHYSICAL_NAME = re.compile(r"um_[a-z0-9_]+\Z")


def encode_object(value, field):
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise CatalogError(f"{field} debe ser un objeto JSON con claves de texto.")
    try:
        return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except (TypeError, ValueError, OverflowError) as exc:
        raise CatalogError(f"{field} contiene valores incompatibles con JSON.") from exc


def check_id(value):
    if not isinstance(value, str) or not value.strip() or value != value.strip() or not value.isprintable():
        raise CatalogError("El identificador debe ser texto imprimible, sin espacios en los extremos.")


def check_revision(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise CatalogError("La revisión debe ser un entero no negativo admitido por BIGINT.")


def quote_identifier(name):
    return '"' + name.replace('"', '""') + '"'


def deployment(row):
    revision, snapshot_id, previous_snapshot, action, request_id = row
    return {
        "revision": revision, "snapshot_id": snapshot_id, "previous_snapshot": previous_snapshot,
        "action": action, "request_id": request_id, "plan_id": snapshot_id,
    }


class Catalog:
    """Share this instance with the builder to commit candidate tables and plan together.

    Staged tables are immutable versions owned by the builder. Writes to catalog
    tables are confined to this class. A connection belongs to one writer at a time.
    """

    def __init__(self, conn: duckdb.DuckDBPyConnection, *, initialize: bool = True):
        """Use initialize=False to inspect an existing catalog on a read-only connection."""
        self.conn = conn
        self._in_transaction = False
        self._rollback_only = False
        if initialize:
            with self.transaction():
                self.conn.execute(SCHEMA)

    @contextmanager
    def transaction(self):
        """Join the enclosing catalog transaction, or open and own a new one."""
        if self._in_transaction:
            try:
                yield
            except BaseException:
                self._rollback_only = True
                raise
            return
        self.conn.execute("BEGIN TRANSACTION")
        self._in_transaction = True
        self._rollback_only = False
        try:
            yield
            if self._rollback_only:
                raise CatalogError("La transacción contiene una operación fallida.")
            self.conn.execute("COMMIT")
        except BaseException:
            try:
                self.conn.execute("ROLLBACK")
            except duckdb.TransactionException:
                # A failed COMMIT may already have ended the transaction.
                pass
            raise
        finally:
            self._in_transaction = False
            self._rollback_only = False

    def head(self) -> dict:
        revision, snapshot_id, encoded = self.conn.execute("""
            SELECT h.revision, h.snapshot_id, s.manifest_json
            FROM umbral_catalog.head AS h
            LEFT JOIN umbral_catalog.snapshots AS s USING (snapshot_id)
            WHERE h.singleton = 1
        """).fetchone()
        return {"revision": revision, "snapshot_id": snapshot_id, "manifest": json.loads(encoded) if encoded else {}}

    def plan(self, plan_id: str) -> dict | None:
        row = self.conn.execute("""
            SELECT p.base_revision, p.base_snapshot, s.manifest_json, p.report_json, p.blocked
            FROM umbral_catalog.plans AS p
            JOIN umbral_catalog.snapshots AS s ON s.snapshot_id = p.plan_id
            WHERE p.plan_id = ?
        """, [plan_id]).fetchone()
        if row is None:
            return None
        base_revision, base_snapshot, manifest, report, blocked = row
        return {
            "plan_id": plan_id, "snapshot_id": plan_id, "base_revision": base_revision,
            "base_snapshot": base_snapshot, "manifest": json.loads(manifest),
            "report": json.loads(report), "blocked": blocked,
        }

    def _check_tables(self, manifest):
        if not manifest or any(not key or not key.isprintable() or key.strip() != key for key in manifest):
            raise CatalogError("El manifiesto necesita al menos un nombre lógico válido y una tabla.")
        if len({key.casefold() for key in manifest}) != len(manifest):
            raise CatalogError("Dos nombres lógicos sólo difieren en mayúsculas y minúsculas.")
        names = set()
        for name in manifest.values():
            if not isinstance(name, str) or not PHYSICAL_NAME.fullmatch(name):
                raise CatalogError(f"Nombre físico inválido: {name!r}. Se esperaba um_... en main.")
            names.add(name)
        relations = self.conn.execute("""
            SELECT table_name, table_type, table_catalog = current_database()
            FROM information_schema.tables
            WHERE table_schema = 'main' AND table_catalog IN (current_database(), 'temp')
        """).fetchall()
        permanent = {name for name, kind, local in relations if local and kind == "BASE TABLE"}
        shadowed = {name for name, _, local in relations if not local}
        missing = names - (permanent - shadowed)
        if missing:
            raise CatalogError("Faltan tablas físicas permanentes sin sombra temporal: " + ", ".join(sorted(missing)))

    def _check_base(self, revision, snapshot):
        check_revision(revision)
        if revision == 0 and snapshot is None:
            return
        row = self.conn.execute(
            "SELECT snapshot_id FROM umbral_catalog.deployments WHERE revision = ?", [revision]
        ).fetchone()
        if not row or row[0] != snapshot:
            raise StalePlan("La revisión y el snapshot de base no corresponden a un despliegue.")

    def stage(self, plan_id, base_revision, base_snapshot, manifest, report, blocked=False) -> dict:
        """Register immutable candidate evidence; this does not move the head."""
        with self.transaction():
            check_id(plan_id)
            self._check_base(base_revision, base_snapshot)
            if type(blocked) is not bool:
                raise CatalogError("blocked debe ser un booleano.")
            manifest_json = encode_object(manifest, "manifest")
            report_json = encode_object(report, "report")
            self._check_tables(manifest)
            existing = self.plan(plan_id)
            if existing:
                same = (existing["base_revision"], existing["base_snapshot"], existing["blocked"]) == (
                    base_revision, base_snapshot, blocked
                )
                if (not same or encode_object(existing["manifest"], "manifest") != manifest_json
                        or encode_object(existing["report"], "report") != report_json):
                    raise CatalogError("El ID del plan ya contiene otra base, evidencia o manifiesto.")
                return existing
            self.conn.execute("INSERT INTO umbral_catalog.snapshots VALUES (?, ?)", [plan_id, manifest_json])
            self.conn.execute(
                "INSERT INTO umbral_catalog.plans VALUES (?, ?, ?, ?, ?)",
                [plan_id, base_revision, base_snapshot, report_json, blocked],
            )
            return self.plan(plan_id)

    def _previous_request(self, action, request_id):
        row = self.conn.execute(
            f"SELECT {DEPLOYMENT_COLUMNS} FROM umbral_catalog.deployments WHERE action = ? AND request_id = ?",
            [action, request_id],
        ).fetchone()
        return deployment(row) if row else None

    def _publish_views(self, previous, current):
        try:
            for removed in sorted(previous.keys() - current.keys()):
                self.conn.execute(f"DROP VIEW IF EXISTS published.{quote_identifier(removed)}")
            for logical, physical in sorted(current.items()):
                if previous.get(logical) == physical:
                    continue
                # An object outside the predecessor manifest may belong to another writer.
                verb = "CREATE OR REPLACE VIEW" if logical in previous else "CREATE VIEW"
                self.conn.execute(
                    f"{verb} published.{quote_identifier(logical)} AS "
                    f"SELECT * FROM main.{quote_identifier(physical)}"
                )
        except duckdb.Error as exc:
            raise CatalogError(f"No se pudieron publicar las vistas del snapshot. {exc}") from exc

    def _advance(self, base_revision, base_snapshot, snapshot_id, action, request_id):
        revision = base_revision + 1
        row = self.conn.execute("""
            UPDATE umbral_catalog.head SET revision = ?, snapshot_id = ?
            WHERE singleton = 1 AND revision = ? AND snapshot_id IS NOT DISTINCT FROM ?
            RETURNING revision
        """, [revision, snapshot_id, base_revision, base_snapshot]).fetchone()
        if row is None:
            raise StalePlan("La revisión activa cambió desde la planificación.")
        previous = self.plan(base_snapshot)["manifest"] if base_snapshot else {}
        self._publish_views(previous, self.plan(snapshot_id)["manifest"])
        values = (revision, snapshot_id, base_snapshot, action, request_id)
        self.conn.execute(
            f"INSERT INTO umbral_catalog.deployments ({DEPLOYMENT_COLUMNS}) VALUES (?, ?, ?, ?, ?)", values
        )
        return deployment(values)

    def promote(self, plan_id: str) -> dict:
        """Retry by plan ID returns the original deployment, even after a rollback."""
        with self.transaction():
            previous = self._previous_request("promote", plan_id)
            if previous:
                return previous
            plan = self.plan(plan_id)
            if plan is None:
                raise CatalogError(f"Plan inexistente: {plan_id!r}.")
            if plan["blocked"]:
                raise BlockedPlan("Los controles de calidad bloquearon la promoción.")
            self._check_tables(plan["manifest"])
            return self._advance(plan["base_revision"], plan["base_snapshot"], plan_id, "promote", plan_id)

    def rollback(self, expected_revision: int, request_id: str) -> dict:
        """Undo the specified head revision by appending a deployment to its predecessor."""
        with self.transaction():
            check_id(request_id)
            check_revision(expected_revision)
            previous = self._previous_request("rollback", request_id)
            if previous:
                if previous["revision"] != expected_revision + 1:
                    raise CatalogError("El ID de reversión ya se usó para otra revisión.")
                return previous
            head = self.head()
            if head["revision"] != expected_revision:
                raise StalePlan("La revisión activa cambió antes de la reversión.")
            row = self.conn.execute(
                "SELECT previous_snapshot FROM umbral_catalog.deployments WHERE revision = ?", [expected_revision]
            ).fetchone()
            if not row or row[0] is None:
                raise CatalogError("Aún no hay un snapshot anterior al que volver.")
            target = row[0]
            self._check_tables(self.plan(target)["manifest"])
            return self._advance(expected_revision, head["snapshot_id"], target, "rollback", request_id)

    def history(self) -> list[dict]:
        rows = self.conn.execute(
            f"SELECT {DEPLOYMENT_COLUMNS} FROM umbral_catalog.deployments ORDER BY revision"
        ).fetchall()
        return [deployment(row) for row in rows]
