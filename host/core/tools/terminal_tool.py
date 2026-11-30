"""Minimal terminal tool for environment command execution."""
import json
import shutil
import subprocess
import logging
import os
import platform
import signal
import time
import tempfile
from pathlib import Path
from functools import lru_cache

from core.session import resolve_session_home
from core.tools import file_tools

logger = logging.getLogger(__name__)

_SHELL = None
_command_filter = None


def set_command_filter(fn):
    """Set a global command filter for the terminal tool.
    Called by chain_factory when env provides terminal_command_filter in tool_policy.
    None clears the filter for a newly mounted unfiltered environment.
    """
    global _command_filter
    _command_filter = fn


def _get_shell():
    global _SHELL
    if _SHELL is not None:
        return _SHELL
    pwsh = shutil.which("pwsh")
    if pwsh:
        _SHELL = pwsh
        logger.info("terminal shell: pwsh (%s)", _SHELL)
        return _SHELL
    ps = shutil.which("powershell")
    if ps:
        _SHELL = ps
        logger.warning("terminal shell: fallback to powershell (%s) — pwsh not found", _SHELL)
        return _SHELL
    _SHELL = "cmd"
    logger.warning("terminal shell: fallback to cmd — pwsh and powershell not found")
    return _SHELL


def _session_cwd() -> str | None:
    """无 workspace root 时返回 session home 作为 subprocess cwd（先确保
    目录存在）；root 已设（游戏沙箱）返回 None，由 Popen 继承当前目录。"""
    from core.execution_context import execution_home, current_execution
    snapshot = current_execution()
    scoped_cwd = snapshot.tool_policy.get('terminal_cwd') if snapshot else None
    if scoped_cwd:
        from pathlib import Path
        target = Path(scoped_cwd)
        target.mkdir(parents=True, exist_ok=True)
        return str(target)
    scoped_home = execution_home()
    if scoped_home is not None:
        scoped_home.mkdir(parents=True, exist_ok=True)
        return str(scoped_home)
    if file_tools._root_for_paths is not None:
        return None
    home = resolve_session_home()
    home.mkdir(parents=True, exist_ok=True)
    return str(home)


def _powershell_args(shell, command):
    # Console encoding controls PowerShell output; $OutputEncoding controls
    # text piped to native commands. Child Python inherits UTF-8 via env below.
    prefix = (
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "[Console]::InputEncoding = [Console]::OutputEncoding; "
        "$OutputEncoding = [Console]::OutputEncoding; "
    )
    return [shell, "-NoProfile", "-NonInteractive", "-Command", prefix + command]


@lru_cache(maxsize=4)
def _shell_description(shell):
    if shell == "cmd":
        if os.name == "nt":
            return f"cmd.exe (Windows {platform.version()})"
        return "/bin/sh (system shell; version unknown)"
    try:
        result = subprocess.run(
            _powershell_args(shell, "$PSVersionTable.PSVersion.ToString()"),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=3,
        )
        version = result.stdout.decode("utf-8").strip() if result.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired, UnicodeDecodeError):
        version = ""
    return f"PowerShell {version or '(version unknown)'} ({shell})"


def _terminal_description():
    return (
        "Execute a shell command and capture stdout/stderr. Large output returns a head/tail preview "
        "and UTF-8 log paths; inspect the saved logs instead of rerunning the command. "
        f"Actual shell: {_shell_description(_get_shell())}. "
        "PowerShell runs with -NoProfile -NonInteractive. "
        "Console and child Python use UTF-8; invalid UTF-8 returns an explicit "
        "error with readable output. A decoding error does not mean the command "
        "was not executed. Cancellation/timeouts stop this call's process tree. "
        "Normal completion allows explicit background processes to continue; "
        "redirect their streams so they do not keep this call waiting for EOF."
    )


def _decode_output(stdout, stderr, returncode):
    result = {"returncode": returncode}
    errors = []
    for name, raw in (("stdout", stdout), ("stderr", stderr)):
        raw = raw or b""
        try:
            result[name] = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            result[name] = raw.decode("utf-8", errors="replace")
            errors.append(f"{name} at byte {exc.start}: {exc.reason}")
    if errors:
        result["error"] = "UTF-8 decoding failed: " + "; ".join(errors)
        result["error_code"] = "decode_error"
    return result


