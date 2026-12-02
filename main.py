import gspread
import os
import re
import math
import asyncio
import aiohttp
from datetime import datetime
from oauth2client.service_account import ServiceAccountCredentials
from dotenv import load_dotenv
from maxapi import Bot, Dispatcher, F
from maxapi.types import MessageCreated

load_dotenv()

# --- Google Sheets: загрузка меню ---

SHEET_ID = os.getenv("SHEET_ID")

scope = [
    "https://spreadsheets.google.com/feeds",
    "https://www.googleapis.com/auth/drive",
]
creds = ServiceAccountCredentials.from_json_keyfile_name("credentials.json", scope)
gc = gspread.authorize(creds)
book = gc.open_by_key(SHEET_ID)
sheet = book.sheet1


def norm(s: str) -> str:
    """Нижний регистр + ё→е. Сохраняет длину строки: позиции не съезжают."""
    return s.lower().replace("ё", "е")


MENU_PRICES = {}    # цена за порцию: {"борщ классический с говядиной": 220}
MENU_UNITS = {}     # размер порции: {"борщ классический с говядиной": "350 г"}
MENU_UNIT2 = {}     # вторая единица из названия: {"борщ классический с говядиной": "1 л"}
MENU_KG = {}        # цена за кг/л: {"борщ классический с говядиной": 540}
MENU_NO_PRICE = []  # блюда без цены в таблице
MENU_DISPLAY = {}   # названия как в таблице, но без веса — для показа гостю

# Вес в названии или в цене: "350 г/1 л", "100 гр", "0,5 кг"
WEIGHT_RE = re.compile(
    r"\s*(\d+(?:[.,]\d+)?\s*(?:гр|г|кг|л|мл))"
    r"(?:\s*/\s*(\d+(?:[.,]\d+)?\s*(?:гр|г|кг|л|мл)))?\s*$",
    re.IGNORECASE,
)
UNIT_PRICE_RE = re.compile(r"/\s*(\d+(?:[.,]\d+)?\s*(?:гр|г|кг|л|мл))\s*$", re.IGNORECASE)
PRICE_RE = re.compile(r"(\d[\d\s]*)\s*руб", re.IGNORECASE)

# Вес, вписанный моделью в название блюда: «шашлык из свинины 300 г»
WEIGHT_IN_NAME_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(гр|г|кг)\b", re.IGNORECASE)

# Вес в тексте гостя: «300 гр куриного шашлыка»
WEIGHT_TEXT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(гр|г|кг|л|мл)\b", re.IGNORECASE)

# «Пол кило», «полкило», «полкилограмма», «пол литра»
POL_WEIGHT_RE = re.compile(
    r"пол\s*(килограмм\w*|кг|килограммов?|кило|литр\w*|л)\b",
    re.IGNORECASE,
)

# Число перед блюдом; между числом и блюдом допускается слово-категория:
# «два салата Мимоза», «две порции креветок», «2 стейка»
QTY_WORDS = {"один": 1, "одну": 1, "одна": 1, "два": 2, "две": 2, "три": 3,
             "четыре": 4, "пять": 5, "шесть": 6}
QTY_BEFORE_RE = re.compile(
    r"(?:\b(один|одну|одна|два|две|три|четыре|пять|шесть)\b|\b(\d+)\b)"
    r"(?:\s+(?:порци\w*|шт\w*|куск\w*|салат\w*|суп\w*|блюд\w*|колбаск\w*"
    r"|шашлык\w*|стейк\w*))?\s*$",
    re.IGNORECASE,
)

# Число ПОСЛЕ блюда: «долма 2 порции», «мимоза 2 шт».
# Принимаем только со словом-категорией, чтобы не спутать
# «долма 2» с весом «стейк 500 гр»
QTY_AFTER_RE = re.compile(
    r"^\s*(?:(\d+)|\b(один|одну|одна|два|две|три|четыре|пять|шесть)\b)"
    r"(?:\s+(?:порци\w*|шт\w*|куск\w*))?",
    re.IGNORECASE,
)

# Разумная верхняя граница количества порций; выше — почти наверняка граммы
MAX_PLAUSIBLE_QTY = 20

# Рекламные подписи и мусор из таблицы в меню не пропускаем
SKIP_RE = re.compile(r"тел\.|телефон|вотсап|whats|http|@|добрый день", re.IGNORECASE)


def norm_unit(u: str) -> str:
    return u.strip().lower().replace("гр", "г")


# Разделы меню: заголовки из таблицы + список блюд каждого раздела
current_section: str | None = None
MENU_SECTIONS: list[tuple[str, list[str]]] = []


