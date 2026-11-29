"""Opt-in Windows/local pilot. Starts independent loopback HTTP object storage and UmEkO."""
from __future__ import annotations

import asyncio
import getpass
import io
import json
import logging
import re
import traceback
import os
from pathlib import Path
import socket
import threading
import time

import boto3
from botocore.config import Config
import httpx
import httpx2
import uvicorn
from a2a import types as a2a
from a2a.client import ClientConfig, ClientFactory
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from PIL import Image, ImageDraw
from tempfile import TemporaryDirectory

from umeko.config import ModelConfig, Settings
from umeko.host.identities import SCOPES
from umeko.host.storage import Store
from umeko.host.virtual_workspace import S3Blobs, VirtualTaskCheckpoint
from umeko.server.app import create_app

BUCKET = "umeko-isolated-vfs-fixtures"


def png():
    image = Image.new("RGB", (224, 224), "white")
    ImageDraw.Draw(image).rectangle((57, 50, 168, 178), fill="blue")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


async def a2a_task(base, token, source):
    photo = png()
    async with httpx.AsyncClient(headers={"Authorization": "Bearer " + token, "A2A-Version": "1.0"},
                                 trust_env=False, timeout=180) as http:
        client = await ClientFactory(ClientConfig(httpx_client=http, streaming=False)).create_from_url(base)
        prompt = (
            "This is a synthetic tool integration test. Explicitly call read_image on "
            "attachments/fixture.png even if the image is visible already. Use fetch_url "
            f"in download mode on {source} and save it at generate/fixture-download.txt. "
            "Use submit_results with text containing the English color of the filled rectangle "
            "in the image, and attach generate/fixture-download.txt. Do not paste the file contents."
        )
        request = a2a.SendMessageRequest(message=a2a.Message(message_id="live-a2a-vfs", role=a2a.Role.ROLE_USER,
            parts=[a2a.Part(text=prompt), a2a.Part(raw=photo, filename="fixture.png", media_type="image/png")]))
        events = [e async for e in client.send_message(request)]
        task_id = next((e.task.id for e in events if e.HasField("task")), None)
        assert task_id, "A2A did not return a task id"
        for _ in range(300):
            task = await client.get_task(a2a.GetTaskRequest(id=task_id))
            if task.status.state == a2a.TaskState.TASK_STATE_COMPLETED:
                break
            if task.status.state in (a2a.TaskState.TASK_STATE_FAILED, a2a.TaskState.TASK_STATE_CANCELED):
                details = (await http.get(f"{base}/v1/tasks/{task_id}")).json()
                message = str(details.get("error") or details.get("reply") or "")
                message = re.sub(r"sk-[A-Za-z0-9_-]+|Bearer\s+[A-Za-z0-9._-]+", "[redacted]", message)
                print("A2A failure", task.status.state, message[:400], flush=True)
                raise RuntimeError("A2A task did not complete")
            await asyncio.sleep(.5)
        else:
            raise TimeoutError("A2A task timed out")
        view = (await http.get(f"{base}/v1/tasks/{task_id}/results")).json()
        found = next((item for item in view["files"] if item["path"] == "generate/fixture-download.txt"), None)
        assert found is not None, "A2A completed but did not deliver the downloaded fixture"
        assert "blue" in view["text"].casefold(), "Kimi did not identify the fixture color"
        assert found["path"] == "generate/fixture-download.txt"
        return task_id, photo


async def mcp_task(base, token):
    async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}, trust_env=False, timeout=60) as http:
        async with Client(streamable_http_client(base + "/mcp", http_client=http), cache=None) as client:
            names = {item.name for item in (await client.list_tools()).tools}
            assert {"submit_task", "get_task", "read_results"} <= names
            response = await client.call_tool("submit_task", {"prompt":
                "Call write_file to save exactly VFS_MCP_OK in generate/mcp.txt; "
                "then call submit_results and include generate/mcp.txt as a file."})
            assert not response.is_error, "MCP submit_task failed"
            task = response.structured_content
            for _ in range(300):
                response = await client.call_tool("get_task", {"task_id": task["id"]})
                assert not response.is_error
                task = response.structured_content
                if task["status"] in ("completed", "failed", "cancelled"):
                    break
                await asyncio.sleep(.5)
            assert task["status"] == "completed", "MCP task did not complete"
            results = await client.call_tool("read_results", {"task_id": task["id"]})
            assert not results.is_error
            assert results.structured_content["ready"]
            return task["id"]


def observe_tool_names(store, task_id):
    with store.connect() as db:
        return {json.loads(row["data"]).get("name") for row in db.execute(
            "SELECT data FROM service_task_events WHERE task_id=? AND type='tool.completed'", (task_id,))}


