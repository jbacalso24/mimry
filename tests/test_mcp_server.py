from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from mimry import __version__, mcp_protocol, mcp_server
from mimry.feedback import VALID_OUTCOMES
from mimry.freshness import index_freshness
from mimry.indexer import write_index
from mimry.lifecycle import refresh_if_stale
from mimry.mcp_protocol import input_schema, validate
from mimry.mcp_tools import (
    mimry_brief,
    mimry_context,
    mimry_explain,
    mimry_feedback,
    mimry_find,
    mimry_init,
    mimry_path,
    mimry_preflight,
    mimry_refresh,
    mimry_route,
    mimry_status,
    mimry_symbol,
    mimry_why,
)
from mimry.paths import idx_path, task_context_file
from mimry.scanner import worktree_fingerprint
from mimry.state import GENERATION_SCHEMA_VERSION
from mimry.storage import load_pointer, save_pointer

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "simple_repo"


def test_mcp_server_imports_and_registers_tools():
    # The FastMCP object this used to check is gone; the server's own
    # instructions and the callable decorated tools are the guard for
    # packaging/console-script regressions.
    assert mcp_server.INSTRUCTIONS.startswith("MIMRY is a local index")
    assert callable(mimry_status)
    assert callable(mimry_find)
    assert callable(mimry_init)
    assert callable(mimry_refresh)
    assert callable(mimry_preflight)
    assert callable(mimry_explain)
    assert callable(mimry_path)
    assert callable(mimry_why)
    assert callable(mimry_feedback)
    assert callable(mimry_route)
    assert callable(mimry_brief)


def test_tool_import_that_exits_is_reported_by_load_tools(monkeypatch):
    real_import = mcp_server.importlib.import_module

    def exiting_import(name, *args, **kwargs):
        if name == "mimry.mcp_tools":
            raise SystemExit(3)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(mcp_server.importlib, "import_module", exiting_import)
    load_tools = mcp_server._start_tool_import()
    with pytest.raises(RuntimeError, match="could not load MIMRY tools: SystemExit: 3"):
        load_tools()
    # Later calls report the same failure instead of returning quietly.
    with pytest.raises(RuntimeError, match="could not load MIMRY tools"):
        load_tools()


