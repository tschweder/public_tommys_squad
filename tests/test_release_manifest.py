"""tests/test_release_manifest.py — the release manifest and its pre-flight.

Nothing in the deployment knew which revision it was running: `docker compose up -d`
starts whatever the images on disk are, and a service that meets a schema it does not
expect fails at its first write — honest, and too late to be a release.

A **release manifest** names the git revision, every service's image digest, the
schema version the code expects and one configuration hash. A **pre-flight** refuses a
manifest that disagrees with the database's schema version, with the code's own, with
the configuration resolved now, or with the images present — and it names each
disagreement rather than the first.

Four properties hold this file together:

- **Append-only.** A release row is evidence; "which bytes ran on the 4th" must stay
  answerable. The owner inserts, the panel reads, and nothing updates or deletes.
- **The pre-flight is a pure function of facts the caller hands it.** It touches no
  database, no Docker daemon and no network, so every refusal is a case of its own.
- **Each refusal is driven on its own** rather than one combined failure, so a branch
  that stops firing is a red test and not a silently covered one.
- **No value is a literal here.** The compose file and the config module are the only
  sources: the module is handed the services and the digests, never a copy.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from agentctl import config, db, debuglog  # noqa: E402
from agentctl import release  # noqa: E402

MIGRATION = REPO / "agentctl" / "migrations" / "0036_release_manifests.sql"
COMPOSE = REPO / "docker-compose.yml"


# --- the facts a manifest is made of ------------------------------------------------


@pytest.fixture
def compose_services():
    """Every service the compose file declares, with the image it runs.

    Named `app-deps` and `browser` are the gate's own and are not released; every
    other service is one the deployment starts.
    """
    data = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    # A service that declares `build:` and no `image:` is built from this tree and
    # names no digest; it is not this fixture's business.
    return {name: service["image"] for name, service in data["services"].items()
            if name not in release.NOT_RELEASED and "image" in service}


def a_manifest(**overrides) -> dict:
    """One complete manifest, as the release composes it."""
    manifest = {
        "revision": "a" * 40,
        "schema_version": db.EXPECTED_SCHEMA_VERSION,
        "config_sha256": "b" * 64,
        "images": {"panel": "sha256:" + "c" * 64},
    }
    manifest.update(overrides)
    return manifest


# --- 1. the manifest itself ------------------------------------------------------


def test_a_manifest_names_the_revision_every_digest_the_schema_and_one_config_hash():
    """The four facts, and nothing else: a manifest that could carry a fifth would
    let a release be described by something no pre-flight checks."""
    manifest = release.manifest(
        revision="d" * 40, images={"panel": "sha256:" + "e" * 64},
        schema=db.EXPECTED_SCHEMA_VERSION, config_sha="f" * 64)

    assert set(manifest) == {"revision", "schema_version", "config_sha256", "images"}
    assert manifest["revision"] == "d" * 40
    assert manifest["images"] == {"panel": "sha256:" + "e" * 64}
    assert manifest["schema_version"] == db.EXPECTED_SCHEMA_VERSION
    assert manifest["config_sha256"] == "f" * 64


def test_a_revision_that_is_not_a_commit_hash_is_refused_by_name():
    with pytest.raises(release.ReleaseError) as excinfo:
        release.manifest(revision="main", images={}, schema=36, config_sha="a" * 64)
    assert "revision" in str(excinfo.value)


def test_a_digest_that_is_not_a_sha256_is_refused_by_name():
    with pytest.raises(release.ReleaseError) as excinfo:
        release.manifest(revision="a" * 40, images={"panel": "tomsquad-app:latest"},
                         schema=36, config_sha="a" * 64)
    assert "panel" in str(excinfo.value)


def test_the_config_hash_is_computed_from_the_configuration_and_not_typed():
    """The same knob values give the same hash, a different one gives a different
    hash, and the hash is a sha256 of a canonical form — so the pre-flight can tell
    "this release was built against another configuration" from "it was built against
    this one"."""
    one = release.config_sha256({"POSTGRES_DB": "tomsquad", "WORKER_MODEL": "m"})
    again = release.config_sha256({"WORKER_MODEL": "m", "POSTGRES_DB": "tomsquad"})
    other = release.config_sha256({"POSTGRES_DB": "another", "WORKER_MODEL": "m"})

    assert one == again, "key order must not change the hash"
    assert one != other
    assert re.fullmatch(r"[0-9a-f]{64}", one)


# --- 2. the pre-flight: one refusal per fact, each named ---------------------------
#
# Every case hands the pre-flight a manifest that disagrees in exactly one place and
# asserts the refusal names that fact. `preflight` returns the list of refusals; []
# means the release may proceed.


def test_a_manifest_the_database_and_the_code_all_agree_with_is_allowed():
    manifest = a_manifest()
    refusals = release.preflight(
        manifest, schema=manifest["schema_version"],
        config_sha=manifest["config_sha256"],
        images={"panel": manifest["images"]["panel"]},
        present={"sha256:" + "c" * 64})

    assert refusals == []


