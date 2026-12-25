from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from mimry.core.languages import extract
from mimry.core.resolve import resolve_imports

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ".github/workflows/ci.yml"


def _links(body: str, path: str = WORKFLOW) -> list[tuple[str, int]]:
    """(module, line) of each import the workflow file yields."""
    source = textwrap.dedent(body).lstrip("\n")
    result = extract(path, source)
    return [(row["module"], row["line"]) for row in result["imports"]]


def _steps(*lines: str) -> str:
    """A one-job workflow whose steps are the given YAML lines."""
    body = "\n".join(f"      {line}" if line else "" for line in lines)
    return f"on: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n{body}\n"


# Each case: a workflow body and the (module, line) links it must yield.
RUN_FORMS = [
    pytest.param(
        _steps("- run: ./scripts/release.sh"), [("scripts/release.sh", 6)], id="dot-slash"
    ),
    pytest.param(_steps("- run: scripts/x.sh --flag"), [("scripts/x.sh", 6)], id="command-path"),
    pytest.param(_steps('- run: "./scripts/quoted.sh"'), [("scripts/quoted.sh", 6)], id="quoted"),
    pytest.param(_steps("- run: python scripts/a.py"), [("scripts/a.py", 6)], id="python"),
    pytest.param(
        _steps("- run: python3.12 scripts/a.py"), [("scripts/a.py", 6)], id="python-version"
    ),
    pytest.param(_steps("- run: python -u scripts/a.py"), [("scripts/a.py", 6)], id="option"),
    pytest.param(_steps("- run: uv run python scripts/a.py"), [("scripts/a.py", 6)], id="uv-run"),
    pytest.param(_steps("- run: uv run scripts/a.py"), [("scripts/a.py", 6)], id="uv-run-path"),
    pytest.param(_steps("- run: uv run pytest tests/test_a.py"), [], id="uv-run-tool"),
    pytest.param(_steps("- run: sudo bash scripts/x.sh"), [("scripts/x.sh", 6)], id="sudo"),
    pytest.param(_steps("- run: xvfb-run node t.js"), [("t.js", 6)], id="xvfb-run"),
    pytest.param(_steps("- run: python -m a.b"), [("a/b.py", 6)], id="python-module"),
    pytest.param(_steps("- run: source scripts/env.sh"), [("scripts/env.sh", 6)], id="source"),
    pytest.param(_steps("- run: . scripts/env.sh"), [("scripts/env.sh", 6)], id="dot-source"),
    pytest.param(_steps('- run: python -c "print(1)"'), [], id="inline-python"),
    pytest.param(_steps('- run: bash -c "./scripts/x.sh"'), [], id="inline-bash"),
    pytest.param(_steps('- run: bash -lc "./scripts/x.sh"'), [], id="inline-combined"),
    pytest.param(_steps("- run: bash -e scripts/x.sh"), [("scripts/x.sh", 6)], id="bash-errexit"),
    pytest.param(
        _steps("- run: bash --norc scripts/x.sh"), [("scripts/x.sh", 6)], id="bash-long-option"
    ),
    pytest.param(_steps("- run: echo scripts/a.sh"), [], id="mention-echo"),
    pytest.param(_steps("- run: echo run python scripts/a.py"), [], id="echo-interpreter"),
    pytest.param(_steps("- run: cp scripts/a.sh dist/"), [], id="mention-cp"),
    pytest.param(_steps("- run: chmod +x scripts/a.sh"), [], id="mention-chmod"),
    pytest.param(_steps("- run: rm -f scripts/a.sh"), [], id="mention-rm"),
    pytest.param(_steps("- run: ./scripts/*.sh"), [], id="glob"),
    pytest.param(_steps("- run: $HOME/x.sh"), [], id="variable-command"),
    pytest.param(_steps('- run: python "$(git rev-parse)/a.py"'), [], id="substitution"),
    pytest.param(_steps("- run: python scripts/$NAME.py"), [], id="variable-arg"),
    pytest.param(_steps("- run: python ../outside.py"), [], id="leaves-repo"),
    pytest.param(_steps("- run: python scripts/${{ matrix.name }}.py"), [], id="actions-in-path"),
    pytest.param(_steps("- run: ${{ inputs.cmd }}"), [], id="action-command"),
    pytest.param(
        _steps(
            "- run: |",
            "    cat <<EOF",
            "    ./scripts/no.sh",
            "    EOF",
            "    ./scripts/yes.sh",
        ),
        [("scripts/yes.sh", 10)],
        id="heredoc-body",
    ),
    pytest.param(
        _steps("- run: >", "    python", "    scripts/a.py"),
        [("scripts/a.py", 7)],
        id="folded-block",
    ),
    pytest.param(
        _steps("- run: |-", "    bash ./s.sh", "  "),
        [("s.sh", 7)],
        id="strip-mark",
    ),
    pytest.param(
        _steps("- run: |+", "    bash ./s.sh"),
        [("s.sh", 7)],
        id="keep-mark",
    ),
    pytest.param(
        _steps("- run: 'bash ./s.sh'"),
        [("s.sh", 6)],
        id="single-quoted",
    ),
    pytest.param(
        _steps('- run: "python scripts/a.py --name \\"x\\""'),
        [("scripts/a.py", 6)],
        id="double-quoted-escapes",
    ),
    pytest.param(_steps("- run: python scripts/a.py", "  shell: pwsh"), [], id="shell-pwsh"),
    pytest.param(_steps("- run: python scripts/a.py", "  shell: python"), [], id="shell-python"),
    pytest.param(
        _steps("- run: bash ./s.sh", "  shell: bash -e {0}"), [("s.sh", 6)], id="shell-with-args"
    ),
    pytest.param(_steps("- run: sh ./s.sh", "  shell: sh"), [("s.sh", 6)], id="shell-sh"),
    pytest.param(_steps("- run: ./s.sh"), [("s.sh", 6)], id="default-shell-bash"),
    pytest.param(
        "on: push\ndefaults:\n  run:\n    shell: pwsh\njobs:\n  build:\n"
        "    steps:\n      - run: ./s.sh\n",
        [],
        id="workflow-shell-pwsh",
    ),
]