@lru_cache(maxsize=1)
def _windows_api():
    import ctypes
    from ctypes import wintypes

    class ThreadEntry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ThreadID", wintypes.DWORD), ("th32OwnerProcessID", wintypes.DWORD),
                    ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD)]

    class ProcessEntry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    for name, args, result in (
        ("CreateJobObjectW", [wintypes.LPVOID, wintypes.LPCWSTR], wintypes.HANDLE),
        ("AssignProcessToJobObject", [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
        ("TerminateJobObject", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        ("OpenProcess", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
        ("CreateToolhelp32Snapshot", [wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
        ("Thread32First", [wintypes.HANDLE, ctypes.POINTER(ThreadEntry)], wintypes.BOOL),
        ("Thread32Next", [wintypes.HANDLE, ctypes.POINTER(ThreadEntry)], wintypes.BOOL),
        ("OpenThread", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        ("ResumeThread", [wintypes.HANDLE], wintypes.DWORD),
        ("SuspendThread", [wintypes.HANDLE], wintypes.DWORD),
        ("Process32FirstW", [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)], wintypes.BOOL),
        ("Process32NextW", [wintypes.HANDLE, ctypes.POINTER(ProcessEntry)], wintypes.BOOL),
        ("GetProcessTimes", [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4, wintypes.BOOL),
        ("TerminateProcess", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
    ):
        function = getattr(kernel, name)
        function.argtypes, function.restype = args, result
    return kernel, ThreadEntry, ProcessEntry


class _WindowsJob:
    """Own normal CreateProcess descendants; closing normally does not kill them."""
    def __init__(self):
        import ctypes
        self._ctypes = ctypes
        self._kernel, self._entry_type, self._process_entry_type = _windows_api()
        self._processes = {}
        self._handle = self._kernel.CreateJobObjectW(None, None)
        if not self._handle:
            raise ctypes.WinError(ctypes.get_last_error())

    def attach(self, proc):
        process = self._kernel.OpenProcess(0x0100 | 0x0001 | 0x1000, False, proc.pid)
        if not process:
            raise self._ctypes.WinError(self._ctypes.get_last_error())
        try:
            self._processes[proc.pid] = (process, self._created_at(process))
        except Exception:
            self._kernel.CloseHandle(process)
            raise
        if not self._kernel.AssignProcessToJobObject(self._handle, process):
            raise self._ctypes.WinError(self._ctypes.get_last_error())
        # Popen closes the initial thread handle, so obtain it by owner PID.
        # CREATE_SUSPENDED prevents children escaping before job assignment.
        snapshot = self._kernel.CreateToolhelp32Snapshot(4, 0)
        if snapshot == self._ctypes.c_void_p(-1).value:
            raise self._ctypes.WinError(self._ctypes.get_last_error())
        try:
            entry = self._entry_type(dwSize=self._ctypes.sizeof(self._entry_type))
            valid = self._kernel.Thread32First(snapshot, self._ctypes.byref(entry))
            while valid:
                if entry.th32OwnerProcessID == proc.pid:
                    thread = self._kernel.OpenThread(2, False, entry.th32ThreadID)
                    if not thread:
                        raise self._ctypes.WinError(self._ctypes.get_last_error())
                    try:
                        if self._kernel.ResumeThread(thread) == 0xFFFFFFFF:
                            raise self._ctypes.WinError(self._ctypes.get_last_error())
                    finally:
                        self._kernel.CloseHandle(thread)
                    return
                valid = self._kernel.Thread32Next(snapshot, self._ctypes.byref(entry))
            raise OSError("Suspended terminal primary thread not found")
        finally:
            self._kernel.CloseHandle(snapshot)

    def _created_at(self, process):
        from ctypes import wintypes
        times = [wintypes.FILETIME() for _ in range(4)]
        if not self._kernel.GetProcessTimes(process, *(self._ctypes.byref(t) for t in times)):
            raise self._ctypes.WinError(self._ctypes.get_last_error())
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime

    def refresh(self):
        """Capture descendants bypassing job inheritance (e.g. Store app aliases).

        Retained handles and creation times prevent PID reuse from turning an
        unrelated process into an owned descendant.
        """
        snapshot = self._kernel.CreateToolhelp32Snapshot(2, 0)
        if snapshot == self._ctypes.c_void_p(-1).value:
            raise self._ctypes.WinError(self._ctypes.get_last_error())
        entries = []
        try:
            entry = self._process_entry_type(dwSize=self._ctypes.sizeof(self._process_entry_type))
            valid = self._kernel.Process32FirstW(snapshot, self._ctypes.byref(entry))
            while valid:
                entries.append((entry.th32ProcessID, entry.th32ParentProcessID))
                valid = self._kernel.Process32NextW(snapshot, self._ctypes.byref(entry))
        finally:
            self._kernel.CloseHandle(snapshot)
        added = True
        while added:
            added = False
            for pid, parent in entries:
                if pid in self._processes or parent not in self._processes:
                    continue
                process = self._kernel.OpenProcess(0x0100 | 0x0001 | 0x1000, False, pid)
                if not process:
                    continue  # already exited, or cannot be owned by this caller
                try:
                    created = self._created_at(process)
                    if created < self._processes[parent][1]:
                        continue  # snapshot's parent ID predates the retained parent
                    # Retain a handle without reassigning a running packaged
                    # app: assignment during alias activation can break its
                    # command-line handoff. Native descendants inherit the Job.
                    self._processes[pid] = (process, created)
                    process = None
                    added = True
                finally:
                    if process:
                        self._kernel.CloseHandle(process)

    def stop(self):
        self.refresh()
        # Freeze tracked creators before the final snapshot and termination.
        # Job membership alone does not contain packaged app activation.
        snapshot = self._kernel.CreateToolhelp32Snapshot(4, 0)
        if snapshot == self._ctypes.c_void_p(-1).value:
            raise self._ctypes.WinError(self._ctypes.get_last_error())
        try:
            entry = self._entry_type(dwSize=self._ctypes.sizeof(self._entry_type))
            valid = self._kernel.Thread32First(snapshot, self._ctypes.byref(entry))
            while valid:
                if entry.th32OwnerProcessID in self._processes:
                    thread = self._kernel.OpenThread(2, False, entry.th32ThreadID)
                    if thread:
                        self._kernel.SuspendThread(thread)
                        self._kernel.CloseHandle(thread)
                valid = self._kernel.Thread32Next(snapshot, self._ctypes.byref(entry))
        finally:
            self._kernel.CloseHandle(snapshot)
        try:
            self.refresh()
            if not self._kernel.TerminateJobObject(self._handle, 1):
                raise self._ctypes.WinError(self._ctypes.get_last_error())
        finally:
            for process, _ in self._processes.values():
                self._kernel.TerminateProcess(process, 1)

    def close(self):
        for process, _ in self._processes.values():
            self._kernel.CloseHandle(process)
        self._processes.clear()
        if self._handle:
            self._kernel.CloseHandle(self._handle)
            self._handle = None


def _new_process_tree():
    return _WindowsJob() if os.name == "nt" else None


def _stop_process(proc, tree=None, *, kill=False):
    def stop(force):
        try:
            if tree is not None:
                tree.stop()
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)
                except ProcessLookupError:
                    pass
        finally:
            # Also covers assignment/resume failures while the root is suspended.
            if (tree is not None or force) and proc.poll() is None:
                proc.kill()
    stop(kill)
    try:
        return proc.communicate(timeout=1)
    except subprocess.TimeoutExpired:
        stop(True)
        return proc.communicate(timeout=1)


def run_terminal(command, timeout=300, cwd=None) -> dict:
    """Run one command using the shared shell, encoding, filter and cancellation policy.

    cwd=None inherits the process cwd; callers supply their own working directory.
    Control cancellation/deadline exceptions propagate after stopping the process.
    """
    from core.checkpoint import pause_controller, CancelSignal, SuspendSignal
    from core.session import get_task_context
    from core.task_runner import validate_timeout

    proc = None
    tree = None
    try:
        if not command:
            return {"error": "No command provided"}
        effective_timeout = validate_timeout(timeout)
        if effective_timeout is None:
            effective_timeout = 300
        pause_controller.check(get_task_context()[1])
        from core.execution_context import execution_terminal_filter, execution_home, current_execution
        from core.session import get_call_context
        snapshot = current_execution()
        policy = snapshot.tool_policy if snapshot else {}
        command_filter = execution_terminal_filter(_command_filter)
        if command_filter:
            command = command_filter(command)
        if cwd is None:
            cwd = policy.get('terminal_cwd') or (str(execution_home()) if execution_home() else None)
        shell = _get_shell()
        env = os.environ.copy()
        env.update(PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        for overrides in (policy.get('terminal_environment', {}),
                          get_call_context().get('terminal_environment', {})):
            if not isinstance(overrides, dict) or any(not isinstance(k, str) or not isinstance(v, str)
                                                     for k, v in overrides.items()):
                raise ValueError('terminal environment bindings must be string mappings')
            env.update(overrides)
        kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                      stderr=subprocess.PIPE, text=False, env=env)
        if cwd is not None:
            kwargs["cwd"] = cwd
        tree = _new_process_tree()
        if tree is not None:
            kwargs["creationflags"] = 4 | subprocess.CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(
            _powershell_args(shell, command) if shell != "cmd" else command,
            shell=(shell == "cmd"), **kwargs,
        )
        if tree is not None:
            tree.attach(proc)
        deadline = time.monotonic() + effective_timeout
        while True:
            if tree is not None:
                tree.refresh()
            try:
                pause_controller.check(get_task_context()[1])
            except (CancelSignal, TimeoutError):
                try:
                    _stop_process(proc, tree)
                except (OSError, subprocess.TimeoutExpired):
                    logger.warning("Failed to drain cancelled terminal process", exc_info=True)
                raise
            except SuspendSignal:
                pass  # pause is observed after this synchronous process exits
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                stdout, stderr = _stop_process(proc, tree, kill=True)
                result = _decode_output(stdout, stderr, proc.returncode)
                result["error"] = f"Command timed out ({effective_timeout}s)"
                result["error_code"] = "timeout"
                return result
            try:
                # Packaged-app aliases can bypass the Job. Sample their short-
                # lived parents before they exit so retained handles preserve
                # the lineage of descendants that keep the output pipe open.
                stdout, stderr = proc.communicate(timeout=min(0.02 if tree is not None else 0.5, remaining))
                return _decode_output(stdout, stderr, proc.returncode)
            except subprocess.TimeoutExpired:
                continue
    except (SuspendSignal, TimeoutError):
        raise
    except Exception as exc:
        if proc is not None:
            try:
                _stop_process(proc, tree, kill=True)
            except (OSError, subprocess.TimeoutExpired):
                logger.warning("Failed to drain terminal process", exc_info=True)
        from core.tools.contracts import error_payload
        return error_payload(exc)
    finally:
        if tree is not None:
            tree.close()


def _terminal_receipt(result):
    """Bound the tool transport before the registry, async pool and history receive it."""
    from core.config_loader import get_paths, get_section
    from core.execution_context import execution_workspace
    from core.session import get_session_store, get_task_context

    limit = max(1, int(get_section("runtime", "terminal_preview_chars", default=8000)))
    streams = {key: result[key] for key in ("stdout", "stderr") if result.get(key)}
    if sum(map(len, streams.values())) <= limit:
        return result

    # Keep small diagnostics intact even when the other stream dominates.
    result = dict(result)
    sizes = {key: len(value) for key, value in streams.items()}
    result["output_chars"] = sizes
    result["truncated"] = True
    paths = {}
    room = limit
    try:
        root = execution_workspace() or file_tools._root_for_paths
        if root:
            folder = file_tools._validate_path(str(Path(root) / ".cognitive" / "terminal_output"))
        else:
            sid = get_task_context()[0]
            session = get_session_store().get_session(sid) if sid else None
            log_dir = (session or {}).get("log_dir") or get_paths()["log_dir"]
            folder = Path(log_dir) / "terminal_output"
        folder.mkdir(parents=True, exist_ok=True)
        for key, value in streams.items():
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                             dir=folder, prefix=key + "-", suffix=".log", delete=False) as log:
                log.write(value)
            paths[key] = log.name
    except (OSError, ValueError) as exc:
        # The command already ran. Preserve exit status and a bounded preview.
        logger.warning("Could not persist complete terminal output: %s", exc)
        result["persistence_error"] = str(exc)
    result["output_paths"] = paths
    for index, key in enumerate(sorted(streams, key=sizes.get)):
        take = min(sizes[key], room // (len(streams) - index))
        room -= take
        if take < sizes[key]:
            head = (take + 1) // 2
            tail = take - head
            value = streams[key]
            result[key] = value[:head] + f"\n[omitted {sizes[key] - take} characters]\n" + (value[-tail:] if tail else "")
    return result


def register_terminal_tool(registry, allowed_commands: list[str] | None = None):
    def handler(args=None, timeout=300):
        command = (args or {}).get("command", "")
        effective_timeout = (args or {}).get("timeout", timeout) if args else timeout
        if not command:
            return json.dumps({"error": "No command provided"})
        if allowed_commands and not any(command.startswith(cmd) for cmd in allowed_commands):
            return json.dumps({"error": f"Command not allowed: {command}", "error_code": "permission_denied"})

        return json.dumps(_terminal_receipt(run_terminal(command, effective_timeout, _session_cwd())),
                          ensure_ascii=False)

    registry.register("terminal", {
        "type": "function",
        "function": {
            "name": "terminal",
            "description": _terminal_description(),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "minLength": 1, "description": "Shell command to execute"},
                    "timeout": {"type": "number", "exclusiveMinimum": 0,
                                "default": 300, "description": "Command timeout in seconds"},
                    "sync": {"type": "boolean", "description": "true=blocking(default), false=fire-and-forget returns task_id"},
                },
                "required": ["command"]
            }
        }
    }, handler, toolset="core", validate_args=True)
