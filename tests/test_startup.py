"""Диагностика запуска на синтетических профилях, без сервера и БД."""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
import json
import sys
import traceback
from unittest import TestCase
from unittest.mock import patch

import main


class Startup(TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "argv", ["main.py"]))
        self.read = self.enterContext(patch.object(main.Path, "read_bytes"))
        self.sandbox = self.enterContext(patch.object(main, "sandbox"))
        self.create_app = self.enterContext(patch.object(main, "create_app"))
        self.server = self.enterContext(patch.object(main.uvicorn, "run"))

    def assert_rejected(self, expected):
        stderr, stdout = StringIO(), StringIO()
        with redirect_stderr(stderr), redirect_stdout(stdout), self.assertNoLogs(level="DEBUG"):
            with self.assertRaises(SystemExit) as caught:
                main.main()
        self.assertEqual(caught.exception.code, 2)
        self.assertIsNone(caught.exception.__context__)
        self.assertIsNone(caught.exception.__cause__)
        self.assertIn(expected, stderr.getvalue())
        self.assertEqual(stdout.getvalue(), "")
        self.assertNotIn("PRIVATE", stderr.getvalue() + stdout.getvalue() +
                         "".join(traceback.format_exception(caught.exception)))
        self.sandbox.assert_not_called()
        self.create_app.assert_not_called()
        self.server.assert_not_called()

    def test_valid_demo_stays_local(self):
        self.read.return_value = b'{"C1":{"rules":{"FEE":{"kind":"fixed"}}}}'
        self.sandbox.return_value = nullcontext("PRIVATE_DSN")
        main.main()
        self.sandbox.assert_called_once_with()
        dsn, rules, demo = self.create_app.call_args.args
        self.assertEqual(dsn, "PRIVATE_DSN")
        self.assertEqual(rules["C1"].rules["FEE"].kind, "fixed")
        self.assertTrue(demo)
        self.server.assert_called_once_with(self.create_app.return_value, host="127.0.0.1",
                                            port=8766, access_log=False, proxy_headers=False)

    def test_profile_validation(self):
        for fields, expected in [
            ({}, "(rules) — отсутствует обязательное поле"),
            ({"rules": {}}, "(rules) — слишком мало элементов"),
            ({"rules": {"PRIVATE_SERVICE": {"kind": "PRIVATE_KIND"}}},
             "(rules.kind) — недопустимый вариант"),
            ({"rules": {"PRIVATE_SERVICE": {"kind": "fixed", "calculator": "PRIVATE_METHOD"}}},
             "(профиль) — недопустимое значение"),
            ({"rules": {"PRIVATE_SERVICE": {"kind": "fixed", "PRIVATE_KEY": "PRIVATE_VALUE"}}},
             "(rules) — неизвестное поле"),
            ({"payer_aliases": "PRIVATE_LABEL"}, "(payer_aliases) — ожидается список"),
            ({"payer_aliases": [{"PRIVATE_KEY": "PRIVATE_LABEL"}]}, "(payer_aliases) — ожидается строка"),
            ({"calculator": "PRIVATE_METHOD", "rules": {"PRIVATE_SERVICE": {"kind": "fixed"}}},
             "(профиль) — недопустимое значение"),
            ({"rules": {"PRIVATE_SERVICE": {"kind": "fixed", "parameters": {"PRIVATE_KEY": "PRIVATE_VALUE"}}}},
             "(профиль) — недопустимое значение"),
            ({"rules": {"PRIVATE_SERVICE": {"kind": "symbols", "gateway": "PRIVATE_ADDRESS"}}},
             "(rules) — недопустимое значение"),
        ]:
            with self.subTest(expected=expected):
                profile = {"payer_aliases": ["PRIVATE_LABEL"], **fields}
                self.read.return_value = json.dumps({"PRIVATE_CLIENT": profile}).encode()
                self.assert_rejected(expected)

    def test_invalid_json(self):
        self.read.return_value = b'{"PRIVATE_CLIENT": "PRIVATE_LABEL"'
        self.assert_rejected("некорректный JSON")

    def test_invalid_encoding_and_surrogate(self):
        for blob in (b'{"PRIVATE_CLIENT": "PRIVATE_ALIAS\xff"}',
                     b'{"PRIVATE\xff": {}}',
                     b'{"PRIVATE_CLIENT": {"payer_aliases": ["\\ud800PRIVATE_ALIAS"]}}'):
            with self.subTest():
                self.read.return_value = blob
                self.assert_rejected("некорректный JSON")

    def test_unhandled_validator_errors_stay_private(self):
        # TypeError (в отличие от ValueError) Pydantic обычно не превращает
        # в ValidationError. Проверяем реально вызываемый валидатор Profile.
        self.read.return_value = b'{"PRIVATE_CLIENT":{"rules":{"PRIVATE_SERVICE":{"kind":"fixed"}}}}'
        for exc in (TypeError("PRIVATE_ALIAS"), RuntimeError("PRIVATE_VALUE")):
            with self.subTest(error_type=type(exc).__name__):
                with patch("billing.models.resolve", side_effect=exc):
                    self.assert_rejected("внутренняя ошибка")

    def test_failure_of_diagnostic_formatter_stays_private(self):
        self.read.return_value = b'{"PRIVATE_CLIENT": {}}'
        with patch.object(main, "_format_profile_error", side_effect=RuntimeError("PRIVATE_LABEL")):
            self.assert_rejected("внутренняя ошибка диагностики")

    def test_read_errors(self):
        for cls, expected in [
            (FileNotFoundError, "Файл профилей не найден"),
            (PermissionError, "Нет доступа к файлу профилей"),
            (OSError, "Ошибка чтения файла профилей"),
            (UnicodeError, "Некорректная кодировка файла профилей"),
        ]:
            with self.subTest(cls=cls):
                self.read.side_effect = cls(None, "PRIVATE_SECRET", "PRIVATE_PATH")
                self.assert_rejected(expected)
