from dataclasses import dataclass
from urllib.parse import urlsplit


def validate_document_url(value: str) -> str:
    parts = urlsplit(value)
    if (
        not value
        or len(value) > 1000
        or parts.scheme != "https"
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.port not in {None, 443}
        or any(char.isspace() or char in "[]|" for char in value)
    ):
        raise ValueError("Укажите HTTPS-ссылку на опубликованный документ.")
    return value


@dataclass(frozen=True)
class DocumentLinks:
    privacy_policy_url: str
    carrier_info_url: str
    terms_url: str

    def __post_init__(self) -> None:
        for value in vars(self).values():
            validate_document_url(value)