def test_a_manifest_whose_schema_is_not_the_databases_is_refused_naming_the_schema():
    manifest = a_manifest(schema_version=99)
    refusals = release.preflight(
        manifest, schema=manifest["schema_version"] + 1,
        config_sha=manifest["config_sha256"], images=manifest["images"],
        present=set(manifest["images"].values()))

    assert refusals, "a schema disagreement must refuse"
    assert any("schema" in refusal for refusal in refusals), refusals


def test_a_database_whose_schema_is_not_the_codes_is_refused_naming_both():
    """The manifest can agree with the database and both disagree with the code: the
    code is about to run against a schema it does not expect, which is the failure
    otherwise caught at the first write and this catches before the release."""
    manifest = a_manifest(schema_version=release.EXPECTED)
    refusals = release.preflight(
        manifest, schema=release.EXPECTED, config_sha=manifest["config_sha256"],
        images=manifest["images"], present=set(manifest["images"].values()),
        code_schema=release.EXPECTED + 1)

    assert refusals
    assert any("schema" in refusal for refusal in refusals), refusals


def test_a_config_hash_that_is_not_the_configurations_is_refused_naming_it():
    manifest = a_manifest(config_sha256="1" * 64)
    refusals = release.preflight(
        manifest, schema=manifest["schema_version"], config_sha="2" * 64,
        images=manifest["images"], present=set(manifest["images"].values()))

    assert refusals
    assert any("config" in refusal for refusal in refusals), refusals


def test_a_service_with_no_digest_in_the_manifest_is_refused_by_name():
    """A service the deployment starts that the manifest does not name is a service
    whose bytes the release cannot answer for."""
    refusals = release.preflight(
        a_manifest(images={"panel": "sha256:" + "c" * 64}),
        schema=db.EXPECTED_SCHEMA_VERSION, config_sha="b" * 64,
        images={"panel": "sha256:" + "c" * 64, "builder": "sha256:" + "c" * 64},
        present={"sha256:" + "c" * 64}, services={"panel", "builder"})

    assert refusals
    assert any("builder" in refusal for refusal in refusals), refusals


def test_a_digest_that_is_not_present_locally_is_refused_naming_the_service():
    refusals = release.preflight(
        a_manifest(), schema=db.EXPECTED_SCHEMA_VERSION, config_sha="b" * 64,
        images={"panel": "sha256:" + "c" * 64},
        present={"sha256:" + "d" * 64}, services={"panel"})

    assert refusals
    assert any("panel" in refusal for refusal in refusals), refusals


def test_every_disagreement_is_named_at_once_and_not_only_the_first():
    """One refusal that names one fact sends the operator round the loop once per
    fact; the plan tools' one-refusal convention is the same rule."""
    manifest = a_manifest(schema_version=1, config_sha256="1" * 64,
                          images={"panel": "sha256:" + "c" * 64})
    refusals = release.preflight(
        manifest, schema=2, config_sha="2" * 64,
        images={"panel": "sha256:" + "c" * 64, "builder": "sha256:" + "c" * 64},
        present={"sha256:" + "c" * 64}, services={"panel", "builder"})

    assert len(refusals) >= 3, refusals


def test_a_rollback_may_restore_a_manifest_behind_the_database():
    """Migrations apply forward, so a target behind the database is the
    normal case and the only rollback that can exist. The forward mode refuses it;
    the backward mode accepts it and still checks every other fact."""
    manifest = a_manifest(schema_version=db.EXPECTED_SCHEMA_VERSION - 3)
    facts = dict(config_sha=manifest["config_sha256"],
                 images=manifest["images"], present=set(manifest["images"].values()),
                 services=set(manifest["images"]))

    assert release.preflight(manifest, schema=db.EXPECTED_SCHEMA_VERSION, **facts), \
        "a forward release must refuse a manifest behind the database"
    assert release.preflight(manifest, schema=db.EXPECTED_SCHEMA_VERSION,
                             mode=release.BACKWARD, **facts) == []


def test_a_rollback_refuses_a_manifest_ahead_of_the_database():
    """A manifest from a deployment this one has not caught up with names images
    that expect a schema no server here has."""
    manifest = a_manifest(schema_version=db.EXPECTED_SCHEMA_VERSION + 1)
    refusals = release.preflight(
        manifest, schema=db.EXPECTED_SCHEMA_VERSION, mode=release.BACKWARD,
        config_sha=manifest["config_sha256"], images=manifest["images"],
        present=set(manifest["images"].values()), services=set(manifest["images"]))

    assert refusals and any("schema" in refusal for refusal in refusals), refusals


