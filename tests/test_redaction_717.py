"""Redacting a value must not cost a code file its structure (#717)."""

from __future__ import annotations

import ast
import json

import pytest

from mimry.scanner import adapt, indexable_bytes
from mimry.security import redact_sensitive_text

CANARY = "tomato" + "canary42"


@pytest.mark.parametrize(
    "text",
    [
        'd = {\n    "CLIENT_SECRET": self.CLIENT_SECRET,\n    "n": 1,\n}\n',
        "login(\n    password=password,\n    n=1,\n)\n",
        "login(\n    password=password,  \n    n=1,\n)\n",
    ],
)
def test_a_comma_that_ends_the_line_stays(text):
    redacted = redact_sensitive_text(text)
    assert "[REDACTED]" in redacted
    ast.parse(redacted)


def test_a_comma_inside_a_value_goes_with_it():
    for text in (f"PASSWORD=a,{CANARY}\n", f"PASSWORD=a, {CANARY},\n"):
        assert CANARY not in redact_sensitive_text(text)


# Redacted line by line, the condition no longer parses.
OVER_LINES = f"""from app.store import load


class Auth(Base):
    def sign_in(self, form):
        password = (
            form["password"] if form.get("mode") == "{CANARY}"
            else {CANARY}(form, "{CANARY}")
        )
        return load(password)
"""


def test_structure_comes_from_the_file_without_what_was_redacted(tmp_path):
    path = tmp_path / "auth.py"
    path.write_text(OVER_LINES, encoding="utf-8")
    with pytest.raises(SyntaxError):
        ast.parse(indexable_bytes(path, path.read_bytes()).decode("utf-8"))

    result = adapt(path, tmp_path)

    stored = json.dumps(result, default=str)
    assert '"load"' in stored
    assert "app.store" in stored
    assert '"Base"' in stored
    assert "parse_error" not in stored
    assert CANARY not in stored


def test_a_file_that_never_parsed_is_still_a_parse_error(tmp_path):
    path = tmp_path / "auth.py"
    path.write_text(OVER_LINES + "def broken(:\n", encoding="utf-8")

    stored = json.dumps(adapt(path, tmp_path), default=str)

    assert "parse_error:SyntaxError" in stored
    assert CANARY not in stored
