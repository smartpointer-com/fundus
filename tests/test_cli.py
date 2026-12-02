from typer.testing import CliRunner

from fundus.cli import app

runner = CliRunner()


class _StubPipeline:
    def __init__(self, report):
        self._report = report

    def index(self, **kw):
        return self._report


def test_cli_sources(tmp_path):
    f = tmp_path / "fundus.toml"
    f.write_text(
        '[[sources]]\nname = "mail"\ntype = "notmuch"\n'
        '[[sources]]\nname = "docs"\ntype = "files"\nroots = ["/tmp"]\n'
    )
    result = runner.invoke(app, ["sources", "--config", str(f)])
    assert result.exit_code == 0
    assert "mail" in result.output and "notmuch" in result.output
    assert "docs" in result.output and "files" in result.output
    assert "roots" in result.output  # connector detail is shown, not just name/type


def test_cli_sources_json(tmp_path):
    import json

    f = tmp_path / "fundus.toml"
    f.write_text(
        '[[sources]]\nname = "mail"\ntype = "notmuch"\n'
        '[[sources]]\nname = "docs"\ntype = "files"\nroots = ["/tmp"]\n'
    )
    result = runner.invoke(app, ["sources", "--json", "--config", str(f)])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert {r["name"] for r in data} == {"mail", "docs"}
    assert any(r["type"] == "files" and r["config"].get("roots") == ["/tmp"] for r in data)


def test_cli_bare_invocation_prints_help():
    from fundus.client.cli import client_app

    result = runner.invoke(app, [])
    client_result = runner.invoke(client_app, [])
    assert "Usage" in result.output
    assert result.exit_code == client_result.exit_code  # bare fundus == bare fundus-client


def test_cli_help_lists_commands_grouped_by_theme():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for command in ("index", "query", "serve", "sources", "bakeoff", "init", "paths", "connect"):
        assert command in result.output
    # Commands are grouped into themed panels, in pipeline order.
    panels = ("Indexing", "Search", "MCP server", "System")
    positions = [result.output.index(p) for p in panels]
    assert positions == sorted(positions)


def _connect_config(tmp_path, extra=""):
    f = tmp_path / "fundus.toml"
    f.write_text(f"[serve]\nport = 9999\n{extra}")
    return f


def test_cli_connect_prints_filled_in_registrations(tmp_path, monkeypatch):
    import json

    monkeypatch.delenv("FUNDUS_SERVE_TOKEN", raising=False)
    f = _connect_config(tmp_path, 'token = "sekrit"\n')
    result = runner.invoke(app, ["connect", "--config", str(f)])
    assert result.exit_code == 0
    assert "openclaw mcp add fundus --url http://127.0.0.1:9999/mcp" in result.output
    assert "claude mcp add --transport http fundus http://127.0.0.1:9999/mcp" in result.output
    assert result.output.count("Bearer sekrit") == 3  # all three blocks carry the real token
    stanza = result.output[result.output.index("{") :]
    assert json.loads(stanza)["fundus"]["url"] == "http://127.0.0.1:9999/mcp"


def test_cli_connect_single_client_is_bare(tmp_path, monkeypatch):
    monkeypatch.delenv("FUNDUS_SERVE_TOKEN", raising=False)
    f = _connect_config(tmp_path, 'token = "sekrit"\n')
    result = runner.invoke(app, ["connect", "openclaw", "--config", str(f)])
    assert result.exit_code == 0
    assert result.output.strip().startswith("openclaw mcp add")  # no section headers: pipeable


def test_cli_connect_warns_when_token_missing(tmp_path, monkeypatch):
    monkeypatch.delenv("FUNDUS_SERVE_TOKEN", raising=False)
    result = runner.invoke(app, ["connect", "--config", str(_connect_config(tmp_path))])
    assert result.exit_code == 0
    assert "$FUNDUS_SERVE_TOKEN" in result.output  # placeholder keeps the lines paste-able
    assert "no serve token configured" in result.output


def test_cli_connect_sse_transport(tmp_path, monkeypatch):
    monkeypatch.delenv("FUNDUS_SERVE_TOKEN", raising=False)
    f = _connect_config(tmp_path, 'token = "sekrit"\ntransport = "sse"\n')
    result = runner.invoke(app, ["connect", "claude", "--config", str(f)])
    assert "--transport sse" in result.output
    assert "http://127.0.0.1:9999/sse" in result.output


