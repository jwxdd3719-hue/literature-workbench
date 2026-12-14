import asyncio

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.contracts import ClosedModel, Strict
from app.crossref import Crossref, CrossrefError
from app.datacite import DataCite
from app.db import column, connect, execute_once, fetch_dicts, fetch_one, scalar


def test_statement_lifetime_and_result_shapes(tmp_path):
    execute_once(tmp_path, "CREATE TABLE sample (id INTEGER PRIMARY KEY, value TEXT UNIQUE)")
    insert = "INSERT INTO sample VALUES (?, ?) RETURNING *"
    row = execute_once(tmp_path, insert, (1, "one"))
    assert row["value"] == "one"
    with connect(tmp_path) as db:
        assert fetch_one(db, "SELECT * FROM sample WHERE id=?", (3,)) is None
        assert scalar(db, "SELECT count(*) FROM sample") == 1
        assert scalar(db, "SELECT NULL") is None
        assert column(db, "SELECT value FROM sample") == ["one"]
        assert fetch_dicts(db, "SELECT * FROM sample") == [dict(row)]


def test_model_validation_modes():
    class Input(ClosedModel):
        count: int

    class Output(Strict):
        count: int

    assert Input(count="1").count == 1
    with pytest.raises(ValidationError):
        Output(count="1")
    for model in (Input, Output):
        with pytest.raises(ValidationError):
            model(count=1, unexpected=True)


@pytest.mark.parametrize("service,path,prefix", [(Crossref, "works", "DOI_"), (DataCite, "dois", "DOI_DATACITE_")])
def test_provider_error_contract(tmp_path, service, path, prefix):
    async def exercise():
        response = httpx.Response(429, headers={"Retry-After": "3"})
        api = service(Settings(data_dir=tmp_path), httpx.MockTransport(lambda _: response))
        try:
            with pytest.raises(CrossrefError) as exc:
                await api.request(path)
            assert exc.value.code == prefix + "RATE_LIMITED"
            assert exc.value.retry_after == 3
        finally:
            await api.client.aclose()

    asyncio.run(exercise())
