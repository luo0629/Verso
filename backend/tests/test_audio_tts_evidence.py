from uuid import UUID

import pytest
from test_audio_tts import declaration, finish_audio, tts_case

from app.application.audio_versions import require_audio_version
from app.application.render_inputs import file_storage
from app.core.errors import DomainError
from app.media import validation
from app.persistence.models import AssetVersion, StoredFile, VisualAsset

__all__ = ["tts_case"]


def test_generated_audio_reuses_import_facts_and_checks_the_exact_asset_bytes(
    client, settings, tts_case, monkeypatch
):
    row, _, _ = finish_audio(client, settings, tts_case)

    def no_reparse(*args, **kwargs):
        pytest.fail("Already validated generated audio was parsed again")

    monkeypatch.setattr(validation, "execute_media", no_reparse)
    response = client.post(f"{tts_case['url']}/{row['job_id']}/result", json=declaration())
    assert response.status_code == 201, response.text
    result = response.json()
    with client.app.state.session_factory() as db:
        version = db.get(AssetVersion, UUID(result["binding"]["asset_version_id"]))
        asset = db.get(VisualAsset, version.asset_id)
        file = db.get(StoredFile, UUID(result["binding"]["file_id"]))
        require_audio_version(db, settings, file.project_id, asset, version, version.created_by)

        store = file_storage(settings, file)
        store.delete(file.object_key)
        store.put(file.object_key, bytes(file.byte_size), file.media_type)
        with pytest.raises(DomainError) as exc:
            require_audio_version(db, settings, file.project_id, asset, version, version.created_by)
        assert exc.value.code == "OBJECT_UNAVAILABLE"