def test_a_rollback_still_checks_the_configuration_and_the_images():
    """The backward mode changes one question, not the pre-flight: a rollback to a
    revision built under a configuration this deployment no longer has is refused,
    and so is one whose digests are not held."""
    manifest = a_manifest(schema_version=db.EXPECTED_SCHEMA_VERSION - 1)
    wrong_config = release.preflight(
        manifest, schema=db.EXPECTED_SCHEMA_VERSION, mode=release.BACKWARD,
        config_sha="9" * 64, images=manifest["images"],
        present=set(manifest["images"].values()), services=set(manifest["images"]))
    missing_image = release.preflight(
        manifest, schema=db.EXPECTED_SCHEMA_VERSION, mode=release.BACKWARD,
        config_sha=manifest["config_sha256"], images=manifest["images"],
        present=set(), services=set(manifest["images"]))

    assert wrong_config and any("config" in r for r in wrong_config), wrong_config
    assert missing_image and any("images" in r for r in missing_image), missing_image


def test_a_mode_that_is_not_one_of_the_two_is_refused_by_name():
    with pytest.raises(release.ReleaseError) as excinfo:
        release.preflight(a_manifest(), schema=db.EXPECTED_SCHEMA_VERSION,
                          config_sha="b" * 64, images={}, present=set(), mode="sideways")
    assert "sideways" in str(excinfo.value)


# --- 3. the store: append-only -----------------------------------------------------


def test_the_migration_declares_the_table_its_index_and_its_grants():
    assert MIGRATION.is_file(), f"{MIGRATION.name} does not exist yet"
    text = MIGRATION.read_text(encoding="utf-8")
    body = "\n".join(line for line in text.splitlines()
                     if not line.strip().startswith("--"))

    assert "CREATE TABLE release_manifests" in body
    assert "CREATE INDEX" in body
    for column in ("revision", "schema_version", "config_sha256", "images",
                   "created_by", "created_at"):
        assert column in body, column
    # Append-only: the owner inserts, the panel reads, and nothing else is granted.
    assert re.search(r"GRANT SELECT ON release_manifests TO tomsquad_panel", body)
    assert "UPDATE" not in body and "DELETE" not in body, body


def test_the_migration_is_recorded_and_the_version_matches_it():
    """The constant is raised with each migration's own file.

    ``0037_release_rollbacks.sql`` follows this store's file, whose table
    it names twice — the pin here is that this store's migration is on disk, and the
    version the code requires is the current one.
    """
    assert MIGRATION.name in [path.name for path in db.migration_files()]
    assert db.EXPECTED_SCHEMA_VERSION == 52


def test_the_component_is_registered():
    assert release.COMPONENT in debuglog.COMPONENTS


# --- 4. the services a manifest covers --------------------------------------------


def test_every_released_service_is_one_the_compose_file_declares(compose_services):
    """`services=` defaults to the compose file's own services, so a service added to
    the stack is covered by the next release without a second list to keep."""
    covered = set(release.services())
    assert covered == set(compose_services) - set(release.NOT_RELEASED), covered
    assert "panel" in covered and "builder" in covered


# --- 5. the store, against a real database ------------------------------------------
#
# The migration's grants are proven as grants: the panel reads and cannot write, and
# the row the owner inserted is the one that is read back. The tests skip without a
# database, as every database case in this suite does.


@pytest.fixture
def stored(conn):
    """One manifest recorded by the owner, and its id."""
    return release.record(conn, a_manifest(), actor="operator")


def test_the_owner_records_a_manifest_and_reads_it_back_unchanged(conn, stored):
    read = release.read(conn, stored)[0]

    assert read["revision"] == "a" * 40
    assert read["schema_version"] == db.EXPECTED_SCHEMA_VERSION
    assert read["config_sha256"] == "b" * 64
    assert read["images"] == {"panel": "sha256:" + "c" * 64}
    assert read["created_by"] == "operator"


def test_the_panel_role_may_read_a_manifest(conn, stored):
    conn.rollback()
    conn.execute("SET ROLE tomsquad_panel")
    try:
        row = conn.execute(
            "SELECT revision FROM release_manifests WHERE id = %s", (stored,)
        ).fetchone()
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.commit()

    assert row is not None and row[0] == "a" * 40


@pytest.mark.parametrize("statement", [
    "INSERT INTO release_manifests"
    " (revision, schema_version, config_sha256, images, created_by)"
    " VALUES (repeat('a', 40), 36, repeat('b', 64), '{\"panel\": \"x\"}', 'panel')",
    "UPDATE release_manifests SET created_by = 'panel'",
    "DELETE FROM release_manifests",
])
def test_the_panel_role_may_not_write_the_store(conn, stored, statement):
    """Append-only is a grant, not a convention: the panel reads the
    deployment's manifest and never writes one."""
    import psycopg

    conn.rollback()
    conn.execute("SET ROLE tomsquad_panel")
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(statement)
    finally:
        conn.rollback()
        conn.execute("RESET ROLE")
        conn.commit()


def test_a_manifest_the_database_would_refuse_is_refused_by_the_store(conn):
    """The module validates first and the migration's constraints are the second
    lock: a revision that is not a commit hash cannot reach the table either way."""
    with pytest.raises(release.ReleaseError):
        release.record(conn, dict(a_manifest(), revision="main"), actor="operator")
