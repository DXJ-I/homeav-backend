import pytest
from pydantic import ValidationError
from schemas import MediaPage, ProviderConnectionsResponse


def test_provider_status_response_is_typed_and_rejects_extra_fields():
    payload = ProviderConnectionsResponse.model_validate({
        "providers": [{"name": "jellyfin", "status": "connected", "message": "ok"}]
    })
    assert payload.providers[0].name == "jellyfin"
    with pytest.raises(ValidationError):
        ProviderConnectionsResponse.model_validate({
            "providers": [{"name": "jellyfin", "status": "connected", "message": "ok", "api_key": "secret"}]
        })


def test_media_page_requires_valid_pagination_envelope():
    page = MediaPage.model_validate({"items": [{"id": "abc"}], "total": 1, "start_index": 0})
    assert page.total == 1
    with pytest.raises(ValidationError):
        MediaPage.model_validate({"items": [], "total": -1, "start_index": 0})
