import asyncio
import hashlib
import os
import signal
import sys
from pathlib import Path
from textwrap import dedent

import pytest

from parselbox import Parselbox
from parselbox.main import DENO_CACHE_DIR, DENO_SANDBOX_DIR

pytestmark = pytest.mark.asyncio


class TestCoreExecution:
    async def test_basic_execution(self):
        async with Parselbox() as sandbox:
            result = await sandbox.execute_code("x = 10 + 32; x")
            assert result.output == 42

    async def test_globals_injection(self):
        params = {"user_name": "Alice", "score": 100}
        async with Parselbox(globals=params) as sandbox:
            result = await sandbox.execute_code("f'{user_name} has {score} points'")
            assert result.output == "Alice has 100 points"

    async def test_state_persistence(self):
        async with Parselbox() as sandbox:
            await sandbox.execute_code("x = 500")
            result = await sandbox.execute_code("x + 1")
            assert result.output == 501

    async def test_syntax_error(self):
        async with Parselbox() as sandbox:
            result = await sandbox.execute_code("def broken_code(")
            assert result.is_success is False
            assert "SyntaxError" in result.error

    async def test_return_complex_types(self):
        async with Parselbox() as sandbox:
            code = dedent(
                """
                data = {
                    "list": [1, 2, 3],
                    "dict": {"a": 1, "b": 2},
                    "bool": True,
                    "none": None
                }
                data
            """
            )
            result = await sandbox.execute_code(code)
            assert result.output.get("list") == [1, 2, 3]
            assert result.output.get("dict") == {"a": 1, "b": 2}
            assert result.output.get("bool") is True
            assert result.output.get("none") is None

    async def test_output_types(self):
        async with Parselbox() as sandbox:
            assert (await sandbox.execute_code("42")).output == 42
            assert (await sandbox.execute_code('"hello"')).output == "hello"
            assert (await sandbox.execute_code("[1, 2, 3]")).output == [1, 2, 3]
            assert (await sandbox.execute_code('{"a": 1}')).output == {"a": 1}
            assert (await sandbox.execute_code("True")).output is True
            assert (await sandbox.execute_code("None")).output is None

    async def test_error_propagation(self):
        async with Parselbox() as sandbox:
            r = await sandbox.execute_code("1/0")
            assert not r.is_success
            assert "ZeroDivisionError" in r.error


class TestStdoutStderr:
    async def test_stdout_capture(self):
        async with Parselbox() as sandbox:
            result = await sandbox.execute_code(
                dedent("""
                print("Hello")
                print("World")
                42
            """)
            )
            assert result.is_success
            assert result.output == 42
            assert result.stdout == "Hello\nWorld\n"

    async def test_stderr_capture(self):
        async with Parselbox() as sandbox:
            result = await sandbox.execute_code(
                dedent("""
                import sys
                print("error message", file=sys.stderr)
                "done"
            """)
            )
            assert result.is_success
            assert result.output == "done"
            assert result.stderr == "error message\n"

    async def test_stdout_on_error(self):
        async with Parselbox() as sandbox:
            result = await sandbox.execute_code(
                dedent("""
                print("before")
                raise ValueError("oops")
            """)
            )
            assert result.is_success is False
            assert "ValueError" in result.error
            assert result.stdout == "before\n"

    async def test_stdout_cleared_between_executions(self):
        async with Parselbox() as sandbox:
            result1 = await sandbox.execute_code('print("first")')
            result2 = await sandbox.execute_code('print("second")')
            assert result1.stdout == "first\n"
            assert result2.stdout == "second\n"

    async def test_no_stdout_returns_none_or_empty(self):
        async with Parselbox() as sandbox:
            result = await sandbox.execute_code("1 + 1")
            assert result.stdout is None


class TestSerialization:
    async def test_shadowed_builtins_do_not_break_results(self):
        async with Parselbox() as sandbox:
            for name in ("id", "str", "isinstance", "hasattr", "repr", "type"):
                result = await sandbox.execute_code(f'{name} = 5\n{{"a": 1}}')
                assert result.is_success, f"shadowing {name!r} broke serialization"
                assert result.output == {"a": 1}

    async def test_serialization_sets_and_tuples(self):
        async with Parselbox() as sandbox:
            code = dedent(
                """
                s = {1, 2, 3}
                t = (4, 5, 6)
                {"set": s, "tuple": t}
            """
            )
            result = await sandbox.execute_code(code)
            assert sorted(result.output["set"]) == [1, 2, 3]
            assert result.output["tuple"] == [4, 5, 6]

    async def test_serialization_datetime(self):
        async with Parselbox() as sandbox:
            code = dedent(
                """
                import datetime
                d = datetime.date(2023, 10, 27)
                t = datetime.datetime(2023, 10, 27, 12, 0, 0)
                {"date": d, "time": t}
            """
            )
            result = await sandbox.execute_code(code)
            assert result.output["date"] == "2023-10-27"
            assert "2023-10-27" in result.output["time"]

    async def test_serialization_circular_reference(self):
        async with Parselbox() as sandbox:
            code = dedent(
                """
                a = {"name": "A"}
                b = {"name": "B", "parent": a}
                a["child"] = b
                a
            """
            )
            result = await sandbox.execute_code(code)
            assert result.output["name"] == "A"
            assert result.output["child"]["name"] == "B"
            cycle = result.output["child"]["parent"]
            assert cycle["type"] == "circular_reference"
            assert "'name': 'A'" in cycle["repr"]

    async def test_serialization_custom_object(self):
        async with Parselbox() as sandbox:
            code = dedent(
                """
                class User:
                    def __init__(self, id):
                        self.id = id
                    def __repr__(self):
                        return f"<User id={self.id}>"
                User(123)
            """
            )
            result = await sandbox.execute_code(code)
            assert result.output["type"] == "not_serializable"
            assert result.output["repr"] == "<User id=123>"

    async def test_nan_serializes_as_null(self):
        async with Parselbox() as sandbox:
            result = await sandbox.execute_code("float('nan')")
            assert result.output is None

    async def test_infinity_serializes_as_null(self):
        async with Parselbox() as sandbox:
            result = await sandbox.execute_code("float('inf')")
            assert result.output is None