def test_mimry_mcp_help_does_not_start_server():
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    res = subprocess.run(
        [sys.executable, "-m", "mimry.mcp_server", "--help"],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        # A safety net so a regression that starts the server hangs the
        # suite instead of the machine -- not a performance assertion.
        # --help returns before any tool code is imported, so this
        # only covers a cold interpreter start on a busy runner.
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert "Run the MIMRY MCP stdio server" in res.stdout
    assert "Starting MCP server" not in res.stderr


def test_mcp_status_uninitialized_root(tmp_path: Path):
    payload = mimry_status(str(tmp_path))
    assert payload["initialized"] is False
    assert payload["root"] == str(tmp_path.resolve())


def test_mcp_status_reports_corrupt_pointer_without_raising(tmp_path: Path):
    repo = tmp_path / "repo"
    pointer = repo / ".mimry" / "pointer.json"
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text("{truncated", encoding="utf-8")

    payload = mimry_status(str(repo))

    assert payload["initialized"] is False
    assert "Corrupt MIMRY state" in payload["state_error"]
    assert str(pointer) in payload["state_error"]
    assert "Preserve the corrupt state file" in payload["recommended"]


def test_mcp_status_verify_uses_hash_freshness_for_same_size_rewrite(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    root_id = str(uuid.uuid4())
    ptr = {
        "rootId": root_id,
        "rootPath": str(repo),
        "rootType": "repo",
        "indexPath": str(idx_path(root_id)),
        "createdAt": "test",
        "lastIndexedAt": None,
        "schemaVersion": 1,
    }
    save_pointer(repo, ptr)
    write_index(repo, ptr)

    target = repo / "src" / "auth" / "session.py"
    original_stat = target.stat()
    text = target.read_text(encoding="utf-8")
    changed = text.replace("pass", "True")
    assert len(changed.encode()) == len(text.encode())
    target.write_text(changed, encoding="utf-8")
    os.utime(target, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

    payload = mimry_status(str(repo), verify=True)

    assert payload["index_state"] == "stale"
    assert payload["changed_files"] == ["src/auth/session.py"]
    assert "graph" in payload
    assert payload["graph"]["status"] in {"missing", "stale"}


def test_mcp_status_includes_graph_health_payload(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    root_id = str(uuid.uuid4())
    ptr = {
        "rootId": root_id,
        "rootPath": str(repo),
        "rootType": "repo",
        "indexPath": str(idx_path(root_id)),
        "createdAt": "test",
        "lastIndexedAt": None,
        "schemaVersion": 1,
    }
    save_pointer(repo, ptr)
    write_index(repo, ptr)
    graph_dir = repo / ".mimry" / "mimry-out" / "graph"
    graph_dir.mkdir(parents=True, exist_ok=True)
    (graph_dir / "graph.json").write_text('{"nodes": [], "edges": []}\n', encoding="utf-8")
    (graph_dir / "GRAPH_REPORT.md").write_text("# Graph Report\n", encoding="utf-8")
    (graph_dir / "manifest.json").write_text("{}\n", encoding="utf-8")

    payload = mimry_status(str(repo))

    assert payload["graph"]["graph_exists"] is True
    assert payload["graph"]["report_exists"] is True
    assert payload["graph"]["manifest_exists"] is True
    assert payload["languages"]["Python"] > 0
    assert sum(payload["languages"].values()) == payload["files_indexed"]


def test_mcp_context_uses_evidence_grade_context_pack_writer(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    root_id = str(uuid.uuid4())
    ptr = {
        "rootId": root_id,
        "rootPath": str(repo),
        "rootType": "repo",
        "indexPath": str(idx_path(root_id)),
        "createdAt": "test",
        "lastIndexedAt": None,
        "schemaVersion": 1,
    }
    save_pointer(repo, ptr)
    write_index(repo, ptr)

    payload = mimry_context("fix auth session", str(repo))

    assert Path(payload["output"]).name == task_context_file(repo, "fix auth session").name
    assert payload["latest_path"].replace("\\", "/").endswith("mimry-out/context/latest.md")
    assert payload["files"]
    text = (repo / ".mimry" / "mimry-out" / "context" / "latest.md").read_text(encoding="utf-8")
    for section in (
        "## Status Summary",
        "## Graph Relationships / Communities",
        "## Likely Edit Surfaces",
        "## Suggested Verification Commands",
        "## Final Report Checklist",
    ):
        assert section in text
    assert "After verification, run `mimry feedback ...`" in text


def test_mcp_context_reindexes_a_stale_index_first(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    root_id = str(uuid.uuid4())
    ptr = {
        "rootId": root_id,
        "rootPath": str(repo),
        "rootType": "repo",
        "indexPath": str(idx_path(root_id)),
        "createdAt": "test",
        "lastIndexedAt": None,
        "schemaVersion": 1,
    }
    save_pointer(repo, ptr)
    write_index(repo, ptr)

    target = repo / "src" / "auth" / "session.py"
    target.write_text(
        target.read_text(encoding="utf-8") + "\ndef mcp_marker():\n    pass\n",
        encoding="utf-8",
    )

    mimry_context("fix auth session", str(repo))

    assert index_freshness(repo, load_pointer(repo))["state"] == "current"


def test_mcp_route_and_brief_return_structured_payloads(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    root_id = str(uuid.uuid4())
    ptr = {
        "rootId": root_id,
        "rootPath": str(repo),
        "rootType": "repo",
        "indexPath": str(idx_path(root_id)),
        "createdAt": "test",
        "lastIndexedAt": None,
        "schemaVersion": 1,
    }
    save_pointer(repo, ptr)
    write_index(repo, ptr)

    route = mimry_route("fix FastAPI auth bug", str(repo))
    brief = mimry_brief("fix auth", "backend", str(repo))

    assert route["recommended_agent"] == "backend"
    assert route["risk_approval_gates"]
    assert route["risk_level"] in {"medium", "high"}
    assert "risk_gate_severity" in route
    assert route["likely_files"]
    assert brief["agent"] == "backend"
    assert brief["output"].endswith("brief-backend.md")
    assert (repo / ".mimry" / "mimry-out" / "context" / "brief-backend.md").exists()


def test_mcp_preflight_initializes_and_writes_context(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))

    payload = mimry_preflight("fix auth session", str(repo))

    assert payload["returncode"] == 0
    assert payload["initialized"] is True
    assert payload["index_state"] == "current"
    assert Path(payload["context_path"]).name == task_context_file(repo, "fix auth session").name
    assert Path(payload["context_path"]).exists()
    assert payload["latest_path"].replace("\\", "/").endswith(".mimry/mimry-out/context/latest.md")
    assert (repo / ".mimry" / "mimry-out" / "context" / "latest.md").exists()
    assert "OK Context ready for" in payload["stdout"]
    assert payload["mimry_version"] == __version__


def test_mcp_refresh_rebuilds_index_and_reports_status(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    assert mimry_init(str(repo), skip_graph=True)["returncode"] == 0

    payload = mimry_refresh(str(repo))

    assert payload["returncode"] == 0
    assert payload["status"]["index_state"] == "current"
    assert payload["status"]["files_indexed"] > 0
    assert "OK Indexed repo for the first time" in payload["stdout"]


def test_mcp_callers_index_a_set_up_repo_that_was_never_indexed(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    assert mimry_init(str(repo), skip_graph=True)["returncode"] == 0

    payload = mimry_symbol("create_session", str(repo), relations="callers")

    assert "error" not in payload
    assert "graph_error" not in payload
    assert payload["relation"] == "callers"
    assert payload["reindexed"] == "indexed 4 files"


def test_mcp_explain_path_why_and_feedback_tools_return_agent_payloads(
    tmp_path: Path, monkeypatch
):
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    assert mimry_preflight("fix auth session", str(repo))["returncode"] == 0

    explain = mimry_explain("fix auth session", str(repo), limit=3)
    why = mimry_why("src/auth/session.py", "fix auth session", str(repo))
    path = mimry_path("src/auth/session.py", "src/auth/middleware.py", str(repo))
    feedback = mimry_feedback(
        query="fix auth session",
        root=str(repo),
        opened=["src/auth/session.py"],
        changed=["src/auth/session.py"],
        outcome="passed",
        verification="pytest passed",
    )

    assert "src/auth/session.py" in [row["path"] for row in explain["files"]]
    assert why["found"] is True and why["path"] == "src/auth/session.py"
    assert path["returncode"] == 0
    assert "connects to" in path["stdout"] or "No connection found" in path["stdout"]
    assert feedback["returncode"] == 0
    assert feedback["feedback"]["outcome"] == "passed"
    assert "src/auth/session.py" in feedback["feedback"]["changed_paths"]


def test_mcp_why_and_explain_return_fields_not_cli_text(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    assert mimry_preflight("fix auth session", str(repo))["returncode"] == 0

    explain = mimry_explain("fix auth session", str(repo), limit=3)
    hit = mimry_why("src/auth/session.py", "fix auth session", str(repo))
    miss = mimry_why("zzz_missing.py", "fix auth session", str(repo))

    text_keys = {"stdout", "stderr", "returncode"}
    assert text_keys.isdisjoint(explain) and text_keys.isdisjoint(hit)
    assert {"query", "root", "index", "graph", "start_with", "files", "verify"} <= set(explain)
    assert {"surface", "query", "found", "graph", "verify", "path", "rank", "of"} <= set(hit)
    assert hit["signals"] and isinstance(hit["score"], (int, float))
    assert miss["found"] is False and text_keys.isdisjoint(miss)
    assert miss["error"]["code"] == "not_indexed"
    assert miss["recommended"].startswith("Check the path")
    unranked = mimry_why("src/auth/session.py", "zzqxwv qqpl", str(repo))
    assert unranked["found"] is False and "error" not in unranked
    assert unranked["summary"].startswith("src/auth/session.py is not in the top")


def test_mcp_reports_outdated_schema_as_upgrade_not_corruption(tmp_path: Path, monkeypatch):
    """Old schema: rebuilt automatically, not state_corruption."""
    from mimry.state import GENERATION_MANIFEST

    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    root_id = str(uuid.uuid4())
    ptr = {
        "rootId": root_id,
        "rootPath": str(repo),
        "rootType": "repo",
        "indexPath": str(idx_path(root_id)),
        "createdAt": "test",
        "lastIndexedAt": None,
        "schemaVersion": 1,
    }
    save_pointer(repo, ptr)
    write_index(repo, ptr)

    # Get the actual pointer which now has a generationId
    actual_ptr = load_pointer(repo)
    generation_id = actual_ptr["generationId"]

    # Simulate old schema by modifying generation.json
    generation_path = Path(actual_ptr["indexPath"]) / GENERATION_MANIFEST
    gen_data = {
        "schemaVersion": "2",  # Old incompatible schema
        "generationId": generation_id,  # Must match the pointer
        "createdAt": "test",
        "artifacts": {},  # Empty artifacts dict (won't be checked since we error on schema first)
    }
    generation_path.write_text(__import__("json").dumps(gen_data), encoding="utf-8")

    payload = mimry_find("auth", str(repo))

    assert "error" not in payload
    assert payload.get("returncode", 0) == 0
    assert "index_rebuilt" in payload
    assert _manifest_schema(repo) == GENERATION_SCHEMA_VERSION


def test_mcp_still_reports_real_corruption_as_corruption(tmp_path: Path, monkeypatch):
    """Real corruption should still report state_corruption code."""
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    root_id = str(uuid.uuid4())
    ptr = {
        "rootId": root_id,
        "rootPath": str(repo),
        "rootType": "repo",
        "indexPath": str(idx_path(root_id)),
        "createdAt": "test",
        "lastIndexedAt": None,
        "schemaVersion": 1,
    }
    save_pointer(repo, ptr)
    write_index(repo, ptr)

    # Corrupt a file to simulate real corruption (must corrupt a file
    # that will be checksum-validated)
    actual_ptr = load_pointer(repo)
    files_path = Path(actual_ptr["indexPath"]) / "files.jsonl"
    files_path.write_bytes(b"corrupted bytes that are not JSON")

    payload = mimry_find("auth", str(repo))

    assert payload["returncode"] == 2
    assert payload["error"]["code"] == "state_corruption"
    assert "corrupt" in payload["error"]["message"].lower()


def test_mcp_tool_list_is_backward_compatible(tmp_path: Path):
    """Every existing tool is still registered, plus the digest tool."""
    from mimry.mcp_tools import mimry_digest, mimry_semantic, mimry_symbol

    assert callable(mimry_status)
    assert callable(mimry_find)
    assert callable(mimry_semantic)
    assert callable(mimry_symbol)
    assert callable(mimry_init)
    assert callable(mimry_refresh)
    assert callable(mimry_preflight)
    assert callable(mimry_explain)
    assert callable(mimry_path)
    assert callable(mimry_why)
    assert callable(mimry_feedback)
    assert callable(mimry_route)
    assert callable(mimry_brief)
    assert callable(mimry_context)
    assert callable(mimry_digest)


def test_mcp_digest_tool_matches_cli_digest(tmp_path: Path, monkeypatch):
    """MCP digest tool must return same digest as CLI 'mimry digest'."""
    from mimry.digest import canonical_digest
    from mimry.mcp_tools import mimry_digest

    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    root_id = str(uuid.uuid4())
    ptr = {
        "rootId": root_id,
        "rootPath": str(repo),
        "rootType": "repo",
        "indexPath": str(idx_path(root_id)),
        "createdAt": "test",
        "lastIndexedAt": None,
        "schemaVersion": 1,
    }
    save_pointer(repo, ptr)
    write_index(repo, ptr)

    actual_ptr = load_pointer(repo)
    mcp_payload = mimry_digest(str(repo))
    cli_digest = canonical_digest(Path(actual_ptr["indexPath"]), actual_ptr.get("rootId"))

    assert mcp_payload["returncode"] == 0
    assert mcp_payload["canonical_state"]["digest"] == cli_digest
    assert mcp_payload["canonical_state"]["schema_version"] == "4"
    assert mcp_payload["operational_metadata"]["root_id"] == actual_ptr["rootId"]


def test_mcp_digest_tool_declares_canonical_and_operational_fields(tmp_path: Path, monkeypatch):
    """Digest tool clearly labels canonical vs operational fields."""
    from mimry.mcp_tools import mimry_digest

    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    root_id = str(uuid.uuid4())
    ptr = {
        "rootId": root_id,
        "rootPath": str(repo),
        "rootType": "repo",
        "indexPath": str(idx_path(root_id)),
        "createdAt": "test",
        "lastIndexedAt": None,
        "schemaVersion": 1,
    }
    save_pointer(repo, ptr)
    write_index(repo, ptr)

    payload = mimry_digest(str(repo))

    assert payload["returncode"] == 0
    assert "canonical_state" in payload
    assert payload["canonical_state"]["digest"]
    assert payload["canonical_state"]["schema_version"]
    assert "operational_metadata" in payload
    assert payload["operational_metadata"]["root_id"]
    assert payload["operational_metadata"]["generation_id"]


def test_mcp_digest_tool_structured_errors(tmp_path: Path, monkeypatch):
    """Digest tool errors are structured for every bad index.

    Covers missing, outdated, and corrupt indexes.
    """
    from mimry.mcp_tools import mimry_digest

    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))

    # Test missing index
    missing_payload = mimry_digest(str(repo))
    assert missing_payload["returncode"] == 2
    assert missing_payload["error"]["code"] == "uninitialized"

    # Test outdated schema
    root_id = str(uuid.uuid4())
    ptr = {
        "rootId": root_id,
        "rootPath": str(repo),
        "rootType": "repo",
        "indexPath": str(idx_path(root_id)),
        "createdAt": "test",
        "lastIndexedAt": None,
        "schemaVersion": 1,
    }
    save_pointer(repo, ptr)
    write_index(repo, ptr)

    actual_ptr = load_pointer(repo)
    generation_id = actual_ptr["generationId"]
    from mimry.state import GENERATION_MANIFEST

    generation_path = Path(actual_ptr["indexPath"]) / GENERATION_MANIFEST
    gen_data = {
        "schemaVersion": "2",
        "generationId": generation_id,
        "createdAt": "test",
        "artifacts": {},
    }
    generation_path.write_text(__import__("json").dumps(gen_data), encoding="utf-8")

    outdated_payload = mimry_digest(str(repo))
    assert "error" not in outdated_payload
    assert outdated_payload["returncode"] == 0
    assert "index_rebuilt" in outdated_payload
    assert _manifest_schema(repo) == GENERATION_SCHEMA_VERSION

    # The rebuild above published a new generation and manifest.
    current = load_pointer(repo)
    generation_path = Path(current["indexPath"]) / GENERATION_MANIFEST
    gen_data["generationId"] = current["generationId"]
    gen_data["schemaVersion"] = "999"
    generation_path.write_text(json.dumps(gen_data), encoding="utf-8")
    future_payload = mimry_digest(str(repo))
    assert future_payload["returncode"] == 2
    assert future_payload["initialized"] is True
    assert future_payload["error"]["code"] == "index_schema_unsupported"
    assert "newer" in future_payload["recommended"].lower()

    # Test corrupt index
    repo2 = tmp_path / "repo2"
    shutil.copytree(FIXTURE, repo2)
    root_id2 = str(uuid.uuid4())
    ptr2 = {
        "rootId": root_id2,
        "rootPath": str(repo2),
        "rootType": "repo",
        "indexPath": str(idx_path(root_id2)),
        "createdAt": "test",
        "lastIndexedAt": None,
        "schemaVersion": 1,
    }
    save_pointer(repo2, ptr2)
    write_index(repo2, ptr2)

    actual_ptr2 = load_pointer(repo2)
    files_path = Path(actual_ptr2["indexPath"]) / "files.jsonl"
    files_path.write_bytes(b"corrupted")

    corrupt_payload = mimry_digest(str(repo2))
    assert corrupt_payload["returncode"] == 2
    assert corrupt_payload["error"]["code"] == "state_corruption"


def _degrade_schema(repo: Path, version: str) -> None:
    """Rewrite the active manifest to an older schema version."""
    from mimry.state import GENERATION_MANIFEST

    ptr = load_pointer(repo)
    manifest_path = Path(ptr["indexPath"]) / GENERATION_MANIFEST
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["schemaVersion"] = version
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")


def _manifest_schema(repo: Path) -> str:
    """Schema version the active generation manifest records."""
    from mimry.state import GENERATION_MANIFEST

    ptr = load_pointer(repo)
    manifest_path = Path(ptr["indexPath"]) / GENERATION_MANIFEST
    return json.loads(manifest_path.read_text(encoding="utf-8"))["schemaVersion"]


def _indexed_repo(tmp_path: Path, monkeypatch, *, git: bool = False) -> Path:
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    if git:
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
            cwd=repo,
            check=True,
        )
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    root_id = str(uuid.uuid4())
    ptr = {
        "rootId": root_id,
        "rootPath": str(repo),
        "rootType": "repo",
        "indexPath": str(idx_path(root_id)),
        "createdAt": "test",
        "lastIndexedAt": None,
        "schemaVersion": 1,
    }
    save_pointer(repo, ptr)
    write_index(repo, ptr)
    return repo


def _cli_status(repo: Path) -> tuple[int, str]:
    """Run CLI status; return (exit code, combined output)."""
    from mimry.cli import main as cli_main

    buf_out, buf_err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
        code = cli_main(["--root", str(repo), "status"])
    return code, buf_out.getvalue() + buf_err.getvalue()


@pytest.mark.parametrize(
    "state,expect_mcp_code,cli_must_mention,cli_must_not_mention",
    [
        ("old_schema", None, "rebuilt the index", "corrupt"),
        ("future_schema", "index_schema_unsupported", "newer mimry client", "corrupt"),
        ("corruption", "state_corruption", "corrupt", None),
        ("missing", None, "init", None),
        ("healthy", None, None, "corrupt"),
    ],
)
def test_cli_and_mcp_agree_on_index_state(
    tmp_path: Path, monkeypatch, state, expect_mcp_code, cli_must_mention, cli_must_not_mention
):
    """CLI and MCP must classify the same four index states the same
    way.

    A schema upgrade is not corruption. Telling an agent its state is
    corrupt invites it to preserve and diagnose an index that only needs
    rebuilding.
    """
    if state == "missing":
        repo = tmp_path / "repo"
        shutil.copytree(FIXTURE, repo)
        monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    else:
        repo = _indexed_repo(tmp_path, monkeypatch)
        if state == "old_schema":
            _degrade_schema(repo, "2")
        elif state == "future_schema":
            _degrade_schema(repo, "999")
        elif state == "corruption":
            ptr = load_pointer(repo)
            (Path(ptr["indexPath"]) / "files.jsonl").write_text("{ not json", encoding="utf-8")

    mcp_payload = mimry_status(str(repo))
    if state == "old_schema":
        # MCP just rebuilt the index; hand the CLI an outdated one.
        _degrade_schema(repo, "2")
    cli_code, cli_text = _cli_status(repo)
    cli_lower = cli_text.lower()

    if expect_mcp_code is None:
        assert (
            "error" not in mcp_payload
            or mcp_payload.get("error", {}).get("code") != "index_schema_outdated"
        )
    else:
        assert mcp_payload["error"]["code"] == expect_mcp_code, (
            f"{state}: MCP returned {mcp_payload.get('error')}"
        )

    if cli_must_mention:
        assert cli_must_mention in cli_lower, (
            f"{state}: CLI output missing {cli_must_mention!r}: {cli_text}"
        )
    if cli_must_not_mention:
        assert cli_must_not_mention not in cli_lower, (
            f"{state}: CLI wrongly said {cli_must_not_mention!r}: {cli_text}"
        )

    if state == "old_schema":
        # Both surfaces heal the index and say so; neither calls it
        # corruption.
        assert "error" not in mcp_payload and "index_rebuilt" in mcp_payload
        assert _manifest_schema(repo) == GENERATION_SCHEMA_VERSION
        assert cli_code == 0


def test_successful_rebuild_clears_the_outdated_schema_state(tmp_path: Path, monkeypatch):
    """An outdated index heals on both surfaces and reads clean."""
    repo = _indexed_repo(tmp_path, monkeypatch)
    _degrade_schema(repo, "2")

    healed = mimry_status(str(repo))
    assert "error" not in healed and "index_rebuilt" in healed
    assert _manifest_schema(repo) == GENERATION_SCHEMA_VERSION

    _degrade_schema(repo, "2")
    code, text = _cli_status(repo)
    assert code == 0 and "Rebuilt the index" in text and "corrupt" not in text.lower()


def test_cli_rebuilds_outdated_index_and_notes_it_on_stderr(tmp_path: Path, monkeypatch):
    """The CLI rebuilds an outdated index; stdout stays --json safe."""
    from mimry.cli import main as cli_main

    repo = _indexed_repo(tmp_path, monkeypatch)
    _degrade_schema(repo, "3")

    buf_out, buf_err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
        code = cli_main(["--root", str(repo), "find", "auth"])

    assert code == 0
    assert "auth" in buf_out.getvalue()
    assert "Rebuilt the index" in buf_err.getvalue()
    assert "Rebuilt the index" not in buf_out.getvalue()


def test_rebuild_that_does_not_help_is_retried_once(tmp_path: Path, monkeypatch):
    """A rebuild that does not help is tried once, not looped."""
    from mimry import lifecycle
    from mimry.cli import main as cli_main

    repo = _indexed_repo(tmp_path, monkeypatch)
    _degrade_schema(repo, "2")

    mcp_calls = []

    def mcp_noop(root):
        mcp_calls.append(root)
        return {}

    monkeypatch.setattr("mimry.mcp_tools.rebuild_outdated_index", mcp_noop)
    payload = mimry_find("auth", str(repo))

    assert len(mcp_calls) == 1
    assert payload["error"]["code"] == "index_schema_outdated"
    assert "index_rebuilt" not in payload

    cli_calls = []

    def cli_noop(root):
        cli_calls.append(root)
        return {}

    monkeypatch.setattr(lifecycle, "rebuild_outdated_index", cli_noop)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        code = cli_main(["--root", str(repo), "find", "auth"])

    assert len(cli_calls) == 1
    assert code == 2


def test_mimry_mcp_subcommand_runs_the_stdio_server_in_the_root(tmp_path: Path, monkeypatch):
    """`uvx mimry mcp` starts the same server as `mimry-mcp`.

    Rooted at --root.
    """
    import os

    from mimry import cli, mcp_server

    started = []
    monkeypatch.setattr(mcp_server, "main", lambda argv=None: started.append((argv, os.getcwd())))
    monkeypatch.chdir(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()

    assert cli.main(["--root", str(repo), "mcp"]) == 0
    assert started == [([], str(repo))]


ZEBRA = "def zebra():\n    return 'zebraquokka'\n"


def test_git_repo_index_records_a_worktree_fingerprint(tmp_path: Path, monkeypatch):
    repo = _indexed_repo(tmp_path, monkeypatch, git=True)

    assert re.fullmatch(r"[0-9a-f]{64}", load_pointer(repo)["worktreeFingerprint"])


def test_find_reindexes_a_file_added_since_the_last_index(tmp_path: Path, monkeypatch):
    repo = _indexed_repo(tmp_path, monkeypatch, git=True)
    (repo / "src" / "zebra.py").write_text(ZEBRA, encoding="utf-8")

    payload = mimry_find("zebraquokka", str(repo))

    assert "src/zebra.py" in json.dumps(payload["results"])
    assert "reindexed" in payload
    assert "reindexed" not in mimry_find("zebraquokka", str(repo))


def test_explain_path_and_why_reindex_a_file_added_since_the_last_index(
    tmp_path: Path, monkeypatch
):
    repo = _indexed_repo(tmp_path, monkeypatch, git=True)
    zebra = repo / "src" / "zebra.py"
    zebra.write_text(ZEBRA, encoding="utf-8")

    explained = mimry_explain("zebra", str(repo))

    assert "reindexed" in explained
    assert "src/zebra.py" in [row["path"] for row in explained["files"]]
    assert explained["index"]["state"] == "current"

    zebra.write_text(ZEBRA + "\ndef zebra_two():\n    return 2\n", encoding="utf-8")
    why = mimry_why("src/zebra.py", "zebra", str(repo))

    assert "reindexed" in why
    assert why["found"] is True

    zebra.write_text(ZEBRA + "\ndef zebra_three():\n    return 3\n", encoding="utf-8")
    path = mimry_path("src/zebra.py", "src/auth/session.py", str(repo))

    assert "reindexed" in path
    assert "graph files" not in path["stdout"]


def test_cli_find_reindexes_a_file_added_since_the_last_index(tmp_path: Path, monkeypatch):
    from mimry.cli import main as cli_main

    repo = _indexed_repo(tmp_path, monkeypatch, git=True)
    (repo / "src" / "zebra.py").write_text(ZEBRA, encoding="utf-8")

    buf_out = io.StringIO()
    with contextlib.redirect_stdout(buf_out):
        code = cli_main(["--root", str(repo), "find", "zebraquokka"])

    assert code == 0
    assert "src/zebra.py" in buf_out.getvalue()


def test_symbol_refreshes_after_a_case_only_rename_on_a_case_insensitive_repo(
    tmp_path: Path, monkeypatch
):
    repo = _indexed_repo(tmp_path, monkeypatch, git=True)
    subprocess.run(["git", "config", "core.ignorecase", "true"], cwd=repo, check=True)
    os.rename(repo / "src" / "auth" / "session.py", repo / "src" / "auth" / "Session.py")

    payload = mimry_symbol("create_session", str(repo))

    assert [s["path"] for s in payload["symbols"]] == ["src/auth/Session.py"]
    assert "reindexed" in payload


def test_refresh_if_stale_skips_the_walk_when_git_sees_the_indexed_tree(
    tmp_path: Path, monkeypatch
):
    from mimry import lifecycle

    repo = _indexed_repo(tmp_path, monkeypatch, git=True)

    def walk_must_not_run(*args, **kwargs):
        raise AssertionError("full freshness walk ran")

    monkeypatch.setattr(lifecycle, "index_freshness", walk_must_not_run)

    assert refresh_if_stale(repo) is None


def test_non_git_root_has_no_fingerprint_and_still_reindexes(tmp_path: Path, monkeypatch):
    repo = _indexed_repo(tmp_path, monkeypatch)
    assert worktree_fingerprint(repo) is None
    assert "worktreeFingerprint" not in load_pointer(repo)
    (repo / "src" / "zebra.py").write_text(ZEBRA, encoding="utf-8")

    payload = mimry_find("zebraquokka", str(repo))

    assert "src/zebra.py" in json.dumps(payload["results"])
    assert "reindexed" in payload


def test_no_op_reindex_records_the_current_fingerprint(tmp_path: Path, monkeypatch):
    """A reindex that publishes nothing still refreshes the fingerprint.

    The stale value stands for a tree that moved on since the last
    publish while the indexed content stayed the same.
    """
    from mimry import lifecycle

    repo = _indexed_repo(tmp_path, monkeypatch, git=True)
    current = load_pointer(repo)["worktreeFingerprint"]
    save_pointer(repo, {**load_pointer(repo), "worktreeFingerprint": "0" * 64})

    stats = write_index(repo, load_pointer(repo))

    assert stats["unchanged"] is True
    assert load_pointer(repo)["worktreeFingerprint"] == current

    def walk_must_not_run(*args, **kwargs):
        raise AssertionError("full freshness walk ran")

    monkeypatch.setattr(lifecycle, "index_freshness", walk_must_not_run)
    assert refresh_if_stale(repo) is None


def _serve(messages: list[dict]) -> list[dict]:
    """Run the real tools through the stdio protocol, in process."""
    stdin = io.BytesIO("".join(json.dumps(m) + "\n" for m in messages).encode("utf-8"))
    stdout = io.BytesIO()
    info = {"name": "MIMRY", "version": "test", "instructions": "test"}
    mcp_protocol.serve(info, lambda: None, stdin=stdin, stdout=stdout)
    return [json.loads(line) for line in stdout.getvalue().splitlines() if line]


def test_a_tool_on_a_root_not_set_up_is_an_error_and_the_server_answers(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    call = {
        "name": "mimry_find",
        "arguments": {"query": "hello", "root": str(repo)},
    }

    replies = _serve(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": call},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        ]
    )

    result = replies[1]["result"]
    assert result["isError"] is True
    assert "MIMRY is not set up for repo yet" in result["content"][0]["text"]
    assert "mimry init" in result["content"][0]["text"]
    assert "mimry_find" in [tool["name"] for tool in replies[2]["result"]["tools"]]


def test_feedback_outcome_is_an_enum_and_a_bad_value_is_an_argument_error():
    schema = input_schema(mimry_feedback)
    assert set(schema["properties"]["outcome"]["enum"]) == VALID_OUTCOMES
    assert schema["properties"]["outcome"]["default"] == "unknown"
    assert validate(schema, {"query": "x", "outcome": "passed"}) is None
    assert validate(schema, {"query": "x", "outcome": "pass"}) == (
        '"outcome" must be one of "passed", "failed", "blocked", "partial", "unknown", got "pass"'
    )

    call = {"name": "mimry_feedback", "arguments": {"query": "x", "outcome": "pass"}}
    replies = _serve(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": call},
        ]
    )
    result = replies[1]["result"]
    assert result["isError"] is True
    assert result["content"][0]["text"].startswith("Invalid arguments for mimry_feedback: ")


def test_a_bad_item_in_a_list_argument_is_named_not_the_union():
    schema = input_schema(mimry_find)
    assert validate(schema, {"query": "hello", "path_globs": [1]}) == (
        '"path_globs"[0] must be a string, got an integer'
    )
    assert validate(schema, {"query": "hello", "path_globs": "x"}) == (
        '"path_globs" must be a list or null, got a string'
    )


def test_capture_command_keeps_what_a_cli_helper_printed_before_it_exited():
    from types import SimpleNamespace

    from mimry.mcp_tools import _capture_command

    def helper(args):
        print("half done")
        raise SystemExit("gone")

    assert _capture_command(helper, SimpleNamespace()) == {
        "returncode": 1,
        "stdout": "half done\n",
        "stderr": "",
        "error": {"code": "command_exited", "message": "gone"},
    }


def _mcp_repo(tmp_path: Path, monkeypatch) -> Path:
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    monkeypatch.setenv("MIMRY_CACHE_HOME", str(tmp_path / "cache"))
    assert mimry_preflight("fix auth session", str(repo))["returncode"] == 0
    return repo


def _call(name: str, arguments: dict) -> dict:
    """One tool call over the stdio protocol, as an agent makes it."""
    replies = _serve(
        [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        ]
    )
    return replies[1]["result"]


def test_mcp_blank_task_or_query_is_an_error(tmp_path: Path, monkeypatch):
    repo = _mcp_repo(tmp_path, monkeypatch)

    for name, arguments in (
        ("mimry_preflight", {"query": "", "root": str(repo)}),
        ("mimry_find", {"query": "   ", "root": str(repo)}),
        ("mimry_route", {"query": "", "root": str(repo)}),
    ):
        result = _call(name, arguments)

        assert result["isError"] is True, name
        assert "Give a" in result["content"][0]["text"], name


def test_mcp_search_with_no_matches_is_an_empty_answer_not_an_error(tmp_path: Path, monkeypatch):
    repo = _mcp_repo(tmp_path, monkeypatch)

    for name in ("mimry_find", "mimry_related"):
        result = _call(name, {"query": "zzzqqq", "root": str(repo)})

        assert "isError" not in result, name
        payload = json.loads(result["content"][0]["text"])
        assert payload["results"] == []
        assert "No files match" in payload["message"]


def test_mcp_missing_names_and_paths_are_errors_and_found_ones_are_not(
    tmp_path: Path, monkeypatch
):
    repo = _mcp_repo(tmp_path, monkeypatch)

    missing_symbol = _call("mimry_symbol", {"name": "no_such_symbol_xyz", "root": str(repo)})
    missing_callers = _call(
        "mimry_symbol",
        {"name": "no_such_symbol_xyz", "relations": "callers", "root": str(repo)},
    )
    missing_path = _call(
        "mimry_path",
        {"source": "src/auth/nope.py", "target": "src/auth/session.py", "root": str(repo)},
    )
    found_symbol = _call("mimry_symbol", {"name": "session", "root": str(repo)})

    assert missing_symbol["isError"] is True
    assert missing_callers["isError"] is True
    assert missing_path["isError"] is True
    assert json.loads(missing_path["content"][0]["text"])["found"] is False
    assert "isError" not in found_symbol


def test_mcp_depth_outside_the_range_is_an_error(tmp_path: Path, monkeypatch):
    repo = _mcp_repo(tmp_path, monkeypatch)

    result = _call(
        "mimry_symbol",
        {"name": "session", "relations": "callers", "depth": 9, "root": str(repo)},
    )

    assert result["isError"] is True
    assert "depth must be 1, 2 or 3" in result["content"][0]["text"]
