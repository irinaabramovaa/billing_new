import argparse
from contextlib import nullcontext
import os
from pathlib import Path

import uvicorn
from pydantic import ValidationError

from billing.demo import sandbox
from billing.models import Profile, Rule, profiles
from billing.repository import ROOT
from billing.web import create_app


def _format_profile_error(exc: ValidationError) -> str:
    """Показываем первую ошибку без значений, ключей словарей и текста валидаторов."""
    error = exc.errors(include_input=False, include_context=False, include_url=False)[0]
    loc = error["loc"]
    field = "профиль"
    # В пути <клиент>.<поле> и rules.<услуга>.<поле> оба ключа произвольны.
    if len(loc) > 1 and loc[1] in Profile.model_fields:
        field = loc[1]
        if field == "rules" and len(loc) > 3 and loc[3] in Rule.model_fields:
            field += "." + loc[3]
    reason = {
        "json_invalid": "некорректный JSON",
        "missing": "отсутствует обязательное поле",
        "extra_forbidden": "неизвестное поле",
        "dict_type": "ожидается объект",
        "list_type": "ожидается список",
        "string_type": "ожидается строка",
        "literal_error": "недопустимый вариант",
        "too_short": "слишком мало элементов",
    }.get(error["type"], "недопустимое значение")
    return f"Ошибка проверки файла профилей ({field}) — {reason}."


def _profile_error(exc: ValidationError) -> str:
    # Если невозможно безопасно разобрать ValidationError, не печатаем исходное
    # исключение или его цепочку (там могут быть метки и значения профиля).
    try:
        return _format_profile_error(exc)
    except Exception:
        return "Ошибка проверки файла профилей — внутренняя ошибка диагностики."


def main():
    parser = argparse.ArgumentParser(description="Локальный биллинг авиационных сообщений")
    parser.add_argument("--live", action="store_true", help="Чтение из BILLING_DSN вместо учебной базы")
    parser.add_argument("--profiles", type=Path, default=ROOT / "profiles.local.json")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    if args.live and not os.getenv("BILLING_DSN"):
        parser.error("Для рабочей базы задайте BILLING_DSN.")
    error = None
    try:
        rules = profiles(args.profiles if args.live else ROOT / "profiles.demo.json")
    except ValidationError as exc:
        error = _profile_error(exc)
    except FileNotFoundError:
        error = "Файл профилей не найден."
    except PermissionError:
        error = "Нет доступа к файлу профилей."
    except OSError:
        error = "Ошибка чтения файла профилей."
    except UnicodeError:
        error = "Некорректная кодировка файла профилей."
    except Exception:
        # В Pydantic не все ошибки пользовательского валидатора становятся
        # ValidationError (например, TypeError). Не выпускаем traceback с данными
        # профиля. Исключения управления процессом не перехватываются.
        error = "Не удалось проверить файл профилей — внутренняя ошибка."
    if error:
        # SystemExit не должен наследовать исходное исключение с данными профиля.
        parser.error(error)
    mode = nullcontext(os.environ["BILLING_DSN"]) if args.live else sandbox()
    with mode as dsn:
        uvicorn.run(create_app(dsn, rules, not args.live), host="127.0.0.1",
                    port=args.port, access_log=False, proxy_headers=False)


if __name__ == "__main__":
    main()
