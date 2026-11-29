"""Output-channel contracts for actual CLI subprocesses, with local fixtures only."""
import json
import os
from http.server import ThreadingHTTPServer
from pathlib import Path
import runpy
import subprocess
import sys
import threading

import pytest


REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def run_cli(tmp_path):
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("UMEKO_", "MODEL_", "TEXT_MODEL_", "VISION_MODEL_"))
        and key.upper() not in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
    }
    env.update(PYTHONPATH=str(REPO), PYTHONUTF8="1", NO_PROXY="127.0.0.1,localhost")
    settings = tmp_path / "isolated.env"
    settings.write_text("", encoding="utf-8")

    def invoke(*args, module="umeko.cli", stdin=None, check=True):
        command = [sys.executable, "-m", module]
        if module == "umeko.cli":
            command.extend(["--env", str(settings), "--data-root", str(tmp_path / "data")])
        return subprocess.run(
            [*command, *args], input=stdin, capture_output=True, text=True, encoding="utf-8",
            cwd=tmp_path, env=env, timeout=20, check=check,
        )

    return invoke


def test_provider_json_and_streaming_use_stdout_not_diagnostics(run_cli, tmp_path):
    handler = runpy.run_path(str(REPO / "scripts/proxy_lab/mock_model.py"))["Handler"]
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            source = tmp_path / "providers.json"
            source.write_text(json.dumps({
                "providers": [{
                    "name": "fixture", "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                    "api_key": "fixture-key", "models": [{"name": "lab-model"}],
                }],
                "active": "fixture/lab-model",
            }), encoding="utf-8")
            imported = run_cli("providers", "import", str(source))
            assert json.loads(imported.stdout) == {
                "providers_created": 1, "providers_merged": 0, "models_created": 1,
                "activated": "fixture/lab-model",
            }
            assert imported.stdout.endswith("\n")
            reply = run_cli(stdin="Return the fixture response.\n/quit\n")
            assert "LOCAL_MODEL_OK\n" in reply.stdout
            assert "LOCAL_MODEL_OK" not in reply.stderr
            assert "[llm]" in reply.stderr and "[llm]" not in reply.stdout
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_cli_errors_and_startup_export_have_separate_channels(run_cli):
    failed = run_cli("providers", "import", "missing-fixture.json", check=False)
    assert failed.returncode == 1
    assert not failed.stdout and "missing-fixture.json" in failed.stderr

    report = run_cli(module="umeko.startup_diagnostics", stdin="ignored log\n")
    assert json.loads(report.stdout) == {"format": 1, "events": []}
    assert not report.stderr