class TestCrashRecovery:
    async def test_process_crash_recovers(self):
        async with Parselbox(timeout=5) as sandbox:

            async def kill_soon():
                await asyncio.sleep(0.1)
                sandbox._proc.kill()

            asyncio.create_task(kill_soon())

            result = await sandbox.execute_code("import time; time.sleep(5)")
            assert not result.is_success
            assert "restarted" in result.error.lower()

            result = await sandbox.execute_code("1 + 1")
            assert result.is_success
            assert result.output == 2

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX liveness check")
    async def test_sandbox_exits_when_host_dies(self):
        host = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            HOST_SCRIPT,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        deno_pid = int(await asyncio.wait_for(host.stdout.readline(), 60))
        host.kill()
        await host.wait()

        for _ in range(50):
            if not _alive(deno_pid):
                break
            await asyncio.sleep(0.1)
        else:
            os.kill(deno_pid, signal.SIGKILL)
            pytest.fail("sandbox process outlived its host")


HOST_SCRIPT = """
import asyncio
from parselbox import Parselbox

async def main():
    sbx = Parselbox()
    await sbx.connect()
    print(sbx._proc.pid, flush=True)
    await asyncio.sleep(120)

asyncio.run(main())
"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except OSError:
        return True


def _clear_current_snapshot() -> str:
    bootstrap = (DENO_SANDBOX_DIR / "bootstrap.py").read_bytes()
    setup_hash = hashlib.sha256(bootstrap).hexdigest()[:16]
    pattern = f"parselbox-*-{setup_hash}.snapshot"
    for f in Path(DENO_CACHE_DIR).glob(pattern):
        f.unlink()
    return pattern


class TestStartupSnapshot:
    async def test_memory_snapshot_is_saved_and_restored(self):
        pattern = _clear_current_snapshot()

        async with Parselbox() as sandbox:
            await sandbox.execute_code("1")
        assert list(Path(DENO_CACHE_DIR).glob(pattern))

        async with Parselbox() as sandbox:
            result = await sandbox.execute_code("x = 41; x + 1")
            assert result.output == 42

    async def test_other_versions_snapshots_survive(self):
        other = Path(DENO_CACHE_DIR) / "parselbox-0.0.0-0000000000000000.snapshot"
        other.write_bytes(b"other version")
        pattern = _clear_current_snapshot()
        try:
            async with Parselbox() as sandbox:
                await sandbox.execute_code("1")
            assert list(Path(DENO_CACHE_DIR).glob(pattern))
            assert other.exists()
        finally:
            other.unlink(missing_ok=True)

    async def test_least_recently_used_snapshots_are_pruned(self):
        cache = Path(DENO_CACHE_DIR)
        stale = [cache / f"parselbox-0.0.0-{i:016x}.snapshot" for i in range(1, 7)]
        for f in stale:
            f.write_bytes(b"stale")
            os.utime(f, (1, 1))
        pattern = _clear_current_snapshot()
        try:
            async with Parselbox() as sandbox:
                await sandbox.execute_code("1")
            assert list(cache.glob(pattern))
            assert len(list(cache.glob("parselbox-*.snapshot"))) <= 4
            assert not list(cache.glob("parselbox-*.tmp"))
        finally:
            for f in stale:
                f.unlink(missing_ok=True)


class TestBashBuiltin:
    async def test_bash_returns_stdout(self):
        async with Parselbox() as sandbox:
            result = await sandbox.execute_code('bash("echo hello")')
            assert result.is_success
            assert "hello" in result.output

    async def test_bash_nonzero_exit_with_stderr_raises(self):
        async with Parselbox() as sandbox:
            result = await sandbox.execute_code(
                dedent("""
                try:
                    bash("echo fail >&2; exit 1")
                    res = "no error"
                except RuntimeError as e:
                    res = str(e)
                res
            """)
            )
            assert result.is_success
            assert "exit 1" in result.output
            assert "fail" in result.output

    async def test_bash_pipe(self):
        async with Parselbox() as sandbox:
            result = await sandbox.execute_code(
                """bash("echo -e 'c\\na\\nb' | sort")"""
            )
            assert result.is_success
            lines = result.output.strip().split("\n")
            assert lines == ["a", "b", "c"]

    async def test_bash_and_python_share_filesystem(self):
        async with Parselbox() as sandbox:
            await sandbox.execute_code('bash("echo from_bash > shared.txt")')
            result = await sandbox.execute_code('open("shared.txt").read().strip()')
            assert result.output == "from_bash"

            await sandbox.execute_code("open('from_py.txt', 'w').write('from_python')")
            result = await sandbox.execute_code('bash("cat from_py.txt")')
            assert "from_python" in result.output


class TestMCPConfig:
    async def test_invalid_mcp_config_raises(self):
        with pytest.raises(ValueError, match="mcpServers"):
            Parselbox(mcp={"bad": "config"})
