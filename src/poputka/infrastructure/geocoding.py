import asyncio
import json
from collections.abc import Mapping
from time import monotonic, sleep
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from poputka.domain.documents import validate_document_url
from poputka.domain.geo import Coordinates

REGION_FIELDS = ("state", "region")
DISTRICT_FIELDS = ("state_district", "county", "district")
SETTLEMENT_FIELDS = ("city", "town", "village", "municipality", "hamlet", "isolated_dwelling")
SMALL_SETTLEMENT_FIELDS = {"village", "municipality", "hamlet", "isolated_dwelling"}
NEIGHBOURHOOD_FIELDS = ("suburb", "neighbourhood", "quarter", "residential")
STREET_FIELDS = ("road", "street", "pedestrian", "footway")


def first_part(address: Mapping[str, object], fields: tuple[str, ...]) -> tuple[str, str] | None:
    for field in fields:
        value = address.get(field)
        if isinstance(value, str) and value.strip():
            return field, value.strip()
    return None


def format_address(address: Mapping[str, object]) -> str | None:
    settlement = first_part(address, SETTLEMENT_FIELDS)
    if settlement is None:
        return None
    parts = []
    if settlement[0] in SMALL_SETTLEMENT_FIELDS:
        for fields in (REGION_FIELDS, DISTRICT_FIELDS):
            value = first_part(address, fields)
            if value is not None:
                parts.append(value[1])
    parts.append(settlement[1])
    for fields in (NEIGHBOURHOOD_FIELDS, STREET_FIELDS, ("house_number",)):
        value = first_part(address, fields)
        if value is not None:
            parts.append(value[1])
    unique = []
    seen = set()
    for part in parts:
        normalized = " ".join(part.casefold().split())
        if normalized not in seen:
            unique.append(part)
            seen.add(normalized)
    return ", ".join(unique)


class Nominatim:
    def __init__(self, base_url: str = "", user_agent: str = "PoputkaBot/0.1") -> None:
        if base_url:
            validate_document_url(base_url)
        self.base_url, self.user_agent = base_url.rstrip("/"), user_agent
        self.lock = asyncio.Lock()
        self.next_request = 0.0
        self.cache: dict[Coordinates, tuple[float, str]] = {}

    def cleanup(self) -> None:
        self.cache = {
            key: value for key, value in self.cache.items() if monotonic() - value[0] < 3600
        }

    def _lookup(self, point: Coordinates, language: str = "ru") -> str:
        query = urlencode(
            {
                "lat": point.latitude,
                "lon": point.longitude,
                "format": "jsonv2",
                "accept-language": language,
                "addressdetails": 1,
                "layer": "address",
                "zoom": 18,
            }
        )
        request = Request(  # noqa: S310 - URL validated as HTTPS on construction.
            self.base_url + "/reverse?" + query, headers={"User-Agent": self.user_agent}
        )
        with urlopen(request, timeout=8) as response:  # noqa: S310
            data = json.loads(response.read(65536))
        components = data.get("address") if isinstance(data, dict) else None
        address = format_address(components) if isinstance(components, dict) else None
        if address is None and language != "en":
            self.next_request = monotonic() + 1.1
            delay = max(0, self.next_request - monotonic())
            sleep(delay)
            return self._lookup(point, "en")
        if not isinstance(address, str) or not address.strip() or len(address) > 500:
            raise ValueError("Адрес не найден")
        return address.strip()

    async def reverse(self, point: Coordinates) -> str:
        if not self.base_url:
            raise ValueError("Сервис адресов не настроен.")
        async with self.lock:
            cached = self.cache.get(point)
            if cached and monotonic() - cached[0] < 3600:
                return cached[1]
            await asyncio.sleep(max(0, self.next_request - monotonic()))
            try:
                address = await asyncio.to_thread(self._lookup, point)
            except URLError, TimeoutError, OSError, ValueError:
                raise ValueError("Не удалось определить адрес.") from None
            finally:
                self.next_request = monotonic() + 1.1
            self.cleanup()
            if len(self.cache) >= 1000:
                self.cache.pop(next(iter(self.cache)))
            self.cache[point] = (monotonic(), address)
            return address