class LoopbackObjectFixture:
    """Independent HTTP object fixture for PUT/GET when Moto is unavailable."""
    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import unquote, urlsplit

        self._objects = {}
        self._lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def reply(self, status, body=b"", media_type="application/octet-stream"):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Type", media_type)
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_PUT(self):
                key = unquote(urlsplit(self.path).path)
                length = int(self.headers.get("Content-Length", "0"))
                if length > 8 * 1024 * 1024:
                    return self.reply(413)
                if "/" in key.lstrip("/"):
                    value = self.rfile.read(length)
                    with fixture._lock:
                        fixture._objects[key] = value
                self.reply(200)

            def do_GET(self):
                parsed = urlsplit(self.path)
                with fixture._lock:
                    value = fixture._objects.get(unquote(parsed.path))
                    count = len(fixture._objects)
                if "list-type" in parsed.query:
                    return self.reply(200, f"<ListBucketResult><KeyCount>{count}</KeyCount></ListBucketResult>".encode(),
                                      "application/xml")
                self.reply(404 if value is None else 200, value or b"")

        fixture = self
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self):
        self._thread.start()

    def get_host_and_port(self):
        return self._server.server_address

    def stop(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

def download_fixture(host):
    """Bind one immutable synthetic payload on an isolated host-only adapter."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from ipaddress import ip_address

    ip = ip_address(host)
    if ip.version != 4 or not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified:
        raise ValueError("fixture address must be an isolated private host adapter")
    body = b"UMEKO_VFS_FIXTURE_MARKER\n" + b"Protocol integration fixture.\n" * 50

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):
            if self.path != "/fixture.txt":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer((host, 0), Handler)
    return server, f"http://{host}:{server.server_address[1]}/fixture.txt", body

def run(key, source, expected):
    logging.disable(logging.CRITICAL)
    try:
        from moto.server import ThreadedMotoServer
    except ImportError:
        objects = LoopbackObjectFixture()
    else:
        objects = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
    objects.start()
    try:
        _, port = objects.get_host_and_port()
        def make_object_client():
            return boto3.client("s3", endpoint_url=f"http://127.0.0.1:{port}", region_name="us-east-1",
                                                                aws_access_key_id="virtual-fixture", aws_secret_access_key="local-test-do-not-use",
                                config=Config(request_checksum_calculation="when_required",
                                              response_checksum_validation="when_required",
                                              s3={"addressing_style": "path"}))
        first = make_object_client()
        first.create_bucket(Bucket=BUCKET)
        print("LOCAL_S3_HTTP ready", type(objects).__name__, flush=True)
        with TemporaryDirectory(prefix="umeko-vfs-lab-") as tmp:
            root = Path(tmp)
            os.environ["UMEKO_SKILL_DIR"] = str(root / "skills")
            database_url = os.environ.get("UMEKO_TEST_POSTGRES_URL")
            catalog = Store(root / "catalog.sqlite3", database_url=database_url)
            checkpoints = VirtualTaskCheckpoint(catalog, blobs=S3Blobs(first, BUCKET, namespace="local-smoke"))
            settings = Settings(ModelConfig("kimi-for-coding", key, "https://api.kimi.com/coding/v1"),
                                text_model_vision=True, task_workers=1, task_timeout_seconds=240, serve_ui=False)
            app = create_app(settings, data_root=root / "scratch", workspace_root=root / "out",
                             experimental_task_checkpoint=checkpoints)
            app.state.agent_service.agent_registry.save({"slug":"vfs-smoke", "name":"VFS Smoke",
                                       "description":"Synthetic protocol pilot", "skill_names":[]})
            account = app.state.identity_store.create("synthetic-vfs-protocol", sorted(SCOPES))
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                base = f"http://127.0.0.1:{listener.getsockname()[1]}/agent/vfs-smoke"
                server = uvicorn.Server(uvicorn.Config(app, log_level="critical", lifespan="on"))
                thread = threading.Thread(target=server.run, kwargs={"sockets":[listener]}, daemon=True)
                thread.start()
                try:
                    for _ in range(500):
                        if server.started:
                            break
                        if not thread.is_alive():
                            raise RuntimeError("local UmEkO server exited during startup")
                        time.sleep(.02)
                    else:
                        raise TimeoutError("local UmEkO startup timed out")
                    # Independent clients reopen only SQL and the S3 API, never the worker's scratch path.
                    reader = VirtualTaskCheckpoint(Store(root / "catalog.sqlite3", database_url=database_url),
                                 blobs=S3Blobs(make_object_client(), BUCKET, namespace="local-smoke"))
                    a2a_id, photo = asyncio.run(a2a_task(base, account["token"], source))
                    names = observe_tool_names(app.state.store, a2a_id)
                    assert {"read_image", "fetch_url"} <= names, "A2A did not exercise both required tools"
                    snapshot = reader.workspace(a2a_id).snapshot()
                    contents = snapshot.entries["generate/fixture-download.txt"]
                    assert contents == expected, "object body differs from the served fixture"
                    assert snapshot.entries["attachments/fixture.png"] == photo
                    print("A2A completed; Kimi identified blue; fetch_url and read_image confirmed; "
                          f"independent S3 reader verified {len(contents)} downloaded bytes and untouched PNG", flush=True)
                    mcp_id = asyncio.run(mcp_task(base, account["token"]))
                    body = reader.workspace(mcp_id).read_file("generate/mcp.txt")
                    assert body.rstrip() == b"VFS_MCP_OK"
                    print("MCP initialize/list/submit/get/read_results completed; independent S3 reader verified bytes", flush=True)
                finally:
                    server.should_exit = True
                    thread.join(timeout=12)
            print("OBJECTS", first.list_objects_v2(Bucket=BUCKET).get("KeyCount"), flush=True)
    finally:
        objects.stop()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture-bind", required=True)
    options = parser.parse_args()
    secret = getpass.getpass("Kimi key (hidden): ")
    fixture, source, expected = download_fixture(options.fixture_bind)
    fixture_thread = threading.Thread(target=fixture.serve_forever, daemon=True)
    fixture_thread.start()
    try:
        run(secret, source, expected)
    except Exception as exc:
        message = str(exc)
        if secret:
            message = message.replace(secret, "[redacted]")
        message = re.sub(r"sk-[A-Za-z0-9_-]+|Bearer\s+[A-Za-z0-9._-]+", "[redacted]", message)
        print("Pilot failed:", type(exc).__name__, message[:400],
              [(Path(frame.filename).name, frame.name, frame.lineno)
               for frame in traceback.extract_tb(exc.__traceback__)[-5:]], flush=True)
        raise SystemExit(1) from None
    finally:
        fixture.shutdown()
        fixture.server_close()
        fixture_thread.join()