def test_cli_connect_stdio_prints_spawn_hint(tmp_path, monkeypatch):
    monkeypatch.delenv("FUNDUS_SERVE_TOKEN", raising=False)
    f = _connect_config(tmp_path, 'transport = "stdio"\n')
    result = runner.invoke(app, ["connect", "--config", str(f)])
    assert result.exit_code == 0
    assert "spawns the server itself" in result.output


def test_cli_connect_rejects_unknown_client(tmp_path, monkeypatch):
    monkeypatch.delenv("FUNDUS_SERVE_TOKEN", raising=False)
    result = runner.invoke(app, ["connect", "cursor", "--config", str(_connect_config(tmp_path))])
    assert result.exit_code == 2
    assert "unknown client" in result.output


def test_cli_paths_reports_consolidated_root(tmp_path):
    f = tmp_path / "fundus.toml"
    f.write_text(f'[storage]\ndata_dir = "{tmp_path / "store"}"\n')
    result = runner.invoke(app, ["paths", "--config", str(f)])
    assert result.exit_code == 0
    root = str(tmp_path / "store")
    assert root in result.output
    assert f"{root}/meili" in result.output  # everything sits under the one root
    assert f"{root}/cache" in result.output and f"{root}/state" in result.output


def test_cli_paths_meili_data_is_machine_readable(tmp_path):
    f = tmp_path / "fundus.toml"
    f.write_text(f'[storage]\ndata_dir = "{tmp_path / "store"}"\n')
    result = runner.invoke(app, ["paths", "--meili-data", "--config", str(f)])
    assert result.exit_code == 0
    assert result.output.strip() == str(tmp_path / "store" / "meili")  # bare path for `make up`


def test_cli_index_exits_nonzero_when_a_source_fails(tmp_path, monkeypatch):
    # Partial success must still be visible to launchd (LastExitStatus), or a stuck
    # source goes unnoticed indefinitely.
    from fundus.core.pipeline import IndexReport

    report = IndexReport(counts={"mail": 7}, failures={"slack": "bad cursor"})
    monkeypatch.setattr("fundus.cli.build_pipeline", lambda cfg: _StubPipeline(report))
    f = tmp_path / "fundus.toml"
    f.write_text('[[sources]]\nname = "mail"\ntype = "notmuch"\n')
    result = runner.invoke(app, ["index", "--config", str(f)])
    assert result.exit_code == 1
    assert "mail: 7 chunks" in result.output
    assert "slack: FAILED — bad cursor" in result.output


def test_cli_index_exits_zero_when_all_sources_succeed(tmp_path, monkeypatch):
    from fundus.core.pipeline import IndexReport

    monkeypatch.setattr(
        "fundus.cli.build_pipeline", lambda cfg: _StubPipeline(IndexReport(counts={"mail": 7}))
    )
    f = tmp_path / "fundus.toml"
    f.write_text('[[sources]]\nname = "mail"\ntype = "notmuch"\n')
    result = runner.invoke(app, ["index", "--config", str(f)])
    assert result.exit_code == 0
    assert "FAILED" not in result.output


class _FakeManifestSink:
    def __init__(self, manifest):
        self._m = manifest

    def indexed_manifest(self, source):
        return dict(self._m.get(source, {}))


def _reparse_config(tmp_path):
    f = tmp_path / "fundus.toml"
    f.write_text(
        f'[storage]\ndata_dir = "{tmp_path / "store"}"\n'
        '[[sources]]\nname = "mail"\ntype = "notmuch"\n'
        f'[[sources]]\nname = "docs"\ntype = "files"\nroots = ["{tmp_path}"]\n'
    )
    return f


def test_cli_reparse_dry_run_selects_ocr_only(tmp_path, monkeypatch):
    from fundus.models import FileStat, ManifestEntry

    manifest = {
        "docs": {
            "/t/a.pdf": ManifestEntry(FileStat(1, 1.0), "docling-serve:easyocr", True),
            "/t/b.pdf": ManifestEntry(FileStat(1, 1.0), "tika:", False),
        }
    }
    monkeypatch.setattr("fundus.cli.build_sink", lambda cfg: _FakeManifestSink(manifest))
    result = runner.invoke(
        app, ["reparse", "--ocr-only", "--dry-run", "--config", str(_reparse_config(tmp_path))]
    )
    assert result.exit_code == 0
    assert "docs: would re-parse 1 documents" in result.output
    assert "mail" not in result.output  # non-tree sources are silently out of scope


