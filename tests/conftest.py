from __future__ import annotations

import os
import socket
import subprocess
import sys
import time

import httpx
import pytest

from harness.connectors.api import ApiConnector

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def child_env(data_dir: str, runs_dir: str, url: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "PYTHONUTF8": "1",
            "PYTHONPATH": REPO_ROOT,
            "MOCKERP_DATA_DIR": data_dir,
            "HARNESS_RUNS_DIR": runs_dir,
            "MOCKERP_URL": url,
        }
    )
    return env


def start_erp(tmp_path, label: str = "erp"):
    """Start a real mock-ERP process, separate from the test process.

    In-process TestClient would be faster, but the crash tests need the ERP to
    outlive a killed agent -- which is the entire guarantee under test.
    """
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    data_dir = str(tmp_path / label / "erp")
    runs_dir = str(tmp_path / label / "runs")

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "mockerp.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "error",
        ],
        cwd=REPO_ROOT,
        env=child_env(data_dir, runs_dir, url),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            output = (proc.stdout.read() or b"").decode("utf-8", "replace")
            raise RuntimeError(f"ERP exited early:\n{output}")
        try:
            httpx.get(f"{url}/describe", timeout=0.5)
            break
        except httpx.HTTPError:
            time.sleep(0.1)
    else:
        proc.kill()
        raise RuntimeError("ERP did not start in time")

    return {"url": url, "data_dir": data_dir, "runs_dir": runs_dir, "proc": proc}


def stop_erp(instance) -> None:
    proc = instance["proc"]
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture
def erp(tmp_path):
    instance = start_erp(tmp_path)
    yield instance
    stop_erp(instance)


@pytest.fixture
def erp_pair(tmp_path):
    """Two independent ERPs, so each access path gets a pristine target.

    Running both connectors against one ERP would prove nothing: the second run
    would be graded against state the first one created.
    """
    instances = [start_erp(tmp_path, "erp_a"), start_erp(tmp_path, "erp_b")]
    yield instances
    for instance in instances:
        stop_erp(instance)


@pytest.fixture
def connector(erp):
    client = ApiConnector(erp["url"])
    yield client
    client.close()


def run_harness(erp, *args: str) -> subprocess.CompletedProcess:
    """Invoke the harness CLI as a child process so it can really be killed."""
    return subprocess.run(
        [sys.executable, "-m", "harness.cli", *args, "--url", erp["url"]],
        cwd=REPO_ROOT,
        env=child_env(erp["data_dir"], erp["runs_dir"], erp["url"]),
        capture_output=True,
        text=True,
        timeout=180,
    )
