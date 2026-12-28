"""A secret under a typed name or a sigil is redacted (#721, #722)."""

from __future__ import annotations

import time

import pytest

from mimry.scanner import indexable_bytes
from mimry.security import contains_sensitive_text, redact_sensitive_text

CANARY = "tomato" + "canary42"


@pytest.mark.parametrize(
    "line",
    [
        'Dim apiKey As String = "{}"',
        'Property Password As System.String = "{}"',
        'Sub Go(Optional password As String = "{}", x As Integer)',
        'Dim password As String * 20 = "{}"',
        'Dim password() As String = {{"a", "{}"}}',
        'Dim password As String = "ab""{}"',
        'Dim password As String = "ab" & sep & "{}"',
        'Dim password As String = _\n    "{}"',
        'Dim password As String = "ab\n{}"',
        'Dim password As String = "{}\\"',
        'Dim token$ = "{}"',
        'New Login With {{.User = "a", .Password = "{}"}}',
        'struct login x = {{ .password = "{}" }};',
        'char password[] = "{}";',
        'const char *password = "{}";',
        'var password string = "{}"',
        "var password string = `{}`",
        'const PASSWORD: &\'static str = "{}";',
        "DECLARE @password varchar(50) = '{}'",
        "DECLARE @password AS nvarchar(max) = N'{}'",
        "SET @password = '{}'",
        "@password = '{}'",
        'public string Password {{ get; set; }} = "{}";',
        '[string]$password = "{}"',
        'private apiKey: string = "{}";',
        "static readonly password: string | null = '{}';",
        "class A {{ private token?: Map<string, X>[] = '{}' }}",
        'std::string dbPassword = "{}";',
        'const std::wstring dbPassword = L"{}";',
        'std::string dbPassword("{}");',
        'std::string dbPassword{{"{}"}};',
        'optional string password = 1 [default = "{}"];',
        'string password = 1 [deprecated = true, (my.default) = "{}"];',
    ],
)
def test_a_typed_secret_is_found_and_redacted(line):
    text = line.format(CANARY)
    assert contains_sensitive_text(text, code=True)

    redacted = redact_sensitive_text(text)

    assert CANARY not in redacted
    assert redacted.count("\n") == text.count("\n")
    assert not contains_sensitive_text(redacted, code=True)


@pytest.mark.parametrize(
    "line",
    [
        "Dim password As String",
        "Function Check(password As String) As Boolean",
        "Dim token As CancellationToken = Nothing",
        "Dim password As String = txtPassword.Text",
        'Dim password As String = ""',
        'Const PasswordField As String = "password"',
        'If password = "" Then',
        "var token string",
        'var password string = os.Getenv("APP_PASSWORD")',
        "SELECT token AS t FROM logins",
        "private apiKey: string;",
        "private password: string = this.form.value;",
        'private kind: string = "password";',
        "std::string password = readPassword();",
        "optional string password = 1;",
    ],
)
def test_code_without_a_secret_is_left_alone(line):
    assert not contains_sensitive_text(line, code=True)
    assert redact_sensitive_text(line) == line


@pytest.mark.parametrize("ending", ["2", "10", "_2"])
def test_a_numbered_name_is_still_a_credential(ending):
    text = f'password{ending} = "{CANARY}"'
    assert contains_sensitive_text(text, code=True)
    assert CANARY not in redact_sensitive_text(text)
    assert not contains_sensitive_text('auth0 = "tomato"', code=True)


def test_a_vb_file_is_indexed_without_its_secret(tmp_path):
    path = tmp_path / "Module1.vb"
    path.write_text(
        f'Module Pay\n  Dim apiKey As String = "{CANARY}"\n  Sub Pay()\n  End Sub\nEnd Module\n',
        encoding="utf-8",
    )

    stored = indexable_bytes(path, path.read_bytes()).decode("utf-8")

    assert CANARY not in stored
    assert "Sub Pay()" in stored


@pytest.mark.parametrize(
    ("head", "unit"),
    [
        ("password As ", "a."),
        ('@password = "', "\\"),
        ('@password = "a"', ' & "a"'),
        ('@password = "a"', " & a"),
        ("password", " "),
        ("", "*a"),
        ("password[", "a"),
        ("@password = ", "\n "),
    ],
)
def test_long_lines_are_judged_in_linear_time(head, unit):
    text = head + unit * (65536 // len(unit))
    # CPU time, not wall time: a busy machine is not a complexity bug.
    started = time.process_time()
    contains_sensitive_text(text, code=True)
    redact_sensitive_text(text)
    assert time.process_time() - started < 3.0