def test_cli_reparse_path_prefix_filters(tmp_path, monkeypatch):
    from fundus.models import FileStat, ManifestEntry

    manifest = {
        "docs": {
            "/x/a.pdf": ManifestEntry(FileStat(1, 1.0), "tika:", False),
            "/y/b.pdf": ManifestEntry(FileStat(1, 1.0), "tika:", False),
        }
    }
    monkeypatch.setattr("fundus.cli.build_sink", lambda cfg: _FakeManifestSink(manifest))
    result = runner.invoke(
        app,
        [
            "reparse",
            "--path-prefix",
            "/x/",
            "--dry-run",
            "--config",
            str(_reparse_config(tmp_path)),
        ],
    )
    assert result.exit_code == 0
    assert "docs: would re-parse 1 documents" in result.output


def test_cli_reparse_rejects_non_tree_source(tmp_path, monkeypatch):
    monkeypatch.setattr("fundus.cli.build_sink", lambda cfg: _FakeManifestSink({}))
    result = runner.invoke(
        app,
        ["reparse", "--source", "mail", "--dry-run", "--config", str(_reparse_config(tmp_path))],
    )
    assert result.exit_code == 2
    assert "not a file-tree source" in result.output


def test_cli_reparse_rejects_unknown_source(tmp_path, monkeypatch):
    monkeypatch.setattr("fundus.cli.build_sink", lambda cfg: _FakeManifestSink({}))
    result = runner.invoke(
        app,
        ["reparse", "--source", "nope", "--dry-run", "--config", str(_reparse_config(tmp_path))],
    )
    assert result.exit_code == 2
    assert "no source named" in result.output


def test_cli_reparse_runs_pipeline_on_selection(tmp_path, monkeypatch):
    from fundus.models import FileStat, ManifestEntry

    manifest = {"docs": {"/t/a.pdf": ManifestEntry(FileStat(1, 1.0), "docling-serve:x", True)}}
    calls = []

    class _StubReparsePipeline:
        def reparse(self, source, nids):
            calls.append((source.name, sorted(nids)))
            return {"selected": 1, "reparsed": 1, "missing": 0, "failed": 0, "chunks": 3}

    monkeypatch.setattr("fundus.cli.build_sink", lambda cfg: _FakeManifestSink(manifest))
    monkeypatch.setattr("fundus.cli.build_pipeline", lambda cfg, **kw: _StubReparsePipeline())
    result = runner.invoke(app, ["reparse", "--config", str(_reparse_config(tmp_path))])
    assert result.exit_code == 0
    assert calls == [("docs", ["/t/a.pdf"])]
    assert "docs: re-parsed 1/1 documents (3 chunks, 0 failed, 0 vanished)" in result.output


def test_cli_version():
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert result.output.strip() == "v0.1.0"


def test_cli_reparse_leaves_text_sources_alone(tmp_path, monkeypatch):
    from fundus.models import FileStat, ManifestEntry

    f = _reparse_config(tmp_path)
    f.write_text(f.read_text() + '[[sources]]\nname = "meetings"\ntype = "granola"\n')
    manifest = {
        "docs": {"/t/a.pdf": ManifestEntry(FileStat(1, 1.0), "tika:", False)},
        "meetings": {"not_1": ManifestEntry(FileStat(0, 1.0), "native:", False)},
    }
    monkeypatch.setattr("fundus.cli.build_sink", lambda cfg: _FakeManifestSink(manifest))
    result = runner.invoke(app, ["reparse", "--dry-run", "--config", str(f)])
    assert result.exit_code == 0
    assert "docs: would re-parse 1 documents" in result.output
    assert "meetings" not in result.output  # a tree source, but nothing to re-extract
    explicit = runner.invoke(
        app, ["reparse", "--source", "meetings", "--dry-run", "--config", str(f)]
    )
    assert explicit.exit_code == 2


def test_cli_sources_redacts_inline_credentials(tmp_path):
    f = tmp_path / "fundus.toml"
    f.write_text(
        '[[sources]]\nname = "meetings"\ntype = "granola"\n'
        'api_key = "grn_SECRETVALUE"\napi_key_env = "OTHER_GRANOLA_KEY"\n'
    )
    for args in (["sources"], ["sources", "--json"]):
        result = runner.invoke(app, [*args, "--config", str(f)])
        assert result.exit_code == 0
        assert "grn_SECRETVALUE" not in result.output
        assert "OTHER_GRANOLA_KEY" in result.output  # where the key lives is not itself a secret
