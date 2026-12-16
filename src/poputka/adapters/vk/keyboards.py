from urllib.parse import urlencode

from python_vk_bot.models import ButtonColor, CallbackButton, Keyboard, OpenLinkButton, TextButton

from poputka.application.pricing_service import amount
from poputka.domain.documents import DocumentLinks
from poputka.domain.orders import CLOSED, Order, State

POSITIVE_ACTIONS = {
    "/accept",
    "/estimate",
    "/enroute",
    "/arrived",
    "/start",
    "/complete",
    "/activate",
    "/duration_continue",
}
NEGATIVE_ACTIONS = {"/cancel", "/decline"}


def action_color(command: str) -> ButtonColor:
    action = command.split(maxsplit=1)[0] if command else ""
    if action in POSITIVE_ACTIONS:
        return ButtonColor.POSITIVE
    if action in NEGATIVE_ACTIONS:
        return ButtonColor.NEGATIVE
    return ButtonColor.SECONDARY


def route_buttons(order: Order, owner: bool) -> list[OpenLinkButton]:
    start, finish = order.pickup, order.destination
    if not owner or start is None:
        return []
    if order.state in {State.ACCEPTED, State.EN_ROUTE}:
        label = "📍"
        yandex_points = f"~{start.latitude},{start.longitude}"
        dgis_points = f"|{start.longitude},{start.latitude}"
    elif order.state == State.IN_PROGRESS and finish is not None:
        label = "🏁"
        yandex_points = f"{start.latitude},{start.longitude}~{finish.latitude},{finish.longitude}"
        dgis_points = f"{start.longitude},{start.latitude}|{finish.longitude},{finish.latitude}"
    else:
        return []
    yandex_query = urlencode({"rtext": yandex_points, "rtt": "auto"})
    return [
        OpenLinkButton(
            label=f"{label} 2ГИС",
            link=f"https://2gis.ru/directions/tab/car/points/{dgis_points}",
        ),
        OpenLinkButton(label=f"{label} Яндекс", link=f"https://yandex.ru/maps/?{yandex_query}"),
    ]


