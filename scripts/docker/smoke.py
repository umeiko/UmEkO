"""Check a locally built image in an isolated Compose project, without a model or browser."""
import argparse
import logging
import os
from pathlib import Path
import secrets
import subprocess
import tempfile

import httpx

ROOT = Path(__file__).resolve().parents[2]
VERSION = "/admin/v1/version"


def verify(web: str, admin: str, credentials: dict[str, str], commit: str, *, first: bool) -> None:
    with httpx.Client(base_url=web, trust_env=False, timeout=10) as client:
        for route in ("/health", "/", "/guide/"):
            client.get(route).raise_for_status()
        if client.get(VERSION).status_code != 404:
            raise RuntimeError("Administration is exposed on the workbench port")
    with httpx.Client(base_url=admin, trust_env=False, timeout=10) as client:
        client.get("/").raise_for_status()
        if client.get(VERSION).status_code != 401:
            raise RuntimeError("Missing authentication check")
        client.post("/admin/login", json=credentials).raise_for_status()
        metadata = client.get(VERSION).raise_for_status().json()
        if not metadata["build_time"] or (commit and metadata["commit"] != commit):
            raise RuntimeError("Unexpected build metadata")
        browser = "/admin/v1/browser"
        path = "/opt/chrome/chrome"
        if first:
            client.put(browser, json={"enabled": False, "executable_path": path}).raise_for_status()
        state = client.get(browser).raise_for_status().json()
        if state["enabled"] or state["executable_path"] != path or not state["dependencies_installed"]:
            raise RuntimeError("Browser dependency or persisted setting check failed")
        client.post("/admin/logout").raise_for_status()
        if client.get(VERSION).status_code != 401:
            raise RuntimeError("Logout did not revoke access")


def smoke(image: str, commit: str, config: Path) -> None:
    project = "umeko-smoke-" + secrets.token_hex(8)
    credentials = {"username": "test_owner", "password": secrets.token_hex(24)}
    config.write_text(f"UMEKO_ADMIN_USERNAME={credentials['username']}\n"
                      f"UMEKO_ADMIN_PASSWORD={credentials['password']}\n", encoding="utf-8")
    env = dict(os.environ, UMEKO_IMAGE=image, UMEKO_ENV_FILE=str(config), UMEKO_WEB_PORT="0", UMEKO_ADMIN_PORT="0")
    cmd = ["docker", "compose", "--env-file", "docker.env.example", "-f", "compose.yaml", "-p", project]

    def compose(*args: str) -> str:
        return subprocess.check_output([*cmd, *args], cwd=ROOT, env=env, text=True).strip()

    try:
        for first in (True, False):
            compose("up", "--wait", "--wait-timeout", "100", "--force-recreate", "--no-build", "--pull", "never")
            web = "http://" + compose("port", "umeko", "8080")
            admin = "http://" + compose("port", "umeko", "9000")
            verify(web, admin, credentials, commit, first=first)
    finally:
        compose("down", "--volumes")
    logging.info("Image %s passed first boot, authentication, version and volume reuse checks", image)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    parser.add_argument("--commit", default="")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="umeko-docker-") as temp:
        smoke(options.image, options.commit, Path(temp) / "fixture.env")
