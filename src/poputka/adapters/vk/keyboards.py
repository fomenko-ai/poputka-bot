from python_vk_bot.models import Keyboard, TextButton


def menu(owner: bool) -> Keyboard:
    labels = (
        [
            "Выйти на линию",
            "Уйти с линии",
            "Новые заявки",
            "Текущая поездка",
            "Предзаказы",
            "Журнал заказов",
            "Статистика",
            "Тарифы",
            "Отзывы",
            "Настройки",
        ]
        if owner
        else [
            "Заказать поездку",
            "Предзаказ",
            "Тарифы",
            "Мои поездки",
            "О перевозчике",
            "Отзывы",
            "Мои персональные данные",
        ]
    )
    return Keyboard(buttons=[[TextButton(label=label)] for label in labels])


def actions(order_id: str, version: int, owner: bool, has_offer: bool) -> Keyboard:
    pairs = [("Предложить цену", f"/price {order_id}"), ("Отменить заказ", f"/cancel {order_id}")]
    if has_offer:
        pairs += [
            ("Принять цену", f"/accept {order_id} {version}"),
            ("Отказаться от цены", f"/decline {order_id} {version}"),
        ]
    if owner:
        pairs += [
            ("Прибыл", f"/arrived {order_id}"),
            ("Начать поездку", f"/start {order_id}"),
            ("Завершить поездку", f"/complete {order_id}"),
            ("Отклонить заявку", f"/reject {order_id}"),
            ("План подачи", f"/arrival {order_id}"),
        ]
    return Keyboard(
        inline=True,
        buttons=[
            [
                TextButton(label=label, payload={"command": command})
                for label, command in pairs[offset : offset + 2]
            ]
            for offset in range(0, len(pairs), 2)
        ],
    )
