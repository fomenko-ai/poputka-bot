from dataclasses import dataclass
from enum import StrEnum


class Role(StrEnum):
    OWNER = "OWNER"
    PASSENGER = "PASSENGER"


@dataclass(frozen=True)
class Actor:
    user_id: str
    platform_id: int
    role: Role
    private: bool

    def require_private(self) -> None:
        if not self.private:
            raise ValueError("Действие доступно только в личном диалоге.")

    def require_owner(self) -> None:
        self.require_private()
        if self.role != Role.OWNER:
            raise ValueError("Действие доступно только владельцу.")
