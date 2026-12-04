import concurrent.futures
import json
import os
import selectors
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from engineer_drill.client import APIClient
from engineer_drill.config import DrillError


class CLITests(unittest.TestCase):
    def start_server(self, temp, *args):
        env = {
            **os.environ,
            "XDG_CONFIG_HOME": temp,
            "XDG_DATA_HOME": temp,
            "ENGINEER_DRILL_API_TOKEN": "",
        }
        process = subprocess.Popen(
            [sys.executable, "-m", "engineer_drill", "serve", "--port", "0", *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(self.stop_server, process)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(20), "Server did not start")
        line = process.stdout.readline()
        self.assertIn("listening on http://", line)
        return process, APIClient(line.strip().split()[-1]), env

    @staticmethod
    def stop_server(process):
        if process.poll() is None:
            process.terminate()
        try:
            process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()

    def test_serve_and_remote_stats_share_the_same_history(self):
        with tempfile.TemporaryDirectory() as temp:
            process, client, env = self.start_server(temp, "--demo")
            try:
                question = client.next_question()
                client.reveal(question["id"])
                client.rate(question["id"], "good", "My reasoning.")
                result = subprocess.run(
                    [sys.executable, "-m", "engineer_drill", "--server", client.url, "--stats"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=True,
                )
                self.assertEqual(json.loads(result.stdout)["reviews"], 1)
                process.terminate()
                self.assertEqual(process.wait(10), 0)
            finally:
                client.close()
                self.stop_server(process)

    def test_server_logs_requests_and_lifecycle_to_stderr_by_default(self):
        with tempfile.TemporaryDirectory() as temp:
            process, client, _env = self.start_server(temp, "--demo")
            try:
                self.assertEqual(client.request("GET", "/health")["status"], "ok")
                process.terminate()
                stdout, stderr = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0)
                self.assertEqual(stdout, "")  # Only the initial listening URL goes to stdout.
                self.assertRegex(stderr, r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ INFO")
                self.assertIn("server_started", stderr)
                self.assertIn("request_started", stderr)
                self.assertIn("method=GET path=/health", stderr)
                self.assertIn("status=200 duration_ms=", stderr)
                self.assertIn("server_stopped", stderr)
            finally:
                client.close()
                self.stop_server(process)

    def test_warning_log_level_suppresses_successful_access_logs(self):
        with tempfile.TemporaryDirectory() as temp:
            process, client, _env = self.start_server(temp, "--demo", "--log-level", "warning")
            try:
                self.assertEqual(client.request("GET", "/health")["status"], "ok")
                process.terminate()
                _stdout, stderr = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0)
                self.assertEqual(stderr, "")
            finally:
                client.close()
                self.stop_server(process)

    def test_hangup_stops_the_owned_agent_process_group(self):
        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp) / "agent.pid"
            script = f"import os,time; from pathlib import Path; Path({str(marker)!r}).write_text(str(os.getpid())); time.sleep(30)"
            config = Path(temp) / "config.toml"
            config.write_text(
                "[agent]\ncommand = " + json.dumps([sys.executable, "-c", script]) + "\n"
            )
            process, client, _env = self.start_server(temp, "--config", str(config))
            with concurrent.futures.ThreadPoolExecutor() as pool:
                future = pool.submit(client.next_question)
                try:
                    deadline = time.monotonic() + 20
                    while not marker.exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(marker.exists(), "Agent did not start")
                    agent_pid = int(marker.read_text())
                    process.send_signal(signal.SIGHUP)
                    self.assertEqual(process.wait(10), 0)
                    with self.assertRaises(DrillError):
                        future.result(10)
                    with self.assertRaises(ProcessLookupError):
                        os.kill(agent_pid, 0)
                finally:
                    client.close()
                    self.stop_server(process)


if __name__ == "__main__":
    unittest.main()
