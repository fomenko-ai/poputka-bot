from dataclasses import dataclass


@dataclass(frozen=True)
class Review:
    order_id: str
    passenger_id: str
    rating: int
    text: str

    def __post_init__(self) -> None:
        if type(self.rating) is not int or not 1 <= self.rating <= 5:
            raise ValueError("Оценка должна быть от 1 до 5.")
        if len(self.text) > 2000:
            raise ValueError("Отзыв не должен превышать 2000 символов.")
