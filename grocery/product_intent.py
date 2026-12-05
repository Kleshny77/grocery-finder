"""Conservative relevance rules for bare commodity queries, without model calls."""
import re

_BERRY_DESSERTS = (
    r"шоколад|зефир|мармелад|драже|леден|жеват|сироп|топпинг|топинг|"
    r"йогурт|кисломолоч|творог|творож|сырок|маршмеллоу|конфитюр|цукат|"
    r"основа для напит|кукурузн|\bморс|\bсок"
)

_COMMODITIES = (
    (r"яйц[ао]", r"яйц[ао]", r"шоколад|кондитер|сюрприз|драже|конфет|мармелад|печень|ликер|лапш|майонез|салат|пирог|сэндвич|с[эе]ндвич|бутерброд|сухой|порошок|^(?:белок|желток|меланж)\b"),
    (r"яблок[оиа]", r"яблок(?:о|и|а|ов)?", ""),
    (r"банан[ыа]?", r"банан(?:ы|а|ов)?", ""),
    (r"огур(?:ец|цы|ца)", r"(?:огур(?:ец|цы|ца|цов|чик|чики)|корнишоны)", ""),
    (r"(?:томат|помидор)[ыа]?", r"(?:томат|помидор)(?:ы|а|ов)?", ""),
    (r"пшен(?:о|а|у|ом|е)|пшенная крупа|крупа пшенная",
     r"пшен(?:о|а|у|ом|е)|пшенн(?:ая|ой|ую)", r"\bмук[аиуе]\b"),
    (r"куриное филе|филе (?:куриное|курицы|цыпленка)",
     r"курино(?:е|го)\s+филе|филе\s+(?:из\s+)?(?:(?:грудки|бедра)\s+)?(?:курино(?:е|й|го)|курицы|цыпленка)",
     r"\b(?:лист(?:ы|ов)?|приправ[аы]|маринад|наггетс[ы]?|ромштекс|ветчина|колбаса|котлет[аы]|рулет|паштет)\b"),
    (r"креветк[аи]", r"креветк(?:а|и|у|ой|ами)?|креветок", r"приправ|паштет|риет|фиш-мусс|крем-фиш|лапш|дамплинг|спринг-ролл"),
    (r"тунец", r"тунец|тунца", r"паштет|риет|лапш|ролл|сэндвич|с[эе]ндвич|бутерброд"),
    (r"клубник[аи]", r"клубник(?:а|и|у|ой)", _BERRY_DESSERTS),
    (r"малин[аи]", r"малин(?:а|ы|у|ой)", _BERRY_DESSERTS),
    (r"вишн[яи]", r"вишн(?:я|и|ю|ей)", _BERRY_DESSERTS),
    (r"черник[аи]", r"черник(?:а|и|у|ой)", _BERRY_DESSERTS),
    (r"голубик[аи]", r"голубик(?:а|и|у|ой)", _BERRY_DESSERTS),
)
_DERIVED_FOOD = re.compile(
    r"\b(?:сок|соки|нектар|напиток|пюре|паста|соус|кетчуп|аджика|лечо|салат|суп|"
    r"йогурт|биойогурт|творог|творожок|сыр|кефир|каша|мюсли|хлопья|батончик|конфеты|"
    r"шоколад|мармелад|мороженое|сорбет|смузи|джем|повидло|варенье|начинка|"
    r"печенье|вафли|пирог|чипсы|сушки|сухофрукты|коктейль|десерт|сидр|кисель|компот|макароны)\b|"
    r"\bсушен|\bвялен|со вкусом|с ароматом|фруктовые кусочки|продукт молочный|"
    r"сгущен|\bпассата\b|\bпротерт|\bассорти\b"
)


_SWEET_POTATO = re.compile(r"(?:батат(?:а|у|ом|е|ы|ов|ам|ами|ах)?|"
                           r"сладк(?:ий|ого|ому|им|ом)\s+картофел(?:ь|я|ю|ем|е))")
_IDENTIFIER = re.compile(r"(?:(артикул|sku|штрихкод|штрих-код|gtin)\s*[№:#]?\s*)?([0-9]{2,14})",
                         re.IGNORECASE)


def is_sweet_potato_query(query):
    return bool(_SWEET_POTATO.fullmatch(query.strip().lower().replace('ё', 'е')))


def identifier_query(query):
    if not (match := _IDENTIFIER.fullmatch(query.strip())):
        return None
    prefix, value = match.groups()
    if prefix is None:
        return 'numeric', value
    return ('gtin' if prefix.lower() in {'штрихкод', 'штрих-код', 'gtin'} else 'sku'), value


def sweet_potato_substitution(title, query):
    if not is_sweet_potato_query(query) or _DERIVED_FOOD.search(title):
        return False
    if commodity_relevance(title, query) is not False:
        return False
    return bool(re.search(r"\bкартофел(?:ь|я)\b|\bтыква\b.*\bбаттернат\b", title))



def commodity_relevance(title: str, query: str) -> bool | None:
    """None leaves a specific/unknown query to the normal matcher.

    Whole canned cucumbers/tomatoes still qualify; juices, sauces and flavoured
    products don't. Explicit requests for those products bypass this shortcut.
    Inputs are cleaned, lower-case and have ё normalized to е by the caller.
    """
    if is_sweet_potato_query(query):
        if _DERIVED_FOOD.search(title) or re.search(r"\b(?:фри|снеки|приправа|тыква|баттернат)\b", title):
            return False
        return any(_SWEET_POTATO.fullmatch(m[0]) for m in re.finditer(
            r"\b(?:батат[а-я]*|сладк[а-я]+\s+картофел[а-я]*)\b", title))
    for query_pattern, noun, exclusions in _COMMODITIES:
        if not re.fullmatch(query_pattern, query):
            continue
        if not re.search(r"\b(?:" + noun + r")\b", title):
            return False
        if _DERIVED_FOOD.search(title) or (exclusions and re.search(exclusions, title)):
            return False
        return True
    return None
