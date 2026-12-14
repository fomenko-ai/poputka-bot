from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation


@dataclass(frozen=True)
class Tariff:
    base_fare: int = 0
    price_per_km: int = 3000
    minimum_fare: int = 15000
    route_factor: str = "1.3"

    def __post_init__(self) -> None:
        if any(
            type(value) is not int or not 0 <= value <= 100_000_000
            for value in (self.base_fare, self.price_per_km, self.minimum_fare)
        ):
            raise ValueError("Суммы должны быть целыми неотрицательными копейками.")
        try:
            factor = Decimal(self.route_factor)
        except InvalidOperation:
            raise ValueError("Коэффициент маршрута должен быть числом.") from None
        if not factor.is_finite() or not 1 <= factor <= 10:
            raise ValueError("Коэффициент маршрута должен быть от 1 до 10.")

    def estimate(self, straight_km: float) -> int:
        distance = Decimal(str(straight_km))
        if not distance.is_finite() or distance < 0:
            raise ValueError("Некорректное расстояние")
        return max(
            self.minimum_fare,
            int(
                (
                    self.base_fare + distance * Decimal(self.route_factor) * self.price_per_km
                ).quantize(Decimal(1), rounding=ROUND_HALF_UP)
            ),
        )
