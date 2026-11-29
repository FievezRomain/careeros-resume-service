import logging
from pathlib import Path
from traceback import format_exception
from unittest.mock import Mock
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from careeros_resume.adapters.http import create_app
from careeros_resume.adapters.postgresql.engine import create_database_engine
from careeros_resume.adapters.postgresql.migrations.runner import SqlMigrations
from careeros_resume.adapters.postgresql.store import SqlVersions
from careeros_resume.application.versions import Actor, StartResume, Versions


class FixtureVerifier:
    def verify(self, token: str) -> Actor:
        if token not in {"synthetic-owner", "synthetic-outsider"}:
            raise ValueError("invalid token")
        return Actor(
            account_id=UUID(int=1 if token == "synthetic-owner" else 2),
            tenant_id=UUID(int=10),
            scopes=("resume:versions:read", "resume:versions:write"),
        )


def test_engine_omits_bind_values_from_sql_logs(caplog: pytest.LogCaptureFixture) -> None:
    marker = "synthetic-private-value"
    engine = create_database_engine("sqlite+pysqlite:///:memory:")
    try:
        with (
            caplog.at_level(logging.INFO, logger="sqlalchemy.engine"),
            engine.connect() as connection,
        ):
            assert (
                connection.execute(text("SELECT :value"), {"value": marker}).scalar_one() == marker
            )

        assert "SELECT ?" in caplog.text
        assert marker not in caplog.text
    finally:
        engine.dispose()


def test_http_contract_and_redacted_request_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    engine = create_engine(f"sqlite:///{(tmp_path / 'http.sqlite').as_posix()}")
    app = create_app(
        Versions(SqlVersions(engine)),
        StartResume(SqlMigrations(engine)),
        FixtureVerifier(),
        engine.dispose,
    )
    headers = {"Authorization": "Bearer synthetic-owner", "Idempotency-Key": str(UUID(int=5))}
    path = f"/v1/resumes/{UUID(int=3)}/versions"
    command = {
        "profileSnapshotId": str(UUID(int=4)),
        "artifacts": [
            {"format": "pdf", "objectKey": str(UUID(int=7)), "sha256": "a" * 64, "byteSize": 15}
        ],
    }
    with caplog.at_level(logging.INFO, logger="careeros.resume"), TestClient(app) as client:
        assert client.get("/health/live").json() == {"status": "alive"}
        assert client.get("/health/ready").json() == {"status": "ready"}
        registered = client.post(path, headers=headers, json=command)
        assert registered.status_code == 201
        assert registered.headers["location"] == f"{path}/1"
        assert client.get(f"{path}/1", headers=headers).json() == registered.json()
        outsider = client.get(f"{path}/1", headers={"Authorization": "Bearer synthetic-outsider"})
        assert outsider.status_code == 404
        assert str(UUID(int=4)) not in outsider.text
        denied = client.get(path, headers={"Authorization": "Bearer invalid-token"})
        assert denied.status_code == 401 and denied.headers["www-authenticate"] == "Bearer"
        bad = client.post(path, headers=headers, json={**command, "comment": "private content"})
        assert bad.status_code == 422 and "private content" not in bad.text
        assert bad.headers["content-type"] == "application/problem+json"
        assert bad.json()["correlationId"] == bad.headers["x-correlation-id"]
        assert bad.headers["cache-control"] == "no-store"
        paths = app.openapi()["paths"]
        contract = paths["/v1/resumes/{resume_id}/versions"]["post"]
        assert "application/problem+json" in contract["responses"]["422"]["content"]
        export_docs = paths["/v1/resumes/export"]["get"]
        assert {parameter["name"] for parameter in export_docs["parameters"]} == {
            "afterResumeId",
            "afterVersion",
            "limit",
        }
        assert export_docs["responses"]["200"]["headers"]["Cache-Control"]["schema"]["const"] == (
            "no-store"
        )
    assert bad.headers["x-correlation-id"] in caplog.text
    for private in ("synthetic-owner", "private content", str(UUID(int=3))):
        assert private not in caplog.text


def test_version_read_redacts_persistence_failure(caplog: pytest.LogCaptureFixture) -> None:
    markers = ("synthetic-statement", "synthetic-parameter", "synthetic-driver-detail")
    failure = OperationalError(markers[0], {"value": markers[1]}, RuntimeError(markers[2]))
    repository = Mock()
    repository.get.side_effect = failure
    app = create_app(Versions(repository), StartResume(Mock()), FixtureVerifier())
    correlation_id = str(UUID(int=7))
    with TestClient(app) as api:
        response = api.get(
            f"/v1/resumes/{UUID(int=3)}/versions/1",
            headers={"Authorization": "Bearer synthetic-owner", "X-Correlation-ID": correlation_id},
        )
        schema = api.get("/openapi.json").json()

    response_docs = schema["paths"]["/v1/resumes/{resume_id}/versions/{number}"]["get"][
        "responses"
    ]["503"]
    assert "application/problem+json" in response_docs["content"]

    assert response.status_code == 503
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["x-correlation-id"] == correlation_id
    assert response.json()["correlationId"] == correlation_id
    assert response.json()["code"] == "persistence_unavailable"
    assert "persistence_failure" in caplog.text
    assert correlation_id in caplog.text
    for marker in markers:
        assert marker not in response.text
        assert marker not in caplog.text


def test_startup_redacts_persistence_failure() -> None:
    migrations = Mock()
    migrations.apply_pending.side_effect = OperationalError(
        "synthetic-statement", {"value": "synthetic-parameter"}, RuntimeError("synthetic-driver")
    )
    app = create_app(Versions(Mock()), StartResume(migrations), FixtureVerifier())
    with (
        pytest.raises(RuntimeError, match="Persistence startup failed") as raised,
        TestClient(app),
    ):
        pytest.fail("startup accepted a persistence failure")
    assert "synthetic-" not in "".join(format_exception(raised.value))


def test_http_never_starts_if_the_migrations_are_incomplete() -> None:
    migrations = Mock()
    migrations.verify.return_value = False
    app = create_app(Versions(Mock()), StartResume(migrations), FixtureVerifier())
    with pytest.raises(RuntimeError, match="expected head"), TestClient(app):
        pytest.fail("service accepted traffic before verifying its schema")