@pytest.mark.parametrize(("body", "expected"), RUN_FORMS)
def test_run_step_links_to_the_scripts_it_calls(body, expected):
    assert _links(body) == expected


def test_step_shell_overrides_the_job_default():
    body = textwrap.dedent(
        """\
        on: push
        jobs:
          build:
            defaults:
              run:
                shell: pwsh
            steps:
              - run: ./a.sh
              - run: ./b.sh
                shell: bash
        """
    )
    assert _links(body) == [("b.sh", 9)]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(
            _steps("- working-directory: app", "  run: python scripts/a.py"),
            [("app/scripts/a.py", 7)],
            id="step-directory",
        ),
        pytest.param(
            _steps("- run: python scripts/a.py", "  working-directory: app"),
            [("app/scripts/a.py", 6)],
            id="step-directory-after-run",
        ),
        pytest.param(
            textwrap.dedent(
                """\
                on: push
                jobs:
                  build:
                    defaults:
                      run:
                        working-directory: svc
                    steps:
                      - run: ./a.sh
                """
            ),
            [("svc/a.sh", 8)],
            id="job-default",
        ),
        pytest.param(
            textwrap.dedent(
                """\
                on: push
                defaults:
                  run:
                    working-directory: web
                jobs:
                  build:
                    steps:
                      - run: ./a.sh
                """
            ),
            [("web/a.sh", 8)],
            id="workflow-default",
        ),
        pytest.param(
            _steps("- working-directory: ${{ env.DIR }}", "  run: ./a.sh"),
            [],
            id="directory-from-action",
        ),
        pytest.param(
            _steps("- run: |", "    cd tools", "    bash x.sh"),
            [("tools/x.sh", 8)],
            id="literal-cd",
        ),
        pytest.param(
            _steps("- working-directory: app", "  run: |", "    cd ..", "    bash x.sh"),
            [("x.sh", 9)],
            id="cd-up",
        ),
        pytest.param(
            _steps("- run: |", '    cd "$DIR"', "    bash x.sh"),
            [],
            id="unreadable-cd-stops",
        ),
        pytest.param(
            _steps("- run: |", "    cd ../..", "    bash x.sh"),
            [],
            id="cd-leaves-repo",
        ),
    ],
)
def test_working_directory_rules(body, expected):
    assert _links(body) == expected


def test_only_workflow_files_in_the_workflows_folder_are_read():
    body = _steps("- run: ./scripts/release.sh")
    assert _links(body, "config/ci.yml") == []
    assert _links(body, "scripts/ci.yml") == []
    assert _links(body, ".github/ci.yml") == []


def test_a_broken_workflow_yields_no_links_and_keeps_its_symbols():
    body = "on: push\njobs:\n  build:\n    steps:\n      - run: ./a.sh\n    bad: [\n"
    result = extract(WORKFLOW, body)
    assert result["imports"] == []
    assert result["definitions"] == extract("other/ci.yml", body)["definitions"]


def test_workflow_link_is_resolved_only_at_its_exact_path_under_the_github_folder():
    rel = {"scripts/release.sh", "sub/scripts/a.sh", "scripts/a.sh", "release.sh"}
    imports = {
        ".github/workflows/ci.yml": ["scripts/release.sh", "x/release.sh", "../scripts/a.sh"],
        "sub/.github/workflows/ci.yml": ["scripts/a.sh", "../scripts/release.sh"],
    }
    links = {(row["importer"], row["target"]) for row in resolve_imports(imports, rel)}
    assert links == {
        (".github/workflows/ci.yml", "scripts/release.sh"),
        ("sub/.github/workflows/ci.yml", "sub/scripts/a.sh"),
    }


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _mimry(cwd: Path, cache: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    env["MIMRY_CACHE_HOME"] = str(cache)
    return subprocess.run(
        [sys.executable, "-m", "mimry.cli", *args],
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )


def test_impact_lists_the_workflow_that_runs_a_script_and_path_connects_them(tmp_path):
    files = {
        ".github/workflows/release.yml": (
            "on: push\njobs:\n  release:\n    steps:\n      - run: ./scripts/release.sh\n"
        ),
        "scripts/release.sh": "echo release\n",
        "pyproject.toml": '[project]\nname = "fixture"\nversion = "0.1"\n',
    }
    cache = tmp_path / "cache"
    repo = tmp_path / "repo"
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "MIMRY Test")
    _git(repo, "config", "user.email", "test@example.com")
    assert _mimry(repo, cache, "init").returncode == 0
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "Initial commit")
    assert _mimry(repo, cache, "index").returncode == 0

    impact = _mimry(repo, cache, "impact", "scripts/release.sh", "--json")
    assert impact.returncode == 0, impact.stderr
    assert ".github/workflows/release.yml" in json.loads(impact.stdout)["importers"]

    path = _mimry(repo, cache, "path", ".github/workflows/release.yml", "scripts/release.sh")
    assert path.returncode == 0, path.stderr
    assert "scripts/release.sh" in path.stdout
