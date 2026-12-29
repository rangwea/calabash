"""Offline acceptance for a packaged native app using only synthetic tool data.

Run from the repository: uv run python -m scripts.check_electron_package [App path].
"""

import base64
import io
import json
import os
import pathlib
import queue
import re
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request

from service.tools.tool_templates import base_template

root = pathlib.Path(__file__).resolve().parents[1]
if len(sys.argv) > 1:
    package = pathlib.Path(sys.argv[1]).resolve()
    app = package / ("resources" if os.name == "nt" else "Contents/Resources")
else:
    app = pathlib.Path(json.loads((root / "dist/electron/package-layout.json").read_text())["resources"])
with tempfile.TemporaryDirectory(prefix="calabash-installed-smoke-") as temporary:
    env = {
        **os.environ,
        "HOME": temporary,
        "USERPROFILE": temporary,
        "PYTHONUTF8": "1",
        "PATH": str(pathlib.Path(os.environ["SystemRoot"]) / "System32") if os.name == "nt" else "/usr/bin:/bin",
        "CALABASH_FRONTEND_RUNTIME": str(app / "calabash/frontend-runtime"),
        "CALABASH_HARNESS_EMBEDDED": "1",
    }
    binary = app / "calabash/backend" / ("calabash-backend.exe" if os.name == "nt" else "calabash-backend")
    with open(pathlib.Path(temporary) / "executor.log", "w+") as error:
        process = subprocess.Popen(
            [str(binary)],
            cwd=temporary,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=error,
            text=True,
            encoding="utf-8",
        )
        sequence = 0
        responses = queue.Queue()
        def collect():
            for line in process.stdout:
                responses.put(line)
            responses.put(None)
        threading.Thread(target=collect, daemon=True).start()

        def call(method, params):
            global sequence
            sequence += 1
            process.stdin.write(
                json.dumps({"id": str(sequence), "method": method, "params": params})
                + "\n"
            )
            process.stdin.flush()
            try:
                line = responses.get(timeout=120)
            except queue.Empty:
                raise TimeoutError(method) from None
            if not line:
                error.seek(0)
                raise RuntimeError(error.read()[-4000:])
            result = json.loads(line)
            if "error" in result:
                error.seek(0)
                raise RuntimeError(str(result) + "\n" + error.read()[-4000:])
            return result["result"]

        try:
            assert call("tools.list", {}) == []
            from openpyxl import Workbook

            book = Workbook()
            book.active.append(["Group", "Amount"])
            book.active.append(["SampleA", 5])
            book.active.append(["SampleA", 10])
            stream = io.BytesIO()
            book.save(stream)
            items = []
            for fmt, data in [("xlsx", stream.getvalue()), ("csv", b"Group,Total\nSampleA,15")]:
                ticket = call("library.action", {"operation": "example_begin", "arguments": {"format": fmt}})["ticket"]
                call("library.action", {"operation": "example_upload", "arguments": {"ticket": ticket, "offset": 0, "data": base64.b64encode(data).decode()}})
                items.append({"ticket": ticket, "sheet": 0, "header": 1})
            analysis = call("library.action", {"operation": "analyze_examples", "arguments": {"items": items}})
            assert any(f["kind"] == "sum" for f in analysis["facts"]) and "SampleA" not in json.dumps(analysis)
            instructions = call("agent.call", {"session": "smoke", "call_id": "instructions", "operation": "instructions",
                                               "arguments": {}, "requested_preset": None})
            assert 'item["id"] for item in sdk.inputs()' in instructions["skill"]
            # A separate draft exercises the packaged ASGI path without a live model.
            example = base_template("demo", "acceptance")
            example["tool.json"] = json.dumps({**json.loads(example["tool.json"]), "example": {"operation": "copy_table"}})
            example["frontend/App.tsx"] = "export default function App(){return <main>Sample</main>}"
            example["backend/main.py"] = """
def setup(app, sdk):
    @app.get('/api/copy', operation_id='copy_table', response_model=int)
    def copy_table(file_id: str) -> int:
        out = sdk.output_path('copy.xlsx')
        out.write_bytes(sdk.input_path(file_id).read_bytes())
        sdk.add_result(out)
        return 1
"""
            for path, content in example.items():
                call("agent.call", {"session": "example", "call_id": str(sequence), "operation": "write_tool_file",
                     "arguments": {"project": "demo", "name": "acceptance", "path": path, "content": content}, "requested_preset": None})
            preview = call("workspace.preview", {"session": "example", "refresh": False})

            def check_example(expected):
                items = []
                for content in (stream.getvalue(), expected):
                    ticket = call("library.action", {"operation": "example_begin", "arguments": {"format": "xlsx"}})["ticket"]
                    call("library.action", {"operation": "example_upload", "arguments": {"ticket": ticket, "offset": 0, "data": base64.b64encode(content).decode()}})
                    items.append({"ticket": ticket, "sheet": 0, "header": 1})
                return call("workspace.accept_example", {"session": "example", "revision": preview["revision"],
                              "items": items, "confirmed": True, "order": "ordered"})

            report = check_example(stream.getvalue())
            assert report["state"] == "passed" and report["actual"] == 2, report
            book.active["A2"] = "LocalOnly"
            changed = io.BytesIO()
            book.save(changed)
            report = check_example(changed.getvalue())
            assert report["state"] == "mismatch" and "LocalOnly" not in json.dumps(report)
            local = call("library.action", {"operation": "example_differences", "arguments": {
                "session": "example", "revision": preview["revision"], "ticket": report["detailTicket"]}})
            assert local["details"] == [dict(row=2, column=1, expected="LocalOnly", actual="SampleA")]
            call("workspace.close", {"session": "example"})
            from scripts.office_library_smoke import BACKEND
            files = base_template("demo", "installed_smoke")
            files["MEMORY.md"] = "Keep the saved message across refreshes."
            files["backend/main.py"] += """
    install_office_smoke(app, sdk)

    @app.get('/api/runtime-pid')
    async def runtime_pid():
        import os
        return {'pid': os.getpid()}

    from fastapi import HTTPException
    @app.get('/api/invalid-amount')
    def invalid_amount():
        raise HTTPException(400, detail={'field': 'amount', 'row': 3, 'reason': 'number'})

""" + BACKEND
            for path, content in files.items():
                call(
                    "agent.call",
                    {
                        "session": "smoke",
                        "call_id": "write-" + str(sequence),
                        "operation": "write_tool_file",
                        "arguments": {
                            "project": "demo",
                            "name": "installed_smoke",
                            "path": path,
                            "content": content,
                        },
                        "requested_preset": None,
                    },
                )
            result = call(
                "agent.call",
                {
                    "session": "smoke",
                    "call_id": "check",
                    "operation": "check_tool_build",
                    "arguments": {"project": "demo", "name": "installed_smoke"},
                    "requested_preset": None,
                },
            )
            assert result["state"] == "passed", result
            value = call("workspace.preview", {"session": "smoke", "refresh": False})
            parsed = urllib.parse.urlsplit(value["url"])
            token = urllib.parse.parse_qs(parsed.query)["session"][0]
            origin = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
            invalid = urllib.request.Request(origin + "/api/invalid-amount", headers={"Authorization": "Bearer " + token})
            try:
                urllib.request.urlopen(invalid, timeout=10)
            except urllib.error.HTTPError as error:
                assert error.code == 400
                hint = urllib.parse.unquote(error.headers["X-Calabash-Validation"])
                assert hint == json.load(error)["error"]["message"] == "第 3 行，金额不是有效数字，请检查后重试"
            else:
                raise AssertionError("Invalid amount was accepted")
            page = urllib.request.Request(origin + "/", headers={"Authorization": "Bearer " + token})
            with urllib.request.urlopen(page, timeout=10) as response:
                html = response.read().decode()
            modules = re.findall(r'src="(/assets/[^"?]+\.js)"', html)
            assert modules, "Preview must use the verified production build"
            for module in ["/api/sdk/runtime-guard.js", *modules]:
                resource = urllib.request.Request(origin + module, headers={"Authorization": "Bearer " + token})
                with urllib.request.urlopen(resource, timeout=10) as response:
                    assert response.status == 200, module
                    assert "javascript" in response.headers.get("Content-Type", ""), module
                    assert response.read(), module
            request = urllib.request.Request(
                origin + "/api/message",
                data=json.dumps({"text": "Installed runtime"}).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + token,
                },
            )
            result = json.load(urllib.request.urlopen(request, timeout=10))
            assert result["message"] == "Installed runtime", result
            from scripts.office_library_smoke import verify
            verify(origin, token)
            value = call("workspace.preview", {"session": "smoke", "refresh": True})
            parsed = urllib.parse.urlsplit(value["url"])
            token = urllib.parse.parse_qs(parsed.query)["session"][0]
            origin = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
            request = urllib.request.Request(origin + "/api/message", headers={"Authorization": "Bearer " + token})
            assert json.load(urllib.request.urlopen(request, timeout=10)) == {"message": "Installed runtime"}
            database = pathlib.Path(temporary) / ".calabash/tools/demo/installed_smoke/data.sqlite"
            assert database.is_file(), "Tool database must be directly under the tool directory"
            assert call("workspace.publish", {"session": "smoke", "expected": value["revision"], "replace_revision": "", "confirmed": True})["saved"]
            memory = call("library.action", {"operation": "memory", "arguments": {"project": "demo", "name": "installed_smoke"}})
            assert memory["content"] == files["MEMORY.md"]
            assert memory["revision"] == value["revision"]
            official = call("tools.open", {"project": "demo", "name": "installed_smoke"})
            parsed = urllib.parse.urlsplit(official["url"])
            token = urllib.parse.parse_qs(parsed.query)["session"][0]
            origin = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
            request = urllib.request.Request(origin + "/api/message", headers={"Authorization": "Bearer " + token})
            assert json.load(urllib.request.urlopen(request, timeout=10)) == {"message": "Installed runtime"}
            pid_request = urllib.request.Request(origin + "/api/runtime-pid", headers={"Authorization": "Bearer " + token})
            assert json.load(urllib.request.urlopen(pid_request, timeout=10))["pid"] == process.pid
            tasks = call("schedules.action", {"operation": "tasks", "arguments": {"project": "demo", "name": "installed_smoke"}})
            assert tasks and tasks[0]["name"] == "export_saved_message", tasks
            rows = call("schedules.action", {"operation": "create", "arguments": {"project": "demo", "name": "installed_smoke", "task": tasks[0]["name"], "minutes": 60, "confirmed": True}})
            call("schedules.action", {"operation": "run", "arguments": {"id": rows[0]["id"], "confirmed": True}})
            import time
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                plans = call("schedules.action", {"operation": "list", "arguments": {}})
                if plans[0]["status"] != "running":
                    break
                time.sleep(.05)
            assert plans[0]["status"] == "succeeded", plans
            call("schedules.action", {"operation": "remove", "arguments": {"id": rows[0]["id"], "confirmed": True}})
            assert call("app.prepare_exit", {}) is True
            print(
                "PASS installed frozen runtime: no system Node/Python; real draft, React build, preview, tool-root SQLite state across refresh and publication, shared Python PID, authorized scheduled task, Python API and tool-owned Excel/Word library processing; no source cwd"
            )
        except BaseException:
            # Only the isolated synthetic executor is captured here, never a user profile.
            error.flush()
            error.seek(0)
            print("Isolated executor diagnostics:\n" + error.read()[-12000:], file=sys.stderr)
            raise
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(timeout=10)
