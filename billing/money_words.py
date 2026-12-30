"""Русская запись уже рассчитанной денежной суммы (без округления)."""
from decimal import Decimal

from .pricing import BillingError

_ONES = ("", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять")
_FEMININE_ONES = ("", "одна", "две", *_ONES[3:])
_TEENS = ("десять", "одиннадцать", "двенадцать", "тринадцать", "четырнадцать",
          "пятнадцать", "шестнадцать", "семнадцать", "восемнадцать", "девятнадцать")
_TENS = ("", "", "двадцать", "тридцать", "сорок", "пятьдесят", "шестьдесят",
         "семьдесят", "восемьдесят", "девяносто")
_HUNDREDS = ("", "сто", "двести", "триста", "четыреста", "пятьсот", "шестьсот",
             "семьсот", "восемьсот", "девятьсот")

# Названия групп по степени 1000, начиная с рублей. Женский род — у тысяч.
_SCALES = (
    ("рубль", "рубля", "рублей"),
    ("тысяча", "тысячи", "тысяч"),
    ("миллион", "миллиона", "миллионов"),
    ("миллиард", "миллиарда", "миллиардов"),
    ("триллион", "триллиона", "триллионов"),
    ("квадриллион", "квадриллиона", "квадриллионов"),
    ("квинтиллион", "квинтиллиона", "квинтиллионов"),
    ("секстиллион", "секстиллиона", "секстиллионов"),
    ("септиллион", "септиллиона", "септиллионов"),
    ("октиллион", "октиллиона", "октиллионов"),
    ("нониллион", "нониллиона", "нониллионов"),
    ("дециллион", "дециллиона", "дециллионов"),
)
_KOPECKS = ("копейка", "копейки", "копеек")


def _form(number, forms):
    if 11 <= number % 100 <= 14:
        return forms[2]
    last = number % 10
    return forms[0] if last == 1 else forms[1] if 2 <= last <= 4 else forms[2]


def _triplet(number, *, feminine=False):
    hundreds, rest = divmod(number, 100)
    yield _HUNDREDS[hundreds]
    if 10 <= rest < 20:
        yield _TEENS[rest - 10]
    else:
        tens, ones = divmod(rest, 10)
        yield _TENS[tens]
        yield (_FEMININE_ONES if feminine else _ONES)[ones]


def _rubles(number):
    groups = []
    whole = number
    for scale, names in enumerate(_SCALES):
        whole, value = divmod(whole, 1000)
        if value:
            words = list(_triplet(value, feminine=scale == 1))
            if scale:
                words.append(_form(value, names))
            groups.append(words)
        if not whole:
            break
    words = [word for group in reversed(groups) for word in group if word] or ["ноль"]
    words.append(_form(number, _SCALES[0]))
    return words


def amount_words(amount: Decimal | int) -> str:
    """Целые рубли прописью, копейки двумя цифрами, с точным склонением.

    Рендерер принимает уже вычисленный итог. Нельзя округлять повторно или
    терять точность из-за контекста Decimal при умножении суммы на 100.
    Допустимый модуль суммы — меньше 10^36 руб. (до дециллионов включительно).
    """
    if type(amount) is int:
        amount = Decimal(amount)
    if not isinstance(amount, Decimal) or not amount.is_finite():
        raise BillingError("Некорректная сумма для записи прописью.")
    sign, digits, exponent = amount.as_tuple()
    if amount.is_zero():
        rubles = kopecks = 0
        sign = 0
    else:
        if amount.adjusted() >= len(_SCALES) * 3:
            raise BillingError("Сумма превышает поддерживаемый диапазон записи прописью.")
        shift = exponent + 2
        if shift < 0:  # дробь мельче копейки: принимаем только лишние конечные нули
            drop = -shift
            if drop > len(digits) or any(digits[-drop:]):
                raise BillingError("Сумма для записи прописью должна быть кратна копейке.")
            digits = digits[:-drop]
            shift = 0
        cents = int("".join(map(str, digits))) * 10**shift
        rubles, kopecks = divmod(cents, 100)
    words = (["минус"] if sign else []) + _rubles(rubles)
    words.extend((f"{kopecks:02d}", _form(kopecks, _KOPECKS)))
    return " ".join(words).capitalize()
