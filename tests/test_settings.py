from pathlib import Path

import pytest
from pydantic import HttpUrl, ValidationError

from poputka.settings import Settings

VALUES = {
    "VK__TOKEN": "test-only-token",
    "VK__GROUP_ID": "123",
    "VK__OWNER_ID": "456",
    "CARRIER__PRIVACY_POLICY_URL": "https://vk.ru/@example-policy",
    "CARRIER__INFO_URL": "https://vk.ru/@example-info",
    "CARRIER__TERMS_URL": "https://example.ru/terms",
}


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in VALUES:
        monkeypatch.delenv(key, raising=False)


def test_nested_dotenv_and_environment_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / ".env"
    config.write_text("\n".join(f"{key}={value}" for key, value in VALUES.items()))
    monkeypatch.setenv("VK__GROUP_ID", "789")
    settings = Settings(_env_file=config)
    assert settings.vk.group_id == 789
    assert settings.vk.owner_id == 456
    assert isinstance(settings.carrier.info_url, HttpUrl)
    assert type(settings.carrier.documents.carrier_info_url) is str
    assert settings.carrier.documents.carrier_info_url == VALUES["CARRIER__INFO_URL"]
    assert VALUES["VK__TOKEN"] not in repr(settings)


@pytest.mark.parametrize("field", list(VALUES))
@pytest.mark.parametrize("value", [None, "", " "])
def test_required_fields(field: str, value: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    for key, supplied in VALUES.items():
        if key != field:
            monkeypatch.setenv(key, supplied)
    if value is not None:
        monkeypatch.setenv(field, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.ru/privacy",
        "ftp://example.ru/privacy",
        "https://user:pass@example.ru/",
        "https://example.ru:8443/privacy",
        "https://vk.ru/[link|label]",
        "https://example.ru/a b",
        "https://example.ru/" + "a" * 1000,
    ],
)
def test_unsafe_document_urls(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in {**VALUES, "CARRIER__INFO_URL": url}.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None)
    assert ("carrier", "info_url") in [item["loc"] for item in error.value.errors()]
