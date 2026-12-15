from dataclasses import dataclass


@dataclass(frozen=True)
class Vehicle:
    brand: str
    model: str
    plate: str
    color: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "plate", self.plate.upper())
        if any(not item.strip() or len(item) > 100 for item in vars(self).values()):
            raise ValueError("Заполните марку, модель, номер и цвет автомобиля.")
