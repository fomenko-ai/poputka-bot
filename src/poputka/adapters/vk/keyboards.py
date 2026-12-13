from python_vk_bot.models import CallbackButton, Keyboard, TextButton

from poputka.domain.orders import CLOSED, Order, State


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
            "Мои персональные данные",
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
    return Keyboard(
        buttons=[
            [
                TextButton(label=label, payload={"command": MAIN_ACTIONS[label]})
                for label in labels[offset : offset + 2]
            ]
            for offset in range(0, len(labels), 2)
        ]
    )


def actions(order: Order, owner: bool, actor_id: str, page: int = 0) -> Keyboard:
    pairs: list[tuple[str, str]] = []
    if order.state not in CLOSED:
        pairs = [
            ("Предложить цену", f"/price {order.id}"),
            ("Отменить заказ", f"/cancel {order.id}"),
        ]
        if order.proposed_price is not None and order.proposed_by != actor_id:
            pairs += [
                ("Принять цену", f"/accept {order.id} {order.offer_version}"),
                ("Отказаться от цены", f"/decline {order.id} {order.offer_version}"),
            ]
        if owner:
            transition = {
                State.ACCEPTED: ("Прибыл", "arrived"),
                State.ARRIVED: ("Начать поездку", "start"),
                State.IN_PROGRESS: ("Завершить поездку", "complete"),
            }.get(State(order.state))
            if transition:
                pairs.append((transition[0], f"/{transition[1]} {order.id}"))
            if order.state in {State.PENDING, State.NEGOTIATING}:
                pairs += [
                    ("Отклонить заявку", f"/reject {order.id}"),
                    ("План подачи", f"/arrival {order.id}"),
                    ("Срок заявки истёк", f"/expire {order.id}"),
                ]
    elif order.state == State.COMPLETED and not owner:
        pairs = [
            ("Оставить отзыв", f"/review {order.id}"),
            ("Удалить свой отзыв", f"/remove_review {order.id}"),
        ]
    # Five action rows leave space for paging within VK's six-row limit.
    pages = max(1, (len(pairs) + 4) // 5)
    page = max(0, min(page, pages - 1))
    visible = pairs[page * 5 : page * 5 + 5]
    if pages > 1:
        visible.append(("Ещё действия", f"/order {order.id} {(page + 1) % pages}"))
    return inline(visible)


MAIN_ACTIONS = {
    "Выйти на линию": "/online",
    "Уйти с линии": "/offline",
    "Новые заявки": "/pending",
    "Текущая поездка": "/current",
    "Предзаказы": "/preorders",
    "Журнал заказов": "/journal",
    "Статистика": "/stats",
    "Тарифы": "/tariffs",
    "Отзывы": "/reviews",
    "Настройки": "/settings",
    "Заказать поездку": "/new",
    "Предзаказ": "/preorder",
    "Мои поездки": "/orders",
    "О перевозчике": "/about",
    "Мои персональные данные": "/privacy",
    "Начать": "/begin",
    "Старт": "/begin",
    "Отмена": "/menu",
    "Назад": "/back",
}

SETTINGS_ACTIONS = [
    ("Подтвердить готовность", "/activate"),
    ("Сведения перевозчика", "/fields carrier"),
    ("Автомобиль", "/fields vehicle"),
    ("Тарифы", "/fields tariff"),
    ("Зона", "/fields area"),
    ("Слот по умолчанию", "/slot"),
    ("Резервная копия", "/backup"),
    ("Ошибки доставки", "/delivery"),
    ("Обращения о данных", "/requests"),
    ("Срок хранения заказов", "/retention"),
    ("Сохранить для претензии", "/select hold"),
    ("Снять сохранение", "/select unhold"),
    ("Юридическое исправление", "/select correction"),
]

PRIVACY_ACTIONS = [
    ("Экспорт моих данных", "/mydata"),
    ("Заявление на удаление", "/request delete"),
    ("Исправление данных", "/request correct"),
    ("Доступ к данным", "/request access"),
    ("Удалить свой отзыв", "/select remove_review"),
    ("Забыть телефон", "/forget_phone"),
]


def inline(pairs: list[tuple[str, str]]) -> Keyboard:
    rows: list[list[CallbackButton]] = []
    for label, command in pairs:
        button = CallbackButton(label=label[:40], payload={"command": command})
        if len(label) <= 8 and rows and len(rows[-1]) == 1 and len(rows[-1][0].label) <= 8:
            rows[-1].append(button)
        else:
            rows.append([button])
    return Keyboard(inline=True, buttons=rows)


def text_menu(pairs: list[tuple[str, str]]) -> Keyboard:
    return Keyboard(
        buttons=[
            [
                TextButton(label=label, payload={"command": command})
                for label, command in pairs[offset : offset + 2]
            ]
            for offset in range(0, len(pairs), 2)
        ]
    )


def controls() -> Keyboard:
    return Keyboard(
        buttons=[
            [
                TextButton(label="Назад", payload={"command": "/back"}),
                TextButton(label="Отмена", payload={"command": "/menu"}),
            ]
        ]
    )
