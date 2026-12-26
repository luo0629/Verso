from contextlib import contextmanager

import pytest
from sqlalchemy import inspect


@contextmanager
def historical_file_reader(engine):
    """Map exact file columns on pre-purge migration fixtures only."""
    from sqlalchemy import Column, MetaData, Table
    from sqlalchemy.orm import registry

    from app.application import render_inputs, render_plans, subtitles, timelines
    from app.persistence.models import StoredFile

    class HistoricalFile:
        purged_at = None

    columns = {c["name"] for c in inspect(engine).get_columns("stored_files")}
    assert columns == set(StoredFile.__table__.columns.keys()) - {"purged_at"}
    table = Table(
        "stored_files",
        MetaData(),
        *(
            Column(c.name, c.type, primary_key=c.primary_key)
            for c in StoredFile.__table__.columns
            if c.name in columns
        ),
    )
    registry().map_imperatively(HistoricalFile, table)
    with pytest.MonkeyPatch.context() as patch:
        for module in (subtitles, render_inputs, render_plans, timelines):
            patch.setattr(module, "StoredFile", HistoricalFile)
        yield