def menu(owner: bool, documents: DocumentLinks | None = None) -> Keyboard:
    labels = (
        [
            "Выйти на линию",
            "Уйти с линии",
            "Новые заявки",
            "Текущая поездка",
            "Предзаказы",
            "Журнал заказов",
            "Статистика",
            "Отзывы",
            "Тарифы",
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
    keyboard = Keyboard(
        buttons=[
            [
                TextButton(
                    label=label,
                    payload={"command": MAIN_ACTIONS[label]},
                    color=ButtonColor.PRIMARY
                    if label == "Выйти на линию"
                    else ButtonColor.SECONDARY,
                )
                for label in labels[offset : offset + 2]
            ]
            for offset in range(0, len(labels), 2)
        ]
    )
    if documents:
        keyboard.buttons.extend(
            [OpenLinkButton(label=label, link=link)]
            for label, link in (
                ("Политика обработки данных", documents.privacy_policy_url),
                ("Сведения о перевозчике", documents.carrier_info_url),
                ("Условия перевозки", documents.terms_url),
            )
        )
    return keyboard


def actions(
    order: Order,
    owner: bool,
    actor_id: str,
    page: int = 0,
    has_review: bool = False,
    prices: tuple[int, int] | None = None,
) -> Keyboard:
    pairs: list[tuple[str, str]] = []
    if order.state not in CLOSED:
        pairs = [
            ("Предложить цену", f"/price {order.id}"),
            ("Отменить заказ", f"/cancel {order.id}"),
        ]
        if owner and order.state in {State.PENDING, State.NEGOTIATING}:
            pairs[0] = (
                "Предложить другую сумму" if prices else "Предложить сумму",
                f"/price {order.id}",
            )
            if prices is not None:
                pairs = [
                    (f"Предложить {amount(price)} ₽", f"/estimate {order.id} {index}")
                    for index, price in enumerate(prices)
                ] + pairs
        if order.proposed_price is not None and order.proposed_by != actor_id:
            pairs = [
                ("Принять цену", f"/accept {order.id} {order.offer_version}"),
                ("Отказаться от цены", f"/decline {order.id} {order.offer_version}"),
                *pairs,
            ]
        if owner:
            transition = {
                State.ACCEPTED: ("Еду к месту подачи", "enroute"),
                State.EN_ROUTE: ("Прибыл", "arrived"),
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
        pairs = [("Изменить отзыв" if has_review else "Оставить отзыв", f"/review {order.id}")]
        if has_review:
            pairs.append(("Удалить свой отзыв", f"/remove_review {order.id}"))
    links = route_buttons(order, owner)
    # Reserve rows for route links and navigation within VK's six-row inline limit.
    capacity = 6 - len(links)
    per_page = capacity - 1 if len(pairs) > capacity else capacity
    pages = max(1, (len(pairs) + per_page - 1) // per_page)
    page = max(0, min(page, pages - 1))
    visible = pairs[page * per_page : (page + 1) * per_page]
    if pages > 1:
        visible.append(("Ещё действия", f"/order {order.id} {(page + 1) % pages}"))
    keyboard = inline(visible)
    keyboard.buttons.extend([button] for button in links)
    return keyboard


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
    ("Перевозчик", "/fields carrier"),
    ("Автомобиль", "/fields vehicle"),
    ("Зона", "/fields area"),
    ("Тарифы", "/fields tariff"),
    ("Длительность", "/slot"),
    ("Скорость", "/speed"),
    ("Хранение заказов", "/settings storage"),
    ("Персональные данные", "/privacy"),
    ("Подтвердить готовность", "/activate"),
    ("Назад", "/menu"),
]

STORAGE_ACTIONS = [
    ("Резервная копия", "/backup"),
    ("Ошибки доставки", "/delivery"),
    ("Срок хранения", "/retention"),
    ("Продлить хранение", "/select hold"),
    ("Вернуть обычный срок", "/select unhold"),
    ("Юридическое исправление", "/select correction"),
    ("Назад", "/settings"),
]


PRIVACY_ACTIONS = [
    ("Изменить телефон", "/change_phone"),
    ("Удалить телефон", "/forget_phone"),
    ("Изменить отзыв", "/select edit_review"),
    ("Удалить свой отзыв", "/select remove_review"),
    ("Получить мои данные", "/mydata"),
    ("Удалить мои данные", "/erase_my_data"),
]


def inline(pairs: list[tuple[str, str]]) -> Keyboard:
    rows: list[list[CallbackButton]] = []
    for label, command in pairs:
        button = CallbackButton(
            label=label[:40], payload={"command": command}, color=action_color(command)
        )
        if len(label) <= 8 and rows and len(rows[-1]) == 1 and len(rows[-1][0].label) <= 8:
            rows[-1].append(button)
        else:
            rows.append([button])
    return Keyboard(inline=True, buttons=rows)


def text_menu(pairs: list[tuple[str, str]]) -> Keyboard:
    return Keyboard(
        buttons=[
            [
                TextButton(label=label, payload={"command": command}, color=action_color(command))
                for label, command in pairs[offset : offset + 2]
            ]
            for offset in range(0, len(pairs), 2)
        ]
    )


def controls(cancel: bool = True) -> Keyboard:
    buttons = [TextButton(label="Назад", payload={"command": "/back"})]
    if cancel:
        buttons.append(TextButton(label="Отмена", payload={"command": "/menu"}))
    return Keyboard(buttons=[buttons])


def settings_menu(storage: bool = False) -> Keyboard:
    pairs = STORAGE_ACTIONS if storage else SETTINGS_ACTIONS
    keyboard = Keyboard(buttons=[]) if storage else text_menu(pairs[:6])
    for pair in pairs if storage else pairs[6:]:
        keyboard.buttons.extend(text_menu([pair]).buttons)
    return keyboard