for row in sheet.get_all_values()[1:]:
    name = ((row[0] if len(row) > 0 else "") or "").strip()
    price_raw = ((row[1] if len(row) > 1 else "") or "").strip()

    if not name:
        continue

    wm = WEIGHT_RE.search(name)
    clean_name = norm(WEIGHT_RE.sub("", name) if wm else name).strip()
    display_name = (WEIGHT_RE.sub("", name) if wm else name).strip()

    if not price_raw:
        if SKIP_RE.search(name) or len(name) > 80:
            continue  # рекламные подписи пропускаем
        if not re.search(r"\d", name):
            # строка без цены и без цифр — заголовок раздела меню
            current_section = name.strip()
            MENU_SECTIONS.append((current_section, []))
            continue
        # блюдо без цены — в свой раздел
        MENU_NO_PRICE.append(clean_name)
        MENU_DISPLAY[clean_name] = display_name
        if current_section is None:
            MENU_SECTIONS.append(("Без раздела", []))
            current_section = "Без раздела"
        MENU_SECTIONS[-1][1].append(clean_name)
        continue

    prices = PRICE_RE.findall(price_raw)
    if not prices:
        MENU_NO_PRICE.append(clean_name)
        MENU_DISPLAY[clean_name] = display_name
        continue

    MENU_PRICES[clean_name] = int(prices[0].replace(" ", "").replace(",", ""))
    MENU_DISPLAY[clean_name] = display_name

    # Порция: сначала вес из названия, затем из цены ("/100 г"), иначе — порция
    if wm:
        MENU_UNITS[clean_name] = norm_unit(wm.group(1))
        if wm.group(2):
            MENU_UNIT2[clean_name] = norm_unit(wm.group(2))
    else:
        up = UNIT_PRICE_RE.search(price_raw)
        MENU_UNITS[clean_name] = norm_unit(up.group(1)) if up else "порция"

    # Вторая цена с "руб" — за кг/л
    if len(prices) > 1 and MENU_UNITS[clean_name] != "порция":
        MENU_KG[clean_name] = int(prices[1].replace(" ", "").replace(",", ""))

    # блюдо с ценой — тоже в свой раздел
    if current_section is None:
        MENU_SECTIONS.append(("Без раздела", []))
        current_section = "Без раздела"
    MENU_SECTIONS[-1][1].append(clean_name)

ALL_DISHES = list(MENU_PRICES) + MENU_NO_PRICE

print(f"[МЕНЮ] С ценой: {len(MENU_PRICES)}, без цены: {len(MENU_NO_PRICE)}, "
      f"разделов: {len(MENU_SECTIONS)}")

# Меню уезжает в n8n: печатать его будет Code-узел, модель только ставит флаг
MENU_PAYLOAD = [
    {"name": MENU_DISPLAY[k], "price": p, "unit": MENU_UNITS.get(k, "порция")}
    for k, p in MENU_PRICES.items()
] + [
    {"name": MENU_DISPLAY.get(n, n), "price": None, "unit": "порция"}
    for n in MENU_NO_PRICE
]

# Мгновенный ответ на просьбу о меню — без n8n и модели
MENU_ASK_RE = re.compile(
    r"меню|прайс|список\s+блюд|что\s+есть\s+у\s+вас|что\s+покушать|покушать"
    r"|поесть|перекусить|что\s+у\s+вас",
    re.IGNORECASE,
)

# Мгновенное приветствие — без модели, если в сообщении только привет
GREET_RE = re.compile(
    r"привет|здравствуй|добрый\s+день|добрый\s+вечер|доброе\s+утро"
    r"|салют|хай|hello|hi\b",
    re.IGNORECASE,
)

# Мгновенное прощание и благодарность — без модели
GOODBYE_RE = re.compile(
    r"до\s*свидан\w*|до\s*встреч\w*|\bпока\b|всего\s+добр\w*|спасибо|благодар\w*",
    re.IGNORECASE,
)

# Вопрос о цене доставки: «сколько стоит доставка», «доставка платная?»
DELIVERY_PRICE_RE = re.compile(
    r"достав.*(?:сколько|цена|стоит|стоимость|оплат|бесплатн|платн)"
    r"|(?:сколько|цена|стоит|стоимость|оплат|бесплатн|платн).*достав",
    re.IGNORECASE,
)

# Сброс заказа: «заново», «отмена», «сброс»
RESET_RE = re.compile(r"\b(заново|отмен\w*|сброс\w*)\b", re.IGNORECASE)

# Кому отправлять уведомления о заказах (user_id владельца в MAX)
OWNER_ID = os.getenv("MAXBOT_OWNER_ID", "168487520")

# Память заказа по каждому гостю.
# Корзина: {"cart": {"борщ...": {"qty": 2, "grams": 0.0}}, "total": 550,
#           "guest": имя, "user_id": id, "last_text": последнее сообщение}
# с флагом "await_contact": True — ждём адрес и телефон (доставка),
# с флагом "await_phone": True — ждём только телефон (самовывоз)
ORDERS: dict[str, dict] = {}

# chat_id диалогов, чтобы слать уведомления владельцу
CHATS: dict[str, str] = {}


# --- Вкладка «Заказы»: журнал всех заказов ресторана ---

ORDERS_SHEET_NAME = "Заказы"
ORDERS_HEADERS = ["Время", "№ заказа", "Тип", "Гость", "ID гостя",
                  "Телефон", "Адрес", "Позиции", "Сумма, ₽", "Статус"]

try:
    orders_sheet = book.worksheet(ORDERS_SHEET_NAME)
    print(f"[ЗАКАЗЫ] Вкладка «{ORDERS_SHEET_NAME}» найдена")
