import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url

from careeros_resume.adapters.postgresql.migrations.runner import (
    BASE,
    SqlMigrations,
    documents,
    ledger,
    versions,
)
from careeros_resume.adapters.postgresql.store import SqlVersions
from careeros_resume.application.versions import Actor, NotFound, RegistrationConflict, StartResume
from careeros_resume.domain.version import Artifact, Registration, ResumeExportCursor


@pytest.fixture(params=["sqlite", "postgresql"])
def engine(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Engine]:
    url = f"sqlite:///{(tmp_path / 'resume.sqlite').as_posix()}"
    if request.param == "postgresql":
        postgres = os.environ.get("TEST_RESUME_DATABASE_URL")
        if postgres is None:
            pytest.skip("isolated PostgreSQL CI database not configured")
        assert make_url(postgres).database == "careeros_resume_test"
        url = postgres
    database = create_engine(url)
    try:
        yield database
    finally:
        SqlMigrations(database).downgrade()
        database.dispose()


def test_migration_applies_verifies_and_rolls_back(engine: Engine) -> None:
    runner = SqlMigrations(engine)
    assert not runner.verify()
    StartResume(runner).execute()
    StartResume(runner).execute()
    assert runner.verify()
    runner.downgrade()
    assert not runner.verify()


def test_approval_migration_preserves_registered_versions(engine: Engine) -> None:
    with engine.begin() as connection:
        ledger.create(connection)
        documents.create(connection)
        versions.create(connection)
        connection.execute(ledger.insert().values(revision=BASE))
    store = SqlVersions(engine)
    actor = Actor(account_id=UUID(int=1), tenant_id=UUID(int=2))
    resume = UUID(int=3)
    request = Registration(
        profile_snapshot_id=UUID(int=4),
        artifacts=(Artifact(format="pdf", object_key=UUID(int=5), sha256="a" * 64, byte_size=10),),
    )
    original, _ = store.register(actor, resume, UUID(int=6), request)
    StartResume(SqlMigrations(engine)).execute()
    assert store.get(actor, resume, 1) == original
    assert store.approval(actor, resume, 1) is None


def test_export_versions_pages_by_resume_and_version_with_owned_approvals(engine: Engine) -> None:
    StartResume(SqlMigrations(engine)).execute()
    store = SqlVersions(engine)
    owner = Actor(account_id=UUID(int=1), tenant_id=UUID(int=2))
    outsiders = (
        owner.model_copy(update={"account_id": UUID(int=3)}),
        owner.model_copy(update={"tenant_id": UUID(int=4)}),
    )
    first_resume, second_resume = UUID(int=5), UUID(int=6)
    registration = Registration(
        profile_snapshot_id=UUID(int=7),
        artifacts=(Artifact(format="pdf", object_key=UUID(int=8), sha256="a" * 64, byte_size=10),),
    )
    first, _ = store.register(owner, first_resume, UUID(int=9), registration)
    second, _ = store.register(owner, first_resume, UUID(int=10), registration)
    third, _ = store.register(owner, second_resume, UUID(int=11), registration)
    approval = store.approve(owner, first_resume, 1, registration.artifacts[0].sha256)
    for outsider in outsiders:
        store.register(outsider, first_resume, UUID(int=9), registration)

    page = store.export(owner, None, 1)
    assert [(item.version, item.approval) for item in page.items] == [(first, approval)]
    assert page.next_after == ResumeExportCursor(resume_id=first_resume, version=1)
    tail = store.export(owner, page.next_after, 2)
    assert [(item.version, item.approval) for item in tail.items] == [(second, None), (third, None)]
    assert tail.next_after is None
    for outsider in outsiders:
        assert [item.approval for item in store.export(outsider, None, 10).items] == [None]


def test_concurrent_registrations_and_replays_are_atomic(engine: Engine) -> None:
    StartResume(SqlMigrations(engine)).execute()
    store = SqlVersions(engine)
    actor = Actor(account_id=UUID(int=1), tenant_id=UUID(int=2))
    resume = UUID(int=3)
    payload = Registration(
        profile_snapshot_id=UUID(int=4),
        artifacts=(Artifact(format="pdf", object_key=UUID(int=5), sha256="a" * 64, byte_size=10),),
    )
    keys = [UUID(int=6), UUID(int=6), UUID(int=7), UUID(int=7)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda key: store.register(actor, resume, key, payload), keys))
    assert sum(created for _, created in results) == 2
    assert results[0][0] == results[1][0] and results[2][0] == results[3][0]
    assert [version.version for version in store.list(actor, resume, 0, 20).items] == [1, 2]
    with pytest.raises(RegistrationConflict):
        store.register(
            actor, resume, keys[0], payload.model_copy(update={"profile_snapshot_id": UUID(int=9)})
        )
    with pytest.raises(NotFound):
        store.get(Actor(account_id=actor.account_id, tenant_id=UUID(int=99)), resume, 1)
