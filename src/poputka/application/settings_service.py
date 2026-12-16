import hashlib
import json
from dataclasses import asdict
from datetime import UTC, datetime

from poputka.application.ports import WorkFactory, WorkPort
from poputka.domain.carrier import Carrier
from poputka.domain.documents import DocumentLinks
from poputka.domain.geo import Coordinates, in_service_area
from poputka.domain.orders import valid_slot
from poputka.domain.tariffs import Tariff
from poputka.domain.users import Actor
from poputka.domain.vehicles import Vehicle

READINESS_VERSION = "1"
READINESS_TEXT = (
    "Перед включением приёма заказов проверьте следующее.\n\n"
    "• право на самостоятельный приём заказов.\n\n"
    "• наличие необходимых разрешений.\n\n"
    "• размещение инфраструктуры и базы данных в России.\n\n"
    "• публикацию сведений о перевозчике, условий и политики обработки данных.\n\n"
    "• выполнение применимых обязанностей перед Роскомнадзором.\n\n"
    "Проверьте доступность и содержание ссылок без авторизации.\n\n"
    "👉 Подтверждение владельца не является автоматической юридической проверкой."
)


def readiness_digest(profile: dict) -> str:
    # Tariffs, service area, and slot duration do not change legal information.
    content = {name: profile[name] for name in ("carrier", "vehicle", "documents")}
    return hashlib.sha256(
        json.dumps(content, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def current_tariff(profile: dict) -> dict:
    return {key: value for key, value in profile["tariff"].items() if key != "minimum_fare"}


async def require_profile(work: WorkPort, documents: DocumentLinks) -> dict:
    profile = await work.setting("profile", {})
    if not profile:
        raise ValueError("Перевозчик ещё не завершил первоначальную настройку.")
    return {**profile, "tariff": current_tariff(profile), "documents": asdict(documents)}


async def require_setup(work: WorkPort, documents: DocumentLinks) -> dict:
    profile = await require_profile(work, documents)
    readiness = await work.setting("owner_readiness", {})
    if readiness.get("version") != READINESS_VERSION or readiness.get(
        "profile_hash"
    ) != readiness_digest(profile):
        raise ValueError(
            "Приём заказов отключён.\n\n"
            "Владелец должен открыть «Настройки» → «Подтвердить готовность»."
        )
    return profile


def validate_profile(profile: dict) -> dict:
    carrier = Carrier(**profile["carrier"])
    vehicle = Vehicle(**profile["vehicle"])
    tariff = Tariff(**current_tariff(profile))
    area = profile["area"]
    center = Coordinates(float(area["latitude"]), float(area["longitude"]))
    radius = float(area["radius_km"])
    in_service_area(center, center, radius)
    slot = profile.get("slot_minutes", 30)
    valid_slot(slot)
    speed = profile.get("average_speed_kmh", 40)
    if type(speed) is not int or not 1 <= speed <= 200:
        raise ValueError("Средняя скорость должна быть целым числом от 1 до 200 км/ч.")
    return {
        "carrier": asdict(carrier),
        "vehicle": asdict(vehicle),
        "tariff": asdict(tariff),
        "area": {"latitude": center.latitude, "longitude": center.longitude, "radius_km": radius},
        "slot_minutes": slot,
        "average_speed_kmh": speed,
    }


class SettingsService:
    def __init__(self, work: WorkFactory, documents: DocumentLinks) -> None:
        self.work, self.documents = work, documents

    async def get(self) -> dict:
        async with self.work() as work:
            profile = await work.setting("profile", {})
            return (
                {**profile, "tariff": current_tariff(profile), "documents": asdict(self.documents)}
                if profile
                else {}
            )

    async def configure(self, actor: Actor, profile: dict, key: str) -> None:
        actor.require_owner()
        validated = validate_profile(profile)
        async with self.work() as work:
            if await work.seen(key):
                return
            await work.set_setting("profile", validated)
            await work.event(key, "SETTINGS_UPDATED", actor.user_id, None, {})

    async def update(self, actor: Actor, section: str, values: dict, key: str) -> None:
        actor.require_owner()
        if section not in {
            "carrier",
            "vehicle",
            "tariff",
            "area",
            "slot_minutes",
            "average_speed_kmh",
        }:
            raise ValueError("Неизвестный раздел настроек")
        async with self.work() as work:
            if await work.seen(key):
                return
            profile = await require_profile(work, self.documents)
            if section in {"slot_minutes", "average_speed_kmh"}:
                profile[section] = values["value"]
            else:
                profile[section] = {**profile[section], **values}
            await work.set_setting("profile", validate_profile(profile))
            await work.event(key, "SETTINGS_UPDATED", actor.user_id, None, {"section": section})

    async def ready(self) -> dict:
        async with self.work() as work:
            return await require_setup(work, self.documents)

    async def activate(self, actor: Actor, expected_digest: str, key: str) -> None:
        actor.require_owner()
        async with self.work() as work:
            if await work.seen(key):
                return
            profile = await require_profile(work, self.documents)
            digest = readiness_digest(profile)
            if digest != expected_digest:
                raise ValueError(
                    "Сведения изменились. В настройках нажмите «Подтвердить готовность» "
                    "и проверьте перечень."
                )
            evidence = {
                "version": READINESS_VERSION,
                "profile_hash": digest,
                "confirmed_at": datetime.now(UTC).isoformat(),
                "owner_id": actor.user_id,
                "text": READINESS_TEXT,
            }
            await work.set_setting("owner_readiness", evidence)
            await work.event(key, "OWNER_READINESS_CONFIRMED", actor.user_id, None, evidence)