except gspread.WorksheetNotFound:
    orders_sheet = book.add_worksheet(ORDERS_SHEET_NAME, 100, len(ORDERS_HEADERS))
    orders_sheet.append_row(ORDERS_HEADERS)
    print(f"[ЗАКАЗЫ] Создана вкладка «{ORDERS_SHEET_NAME}» с заголовками")


def save_order_to_sheet(order: dict, method: str, address: str = "", phone: str = ""):
    """Записывает завершённый заказ на вкладку «Заказы».

    Сбой записи не блокирует работу бота: уведомление владельцу уйдёт
    в любом случае, а в консоли будет видна ошибка.
    """
    try:
        lines, total = render_cart(order.get("cart", {}))
        now = datetime.now()
        row = [
            now.strftime("%d.%m.%Y %H:%M"),
            now.strftime("%Y%m%d-%H%M") + "-" + str(order.get("user_id", "?"))[-4:],
            method,
            order.get("guest", "?"),
            order.get("user_id", "?"),
            phone,
            address or ("—" if method == "Самовывоз" else "не указан"),
            "; ".join(l.lstrip("• ").strip() for l in lines),
            total,
            "новый",
        ]
        orders_sheet.append_row(row)
        print(f"[ЗАКАЗЫ] Записан заказ {row[1]} на {total} ₽")
    except Exception as e:
        print(f"[ЗАКАЗЫ] Не удалось записать заказ: {type(e).__name__}: {e}")


# --- Нечёткий поиск блюда: «салат цезарь» → «цезарь с курицей» ---

STOP_WORDS = {"с", "и", "со", "из", "на", "в", "салат", "суп", "блюдо", "порция"}


def _build_word_counts() -> dict[str, int]:
    """Сколько блюд меню содержат каждое слово — для взвешивания совпадений."""
    counts: dict[str, int] = {}
    for dish in ALL_DISHES:
        for w in set(re.findall(r"[а-я]+", dish)):
            counts[w] = counts.get(w, 0) + 1
    return counts


WORD_COUNTS = _build_word_counts()


def matched_words(dish: str, tokens: set[str]) -> list[str]:
    """Слова блюда, которые есть в наборе токенов гостя (по 4 буквам)."""
    return [w for w in re.findall(r"[а-я]+", dish)
            if w not in STOP_WORDS
            and any(w[:4] == t[:4] for t in tokens)]


def find_best_match(query: str, min_score: float = 0.4):
    """Ищет блюдо меню, наиболее похожее на запрос гостя.

    Вес слова выше, если оно редкое в меню («цезарь» ценнее «салат»).
    Возвращает ключ блюда или None, если достойного совпадения нет.
    """
    qw = [w for w in re.findall(r"[а-я]+", norm(query)) if w not in STOP_WORDS]
    if not qw:
        return None
    best, best_score = None, 0.0
    for dish in ALL_DISHES:
        dw = set(re.findall(r"[а-я]+", dish))
        score = sum(1.0 / WORD_COUNTS.get(w, 1) for w in qw if w in dw) / len(qw)
        if score > best_score:
            best, best_score = dish, score
    return best if best_score >= min_score else None


def text_weights(text: str) -> list[tuple[int, float]]:
    """Все упоминания веса в тексте: [(позиция, граммы)]. «Полкило» → 500."""
    out = []
    for m in WEIGHT_TEXT_RE.finditer(text):
        val = float(m.group(1).replace(",", "."))
        if m.group(2).lower() in ("кг", "л"):
            val *= 1000
        out.append((m.start(), val))
    for m in POL_WEIGHT_RE.finditer(text):
        out.append((m.start(), 500.0))
    return out


def weight_near(low: str, dish: str, weights):
    """Вес в тексте рядом с упоминанием блюда («стейк из лосося 500 гр»).

    Возвращает граммы или None, если рядом с блюдом веса нет.
    """
    words = [w for w in re.findall(r"[а-я]+", dish) if w not in STOP_WORDS]
    if not words or not weights:
        return None
    m = re.search(r"\b" + words[0][:4] + r"[а-я]*", low)
    if not m:
        return None
    best = min(weights, key=lambda wt: abs(wt[0] - m.start()))
    if abs(best[0] - m.start()) < 60:
        return best[1]
    return None


def qty_before(low: str, pos: int):
    """Число перед блюдом на позиции pos: «два салата Мимоза» → 2.

    Между числом и блюдом допускается одно слово-категория. Если числа
    нет — возвращает None.
    """
    qm = QTY_BEFORE_RE.search(low[:pos].rstrip())
    if not qm:
        return None
    return QTY_WORDS.get(qm.group(1).lower()) if qm.group(1) else int(qm.group(2))


def qty_after(low: str, end_pos: int):
    """Число после упоминания блюда («долма 2 порции» → 2) или None."""
    m = QTY_AFTER_RE.match(low[end_pos:])
    if not m:
        return None
    return int(m.group(1)) if m.group(1) else QTY_WORDS.get(m.group(2).lower(), 1)


