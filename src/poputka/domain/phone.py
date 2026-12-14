import re


def normalize_phone(text: str) -> str:
    value = re.sub(r"[ ()-]", "", text.strip())
    if re.fullmatch(r"8[0-9]{10}", value):
        value = "+7" + value[1:]
    if not re.fullmatch(r"\+7[0-9]{10}", value):
        raise ValueError(
            "Укажите российский номер телефона.\n\nПример: +7 999 123-45-67\n8 999 123-45-67"
        )
    return value
