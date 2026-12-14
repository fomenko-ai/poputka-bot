import asyncio
import json
from time import monotonic
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from poputka.domain.documents import validate_document_url
from poputka.domain.geo import Coordinates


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

    def _lookup(self, point: Coordinates) -> str:
        query = urlencode(
            {
                "lat": point.latitude,
                "lon": point.longitude,
                "format": "jsonv2",
                "accept-language": "ru",
                "zoom": 18,
            }
        )
        request = Request(  # noqa: S310 - URL validated as HTTPS on construction.
            self.base_url + "/reverse?" + query, headers={"User-Agent": self.user_agent}
        )
        with urlopen(request, timeout=8) as response:  # noqa: S310
            data = json.loads(response.read(65536))
        address = data.get("display_name") if isinstance(data, dict) else None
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