def text_scan_fallback(text: str, covered: set[str]):
    """Страховка от потерянных моделью блюд.

    Ищет в тексте гостя упоминания блюд меню, которых нет в заказе.
    Слово блюда считается найденным, если его первые 4 буквы встречаются
    в тексте («куриного» = «курицы») — так ловятся разговорные формы.

    Слово текста, которое уже «съело» покрытое блюдо («свинные» →
    колбаски свиные), блокирует кандидатов, совпадающих только через
    него: «шашлык из свинины» не подбирается к «колбаскам свинным».

    Неоднозначность не угадываем: если одним словом («креветки», «борщ»)
    называются несколько блюд, просим гостя уточнить.

    Возвращает (found, ambiguous):
    found — [(блюдо, количество, граммы|None)],
    ambiguous — [список блюд-кандидатов для уточнения].
    """
    low = norm(text)
    tset = set(re.findall(r"[а-я]+", low))
    weights = text_weights(low)

    # Префиксы слов, уже покрытые заказом: «свин» от колбасок свиных,
    # «колб» от слова «колбаски» — дальше по ним ничего не подбираем
    covered_prefixes: set[str] = set()
    for cdish in covered:
        covered_prefixes.update(w[:4] for w in matched_words(cdish, tset))

    scored: dict[str, list[str]] = {}
    for dish in ALL_DISHES:
        if dish in covered:
            continue
        mw = [w for w in matched_words(dish, tset)
              if w[:4] not in covered_prefixes]
        if mw:
            scored[dish] = mw

    # Группируем по самому редкому совпавшему слову — оно сильнее всех
    # отличает блюдо от соседей по меню
    groups: dict[str, list[str]] = {}
    for dish, mw in scored.items():
        strongest = min(mw, key=lambda w: WORD_COUNTS.get(w, 1))
        groups.setdefault(strongest, []).append(dish)

    found, ambiguous = [], []
    for _word, dishes in groups.items():
        if len(dishes) == 1:
            found.append(dishes[0])
            continue
        # несколько блюд с тем же словом: у кого совпало больше слов — тот и он
        best_n = max(len(scored[d]) for d in dishes)
        winners = [d for d in dishes if len(scored[d]) == best_n]
        if len(winners) == 1:
            found.append(winners[0])
        else:
            ambiguous.append(dishes)

    result = []
    for dish in found:
        words = [w for w in re.findall(r"[а-я]+", dish) if w not in STOP_WORDS]
        key_m = re.search(r"\b" + words[0][:4] + r"[а-я]*", low)
        qty, grams = None, None
        if key_m:
            qty = qty_before(low, key_m.start())
            if qty is None:
                qty = qty_after(low, key_m.end())
            if qty is None and weights:
                grams = weight_near(low, dish, weights)
        result.append((dish, qty or 1, grams))
    return result, ambiguous


def fix_model_qty(low: str, items: list):
    """Проверяет количества, которые прислала модель.

    «...салат оливье и два стейка» — модель может повесить «два» не на то
    блюдо. Сверяем с текстом: число должно стоять перед блюдом (через
    слово-категорию можно) или сразу после («долма 2 порции»), иначе
    количество сбрасываем в 1.

    Значения больше MAX_PLAUSIBLE_QTY не трогаем: это, скорее всего,
    вес в поле quantity («пол кило» → 500), их переведёт parse_item.
    """
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            q = int(item.get("quantity") or 1)
        except (TypeError, ValueError):
            q = 1
        if q <= 1 or q > MAX_PLAUSIBLE_QTY:
            continue
        name = norm(str(item.get("name", "")))
        words = [w for w in re.findall(r"[а-я]+", name) if w not in STOP_WORDS]
        if not words:
            continue
        m = re.search(r"\b" + words[0][:4] + r"[а-я]*", low)
        if not m:
            continue
        # Число перед блюдом главнее; если его нет — смотрим после
        # («долма 2 порции»). Если и там нет — модель угадала, сбрасываем
        real = qty_before(low, m.start())
        if real is None:
            real = qty_after(low, m.end())
        new_qty = max(1, real) if real else 1
        if new_qty != q:
            item["quantity"] = new_qty
            print(f"[СТРАХОВКА] количество «{name}»: модель сказала {q}, "
                  f"в тексте у блюда стоит {new_qty} — исправляю")


def format_menu() -> str:
    blocks = []
    for section, dishes in MENU_SECTIONS:
        lines = []
        for key in dishes:
            title = MENU_DISPLAY.get(key, key)
            if key in MENU_PRICES:
                lines.append(f"{title} — {MENU_PRICES[key]} ₽ ({MENU_UNITS.get(key, 'порция')})")
            else:
                lines.append(f"{title} — цену уточню при подтверждении")
        if lines:
            blocks.append(f"{section}:\n" + "\n".join(lines))
    if not blocks:
        # разделы в таблице не нашлись — показываем сплошным списком
        lines = [
            f"{m['name']} — {m['price']} ₽ ({m['unit']})" if m["price"] is not None
            else f"{m['name']} — цену уточню при подтверждении"
            for m in MENU_PAYLOAD
        ]
        return "Вот наше меню:\n\n" + "\n".join(lines) + "\n\nЧто бы вы хотели заказать?"
    return "Вот наше меню:\n\n" + "\n\n".join(blocks) + "\n\nЧто бы вы хотели заказать?"


def portion_grams(unit: str):
    """«350 г» → 350.0, «1 кг» → 1000.0, «порция» → None."""
    m = re.match(r"(\d+(?:[.,]\d+)?)\s*(г|кг|л|мл)$", unit or "")
    if not m:
        return None
    val = float(m.group(1).replace(",", "."))
    if m.group(2) in ("кг", "л"):
        val *= 1000
    return val


def parse_item(item, low: str = ""):
    """Приводит позицию к (название, количество порций, вес в граммах).

    Вес берётся из поля weight, из названия («шашлык 300 г», «полкило»)
    или из абсурдного quantity (500 порций = 500 граммов, см. страховку).
    Если рядом с блюдом в тексте гостя есть вес («полкило колбасок»,
    модель потеряла его) — вес берём из текста, а не из quantity.
    """
    if isinstance(item, dict):
        name = norm(str(item.get("name", ""))).strip()
        try:
            qty = int(item.get("quantity") or 0)
        except (TypeError, ValueError):
            qty = 0

        grams = None
        raw_weight = item.get("weight")
        if raw_weight not in (None, ""):
            try:
                # модель может прислать 300, "300" или "300 г"
                grams = float(str(raw_weight).replace(",", ".").split()[0])
            except (ValueError, IndexError):
                grams = None
        if grams is None:
            wm = WEIGHT_IN_NAME_RE.search(name)
            if wm:
                val = float(wm.group(1).replace(",", "."))
                if wm.group(2).lower() == "кг":
                    val *= 1000
                grams = val
                name = (name[:wm.start()] + name[wm.end():]).strip(" ,.:-")
            else:
                pm = POL_WEIGHT_RE.search(name)
                if pm:
                    grams = 500.0
                    name = (name[:pm.start()] + name[pm.end():]).strip(" ,.:-")

        # Абсурдное количество = модель записала вес в поле quantity
        if qty > MAX_PLAUSIBLE_QTY and grams is None:
            # приоритет — вес из текста гостя рядом с блюдом:
            # «полкило колбасок» с модельным quantity=100 → берём 500 г
            grams = float(qty)
            if low:
                words = [w for w in re.findall(r"[а-я]+", name) if w not in STOP_WORDS]
                if words:
                    km = re.search(r"\b" + words[0][:4] + r"[а-я]*", low)
                    if km:
                        tw = text_weights(low)
                        if tw:
                            best = min(tw, key=lambda wt: abs(wt[0] - km.start()))
                            if abs(best[0] - km.start()) < 60:
                                grams = best[1]
            qty = 1
            print(f"[СТРАХОВКА] quantity выглядит как граммы — считаю как вес ({grams:g} г)")

        if qty < 1:
            qty = 1
    else:
        name, qty, grams = str(item).strip().lower(), 1, None
    return name, qty, grams


def render_cart(cart: dict):
    """Строки заказа и сумма по корзине.

    Если у блюда есть килограммовая цена (MENU_KG), вес считается точным
    умножением «цена/кг × граммы/1000» без округления до порций.
    """
    lines = []
    total = 0
    for dish, info in cart.items():
        title = MENU_DISPLAY.get(dish, dish).capitalize()
        price = MENU_PRICES.get(dish)
        if price is None:
            lines.append(f"• {title} — цену уточню при подтверждении")
            continue
        unit = MENU_UNITS.get(dish, "порция")
        grams = info.get("grams") or 0
        qty = info.get("qty") or 0
        if grams:
            kg = MENU_KG.get(dish)
            if kg:
                amount = round(kg * grams / 1000)
                total += amount
                lines.append(f"• {title} — {grams:g} г = {amount} ₽")
            else:
                pg = portion_grams(unit)
                n = max(1, math.ceil(grams / pg)) if pg else 1
                total += price * n
                lines.append(f"• {title} — {grams:g} г = {price * n} ₽")
        elif qty > 1:
            total += price * qty
            lines.append(f"• {title} — {qty} × {unit} = {price * qty} ₽")
        else:
            total += price
            lines.append(f"• {title} — {price} ₽ / {unit}")
    return lines, total


def build_order_text(order: dict, method: str, address: str = "", phone: str = "") -> str:
    """Сводка заказа для владельца. Телефон печатается у любого типа
    заказа — он нужен для связи в обоих случаях; адрес — только при
    доставке."""
    lines, total = render_cart(order.get("cart", {}))
    out = [f"Новый заказ — {method}"]
    out.append(f"Гость: {order.get('guest', '?')} (id {order.get('user_id', '?')})")
    out.extend(lines)
    out.append(f"Итого: {total} ₽")
    if phone:
        out.append(f"Телефон: {phone}")
    if method == "Доставка":
        out.append(f"Адрес: {address or 'не указан'}")
    out.append(f"Время: {datetime.now().strftime('%d.%m.%Y %H:%M')}")
    return "\n".join(out)


async def finalize_order(order: dict, method: str, address: str = "", phone: str = ""):
    """Завершает заказ: запись на вкладку «Заказы» + уведомление владельцу."""
    save_order_to_sheet(order, method, address, phone)
    await notify_owner(build_order_text(order, method, address, phone))


async def notify_owner(text: str):
    """Отправляет сводку заказа владельцу в MAX через Bot API.

    Сначала берём закреплённый chat_id из .env (MAXBOT_OWNER_CHAT_ID) —
    он переживает перезапуски; память диалогов — запасной путь.
    """
    chat_id = os.getenv("MAXBOT_OWNER_CHAT_ID") or CHATS.get(OWNER_ID)
    token = os.getenv("MAXBOT_TOKEN")
    if not chat_id:
        print(f"[УВЕДОМЛЕНИЕ] Чат владельца ({OWNER_ID}) неизвестен. "
              f"Известные чаты: {list(CHATS)}. Проверьте MAXBOT_OWNER_CHAT_ID "
              "в .env или напишите боту со своего аккаунта")
        return
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"https://platform-api.max.ru/messages?chat_id={chat_id}",
                headers={"Authorization": token},
                json={"text": text},
            ) as resp:
                if resp.status != 200:
                    raw = await resp.text()
                    print(f"[УВЕДОМЛЕНИЕ] MAX API вернул {resp.status}: {raw[:300]}")
                else:
                    print(f"[УВЕДОМЛЕНИЕ] Отправлено владельцу:\n{text}")
    except Exception as e:
        print(f"[УВЕДОМЛЕНИЕ] Ошибка отправки: {type(e).__name__}: {e}")


bot = Bot(os.getenv("MAXBOT_TOKEN"))
dp = Dispatcher()


@dp.message_created(F.message.body.text)
async def echo(event: MessageCreated):
    # Предохранитель: любая непредвиденная ошибка не убивает бота,
    # гость получает запасной ответ, а мы — запись в консоль
    try:
        await handle_message(event)
    except Exception as e:
        print(f"[ОШИБКА] {type(e).__name__}: {e}")
        try:
            await event.message.answer("Что-то пошло не так, но я на месте! Напишите ещё раз 🙂")
        except Exception:
            pass  # даже ответить не вышло — но бот живёт и ждёт следующее сообщение


async def handle_message(event: MessageCreated):
    text = event.message.body.text
    sender = event.message.sender
    print(f"[ВХОДЯЩЕЕ] \nID: {event.from_user.user_id} {sender.first_name} {sender.last_name}: {text} ")

    user_key = str(event.from_user.user_id)
    # Нормализованный текст: нижний регистр + ё→е. Длина сохраняется,
    # поэтому позиции весов и блюд в нём совпадают с оригиналом
    t = norm(text)

    # Запоминаем chat_id диалога — чтобы слать уведомления владельцу
    chat_id = getattr(getattr(event.message, "recipient", None), "chat_id", None)
    if chat_id:
        CHATS[user_key] = str(chat_id)

    # Сброс заказа: «заново», «отмена» — начинаем с чистого листа
    if RESET_RE.search(t) and user_key in ORDERS:
        ORDERS.pop(user_key, None)
        answer = "Начинаем с чистого листа — что закажем?"
        print(f"[ОТВЕТ БОТА] {answer}")
        await event.message.answer(answer)
        return

    # Меню отвечаем мгновенно, без модели — она не нужна, чтобы перечислять 45 блюд
    if len(text) < 80 and MENU_ASK_RE.search(t):
        answer = format_menu()
        print(f"[ОТВЕТ БОТА] {answer}")
        await event.message.answer(answer)
        return

    # Приветствие и прощание без заказа: короткое вежливое сообщение —
    # без модели. Если в нём есть блюдо («спасибо, хочу борщ») — не мешаем
    if len(text) < 40 and (GREET_RE.search(t) or GOODBYE_RE.search(t)):
        clean = re.sub(r"привет|здравствуй|добрый\s+день|добрый\s+вечер"
                       r"|доброе\s+утро|салют|хай|hello|hi\b"
                       r"|до\s*свидан\w*|до\s*встреч\w*|\bпока\b|всего\s+добр\w*"
                       r"|спасибо|благодар\w*|[!,.?:\-()]",
                       "", t, flags=re.IGNORECASE).strip()
        if len(clean) < 3:
            if GREET_RE.search(t):
                answer = ("Здравствуйте! Рады видеть вас в «Рестик на Высокогорной» 🙂 "
                          "Напишите, что хотите заказать, или пришлём меню по слову «меню».")
            else:
                answer = ("Спасибо вам! Рады угостить 🙂 Возвращайтесь — "
                          "заказ приму в любое время.")
            print(f"[ОТВЕТ БОТА] {answer}")
            await event.message.answer(answer)
            return

    # Вопрос о цене доставки отвечаем сами — модели тут делать нечего:
    # сумма зависит от адреса, поэтому сразу просим адрес и телефон
    if DELIVERY_PRICE_RE.search(t) and len(text) < 150:
        pending_q = ORDERS.get(user_key)
        if pending_q:
            # заказ уже есть — сразу переводим на шаг «адрес и телефон»
            ORDERS[user_key] = {**pending_q, "await_contact": True}
            answer = ("Сумму доставки Наталья посчитает по вашему адресу. "
                      "Пришлите адрес и телефон — она перезвонит "
                      "и назовёт итоговую сумму заказа.")
        else:
            answer = ("Стоимость доставки зависит от адреса. Когда определитесь "
                      "с заказом, пришлите адрес и телефон — Наталья посчитает "
                      "доставку и перезвонит с итоговой суммой.")
        print(f"[ОТВЕТ БОТА] {answer}")
        await event.message.answer(answer)
        return

    # Память заказа: доставка/самовывоз и приём контактов — без модели.
    # «самов» ловит и опечатки («самовызов»)
    pending = ORDERS.get(user_key)
    if pending and len(text) < 150:
        # Шаг «ждём адрес и телефон» (доставка) — любое сообщение считаем
        # ответом гостя
        if pending.get("await_contact"):
            digits = re.sub(r"\D", "", text)
            # Мобильный номер — 10–11 цифр; короче считаем опечаткой
            if len(digits) >= 10:
                phone = digits[-11:] if len(digits) == 11 else digits
                # телефон из текста вычищаем, остальное считаем адресом.
                # Пробел и табуляция без \n: перенос строки не склеивает
                # номер дома с телефоном
                address = (pending.get("address")
                           or re.sub(r"\+?\d[\d \-()]{5,}", "", text).strip(" \n\t,;-")
                           or "не указан")
                ORDERS.pop(user_key, None)
                answer = (f"Заказ на {pending['total']} ₽ принят! Адрес и телефон получил — "
                          "передал Наталье, она перезвонит и подтвердит "
                          "итоговую сумму с доставкой.")
                print(f"[ОТВЕТ БОТА] {answer}")
                await event.message.answer(answer)
                await finalize_order(pending, "Доставка",
                                     address=address, phone=phone)
            else:
                # это адрес — сохраняем, ждём телефон
                pending["address"] = text
                answer = ("Адрес записала! Пришлите ещё телефон, чтобы Наталья "
                          "могла подтвердить заказ.")
                print(f"[ОТВЕТ БОТА] {answer}")
                await event.message.answer(answer)
            return

        # Шаг «ждём телефон» (самовывоз)
        if pending.get("await_phone"):
            digits = re.sub(r"\D", "", text)
            if len(digits) >= 10:
                phone = digits[-11:] if len(digits) == 11 else digits
                ORDERS.pop(user_key, None)
                answer = (f"Заказ на {pending['total']} ₽ принят! Номер записал — "
                          "передал Наталье, она перезвонит, когда будет готово.")
                print(f"[ОТВЕТ БОТА] {answer}")
                await event.message.answer(answer)
                await finalize_order(pending, "Самовывоз", phone=phone)
            else:
                if digits:
                    answer = ("Похоже, номер неполный — пришлите телефон целиком, "
                              "все 10–11 цифр, чтобы Наталья могла дозвониться.")
                else:
                    answer = ("Пришлите, пожалуйста, номер телефона — Наталья "
                              "перезвонит и подтвердит заказ.")
                print(f"[ОТВЕТ БОТА] {answer}")
                await event.message.answer(answer)
            return

        # Вопрос о цене доставки уже перехвачен выше — здесь только выбор
        asking_price = re.search(r"сколько|цена|стоит|стоимость|оплат", t)
        if "достав" in t and not asking_price:
            # Заказ не забываем — следующий шаг: ждём адрес и телефон
            ORDERS[user_key] = {**pending, "await_contact": True}
            answer = (f"Принято — доставка! Сумма {pending['total']} ₽. "
                      "Пришлите адрес и телефон — передам заказ Наталье "
                      "на подтверждение: 8 919 876-64-01")
            print(f"[ОТВЕТ БОТА] {answer}")
            await event.message.answer(answer)
            return
        if not asking_price and ("самов" in t or "заберу" in t or "с собой" in t):
            # Заказ не забываем — следующий шаг: ждём телефон для связи
            ORDERS[user_key] = {**pending, "await_phone": True}
            answer = (f"Принято — самовывоз! Сумма {pending['total']} ₽. "
                      "Пришлите номер телефона — Наталья перезвонит, "
                      "когда заказ будет готов: 8 919 876-64-01")
            print(f"[ОТВЕТ БОТА] {answer}")
            await event.message.answer(answer)
            return

    # Слово «доставка» без заказа в корзине — подсказка, а не поездка к модели
    if not pending and "достав" in t and len(text) < 80:
        answer = ("Сначала соберём заказ — напишите, что хотите, или пришлём "
                  "меню по слову «меню». А когда заказ будет готов, скажите "
                  "«доставка» или «самовывоз» 🙂")
        print(f"[ОТВЕТ БОТА] {answer}")
        await event.message.answer(answer)
        return

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                "https://161-104-53-79.sslip.io/webhook/maxbot",
                json={
                    "text": text,
                    "user_id": user_key,
                    "menu": MENU_PAYLOAD,
                },
                timeout=aiohttp.ClientTimeout(total=300),
            ) as resp:
                raw = await resp.text()
                print(f"[N8N RAW] HTTP {resp.status}: {raw[:500]}")
                data = await resp.json()
    except Exception as e:
        print(f"[ОШИБКА N8N] {type(e).__name__}: {e}")
        await event.message.answer("Секунду, техническая пауза — попробуйте ещё раз.")
        return

    items = data.get("items", [])

    if items:
        # Проверяем количества модели: «два» должно стоять перед блюдом
        # (через слово-категорию можно) или сразу после («долма 2 порции»).
        # Большие значения не трогаем — их разберёт parse_item
        fix_model_qty(t, items)
        weights = text_weights(t)

        # Разрешаем каждую позицию к блюду меню (прямо или нечётко)
        new_entries = []
        not_found = []
        for item in items:
            name, qty, grams = parse_item(item, low=t)
            if name in MENU_PRICES or name in MENU_NO_PRICE:
                dish = name
            else:
                resolved = find_best_match(name)
                if resolved:
                    dish = resolved
                else:
                    not_found.append(name)
                    continue
            # Вес из текста гостя: модель часто игнорирует «500 гр».
            # Применяем, только если модель свой вес не прислала
            if grams is None:
                g = weight_near(t, dish, weights)
                if g:
                    grams = g
                    print(f"[СТРАХОВКА] вес «{grams:g} г» взят из текста гостя для «{dish}»")
            new_entries.append((dish, qty, grams))

        # Страховка: модель потеряла упомянутое блюдо — ищем в тексте сами.
        # covered — уже разрешённые блюда: их слова блокируют кандидатов
        covered = {d for d, _, _ in new_entries}
        extra, ambiguous = text_scan_fallback(t, covered)
        if extra:
            print(f"[СТРАХОВКА] Модель потеряла блюда, добавил по тексту гостя: "
                  f"{[d for d, _, _ in extra]}")
        new_entries.extend(extra)

        # Корзина: добавляем к существующему заказу или начинаем новый.
        # Пока бот ждёт контакты (адрес/телефон) — к корзине не добавляем
        prev = ORDERS.get(user_key)
        merged = bool(prev and not prev.get("await_contact")
                      and not prev.get("await_phone") and prev.get("cart"))
        cart = {d: dict(info) for d, info in prev["cart"].items()} if merged else {}

        # Гость повторил то же сообщение — не дублируем корзину
        if merged and prev.get("last_text") == t.strip():
            lines, total = render_cart(cart)
            answer = ("Это я уже добавил 🙂 Текущий заказ:\n" + "\n".join(lines)
                      + f"\n\nИтого: {total} ₽\nНужна доставка или самовывоз?")
            print(f"[ОТВЕТ БОТА] {answer}")
            await event.message.answer(answer)
            return

        for dish, qty, grams in new_entries:
            slot = cart.setdefault(dish, {"qty": 0, "grams": 0.0})
            if grams:
                # вес умножаем на количество, если гость указал и то и другое
                slot["grams"] += grams * (qty if qty > 1 else 1)
            else:
                slot["qty"] += qty

        lines, total = render_cart(cart)
        answer = ("Добавил к вашему заказу:\n" if merged else "Ваш заказ:\n") + "\n".join(lines)
        if not_found:
            answer += "\n\nНе нашёл в меню: " + ", ".join(n.capitalize() for n in not_found)
        if ambiguous:
            opts = []
            for group in ambiguous:
                names = [MENU_DISPLAY.get(d, d) for d in group]
                opts.append(" или ".join(names))
            answer += ("\n\nВ меню несколько похожих позиций — уточните, какую добавить: "
                       + "; ".join(opts))
        answer += f"\n\nИтого: {total} ₽\nНужна доставка или самовывоз?"

        # Запоминаем корзину: следующее «доставка/самовывоз» обработаем сами
        ORDERS[user_key] = {
            "cart": cart,
            "total": total,
            "guest": f"{sender.first_name or ''} {sender.last_name or ''}".strip(),
            "user_id": user_key,
            "last_text": t.strip(),
        }
    else:
        answer = data.get("response", "Напишите, что хотите заказать 🙂")
        # Страховка от срыва модели в показ меню:
        # — короткий ответ со словом «меню» («Конечно! Вот наше меню:»)
        # — любой многострочный ответ с ценами (модель вывалила меню сама)
        if re.search(r"меню", answer, re.IGNORECASE) and len(answer) < 100:
            answer = ("Полное меню пришлю по слову «меню» 🙂 А пока напишите, "
                      "что хотите заказать — подскажу цены и посчитаю.")
        elif "\n" in answer and "₽" in answer:
            answer = ("Полное меню пришлю по слову «меню» 🙂 А пока напишите, "
                      "что хотите заказать — подскажу цены и посчитаю.")

    print(f"[ОТВЕТ БОТА] {answer}")
    await event.message.answer(answer)


async def main():
    await dp.start_polling(bot)

if __name__ == '__main__':
    asyncio.run(main())
