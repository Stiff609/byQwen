"""Захват консоли Linux через PTY + выполнение команд для агента.

* PtyConsole — постоянная интерактивная сессия bash внутри псевдотерминала.
  Агент «печатает» в неё команды, читает вывод и может послать Ctrl-C.
  Полный контроль над хостом с сохранением состояния shell (cd, export...).
* run_command — одноразовое выполнение с таймаутом.
* LogWatcher — перехват systemd-journal / dmesg / syslog в реальном времени.
"""

from __future__ import annotations

import errno
import fcntl
import os
import pty
import re
import select
import signal
import struct
import subprocess
import termios
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

ANSI_BYTES_RE = re.compile(
    rb"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()#][0-9A-Za-z]?|[@-Z\\-_])"
)
ANSI_STR_RE = re.compile(
    "\x1b(?:\\[[0-9;?]*[ -/]*[@-~]|\\][^\x07\x1b]*(?:\x07|\x1b\\\\)|[()#][0-9A-Za-z]?|[@-Z\\\\-_])"
)


def strip_ansi(data):
    if isinstance(data, bytes):
        return ANSI_BYTES_RE.sub("", data).decode("utf-8", errors="replace")
    return ANSI_STR_RE.sub("", data or "")


@dataclass
class CommandResult:
    command: str
    exit_code: int
    stdout: str
    stderr: str
    duration: float
    truncated: bool = False
    timed_out: bool = False

    def summary(self, limit: int = 8000) -> str:
        out = self.stdout
        if len(out) > limit:
            head = out[: limit // 2]
            tail = out[-limit // 2:]
            out = head + f"\n... [{len(out) - limit} символов пропущено] ...\n" + tail
        text = f"exit_code: {self.exit_code}\n"
        if out.strip():
            text += f"stdout:\n{out}\n"
        err = strip_ansi(self.stderr or "")
        if err.strip():
            text += f"stderr:\n{err}\n"
        if self.timed_out:
            text += "\n[ВНИМАНИЕ] команда превысила таймаут и была прервана\n"
        return text


PS1_BLOCK_RE = re.compile(
    r"\n?###PS1JSON###.*?###PS1END###\n?", re.DOTALL)


def _clean_session_output(text: str) -> str:
    """Убирает блоки служебного PS1-хука окружения."""
    return PS1_BLOCK_RE.sub("\n", text).strip("\n")


class PtyConsole:
    """Постоянная shell-сессия в псевдотерминале (захват консоли хоста)."""

    _PROMPT_MARK = "QWENAGENT-PROMPT-END-"

    def __init__(self, shell: str = "/bin/bash") -> None:
        self.shell = shell
        self._master: Optional[int] = None
        self._pid: Optional[int] = None
        self._lock = threading.Lock()
        self._token = ""
        self._code = -1
        self.cwd: str = os.getcwd()
        self.alive = False

    # ------------------------------------------------------------------ #

    def start(self) -> None:
        if self.alive:
            return
        pid, master = pty.fork()
        if pid == 0:  # дочерний процесс — становимся bash
            env = dict(os.environ)
            env["PS1"] = env["PS2"] = ""
            env["TERM"] = "xterm-256color"
            env["COLUMNS"] = "120"
            try:
                os.execve(self.shell, [self.shell, "-i"], env)
            finally:
                os._exit(127)
        self._pid = pid
        self._master = master
        self.alive = True
        winsz = struct.pack("HHHH", 50, 120, 0, 0)
        try:
            fcntl.ioctl(master, termios.TIOCSWINSZ, winsz)
        except OSError:
            pass
        time.sleep(0.3)
        self._drain(0.5)
        try:
            self._send_raw("stty -echo 2>/dev/null; set +o history 2>/dev/null\n")
        except OSError:
            self.alive = False
            return
        self._read_until_marker(timeout=3)

    def stop(self) -> None:
        with self._lock:
            if self._pid:
                try:
                    os.kill(self._pid, signal.SIGHUP)
                except OSError:
                    pass
                try:
                    os.waitpid(self._pid, os.WNOHANG)
                except ChildProcessError:
                    pass
            if self._master is not None:
                try:
                    os.close(self._master)
                except OSError:
                    pass
            self._pid = None
            self._master = None
            self.alive = False

    def interrupt(self) -> None:
        """Послать Ctrl+C в сессию."""
        if self._master is not None:
            try:
                os.write(self._master, b"\x03")
            except OSError:
                pass

    # ------------------------------------------------------------------ #

    def _send_raw(self, text: str) -> None:
        assert self._master is not None
        os.write(self._master, text.encode(errors="replace"))

    def _drain(self, timeout: float = 0.3) -> str:
        assert self._master is not None
        buf = b""
        end = time.time() + timeout
        while time.time() < end:
            r, _, _ = select.select([self._master], [], [], 0.1)
            if not r:
                break
            try:
                buf += os.read(self._master, 65536)
            except OSError as e:
                if e.errno in (errno.EIO, errno.EBADF):
                    self.alive = False
                    break
                raise
        return buf.decode("utf-8", errors="replace")

    def _read_until_marker(self, timeout: float) -> tuple[str, bool]:
        """Читает PTY до маркера конца команды; возвращает (вывод, успех)."""
        assert self._master is not None
        marker = (self._PROMPT_MARK + self._token).encode()
        buf = b""
        end = time.time() + timeout
        while time.time() < end:
            r, _, _ = select.select([self._master], [], [], 0.1)
            if r:
                try:
                    chunk = os.read(self._master, 65536)
                except OSError:
                    self.alive = False
                    break
                if not chunk:
                    self.alive = False
                    break
                buf += chunk
                if marker in buf:
                    before, after = buf.split(marker, 1)
                    tail = (after.decode("utf-8", errors="replace")
                            .strip().split("\n")[0].strip())
                    parts = tail.split()
                    try:
                        self._code = int(parts[0]) if parts else -1
                    except ValueError:
                        self._code = -1
                    if len(parts) > 1:
                        self.cwd = parts[1]
                    return before.decode("utf-8", errors="replace"), True
                end = time.time() + 1.0  # пока идёт вывод — не выходим
            if self._pid:
                try:
                    p, _ = os.waitpid(self._pid, os.WNOHANG)
                except ChildProcessError:
                    p = self._pid
                if p == self._pid:
                    self.alive = False
                    break
        return buf.decode("utf-8", errors="replace"), False

    def run(self, command: str, timeout: float = 60.0) -> CommandResult:
        """Выполнить команду в интерактивной PTY-сессии и вернуть вывод."""
        t0 = time.time()
        with self._lock:
            if not self.alive:
                self.start()
            if not self.alive or self._master is None:
                return CommandResult(command, -1, "", "PTY console unavailable",
                                     time.time() - t0)
            self._token = uuid.uuid4().hex[:12]
            self._code = -1
            wrapped = (
                f"{command}\n"
                f"printf '\\n{self._PROMPT_MARK}{self._token} %s %s\\n' "
                f"\"$?\" \"$PWD\"\n"
            )
            try:
                self._send_raw(wrapped)
            except OSError:
                self.alive = False
                return CommandResult(command, -1, "", "PTY write failed",
                                     time.time() - t0)
            raw, got_prompt = self._read_until_marker(timeout)
            timed_out = not got_prompt
            if timed_out:
                self.interrupt()
                time.sleep(0.2)
                self._drain(0.5)
        clean = _clean_session_output(strip_ansi(raw))
        # первая строка может содержать эхо printf-маркера — вырезаем маркер
        if self._PROMPT_MARK in clean:
            clean = clean.replace(self._PROMPT_MARK + self._token, "")
            idx = clean.find(self._PROMPT_MARK)
            while idx != -1:
                end = clean.find("\n", idx)
                clean = clean[:idx] + (clean[end + 1:] if end != -1 else "")
                idx = clean.find(self._PROMPT_MARK)
        first = command.strip().splitlines()[0][:60] if command.strip() else ""
        lines = clean.splitlines()
        if lines and first and first in lines[0]:
            lines.pop(0)
        return CommandResult(
            command=command,
            exit_code=self._code if got_prompt else 124,
            stdout="\n".join(lines).strip("\n"),
            stderr="",
            duration=time.time() - t0,
            timed_out=timed_out,
        )


# глобальная консоль приложения
_console: Optional[PtyConsole] = None
_console_lock = threading.Lock()


def get_console() -> PtyConsole:
    global _console
    with _console_lock:
        if _console is None or not _console.alive:
            c = PtyConsole()
            c.start()
            _console = c
        return _console


def reset_console() -> None:
    global _console
    with _console_lock:
        if _console:
            _console.stop()
        _console = None


# ---------------------------------------------------------------------- #


def run_command(
    command: str,
    timeout: int = 60,
    cwd: Optional[str] = None,
    use_session: bool = False,
    max_output: int = 20000,
) -> CommandResult:
    """Одноразовое выполнение команды (subprocess) или в PTY-сессии."""
    if use_session:
        return get_console().run(command, timeout=float(timeout))

    t0 = time.time()
    try:
        proc = subprocess.Popen(
            command,
            shell=True,
            executable="/bin/bash",
            cwd=cwd or None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            env={**os.environ, "COLUMNS": "120", "TERM": "dumb",
                 "PAGER": "cat", "GIT_PAGER": "cat"},
        )
    except Exception as e:  # noqa: BLE001
        return CommandResult(command, 127, "", f"failed to spawn: {e}", 0.0)

    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        stdout, stderr = proc.communicate()
    dur = time.time() - t0
    truncated = False
    if len(stdout) > max_output:
        stdout = stdout[:max_output]
        truncated = True
    if len(stderr) > max_output // 2:
        stderr = stderr[: max_output // 2]
        truncated = True
    return CommandResult(command,
                         proc.returncode if not timed_out else 124,
                         stdout, stderr, dur, truncated, timed_out)


# ---------------------------------------------------------------------- #
# Лог-сборщик: systemd journal / dmesg / syslog
# ---------------------------------------------------------------------- #

class LogWatcher:
    """Перехват системных сообщений: journalctl -f, dmesg, /var/log/syslog."""

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self.lines: list[str] = []
        self.max_lines = 2000
        self.following = False
        self.source = ""

    @staticmethod
    def _reader(pipe, on_line: Callable[[str], None]) -> None:
        for line in iter(pipe.readline, ""):
            if not line:
                break
            on_line(line.rstrip("\n"))
        pipe.close()

    def start_follow(self, source: str = "journal",
                     unit: Optional[str] = None,
                     priority: Optional[str] = None,
                     on_new_line: Optional[Callable[[str], None]] = None) -> str:
        self.stop_follow()
        cmd: list[str] = []
        if source == "journal":
            if subprocess.run(["which", "journalctl"],
                              capture_output=True).returncode != 0:
                source = "syslog"
            else:
                cmd = ["journalctl", "-f", "--no-pager", "-o", "short-iso"]
                if unit:
                    cmd += ["-u", unit]
                if priority:
                    cmd += ["-p", priority]
        if source == "dmesg":
            cmd = ["dmesg", "--follow"] if os.geteuid() == 0 else ["dmesg"]
        if source == "syslog":
            for f in ("/var/log/syslog", "/var/log/messages"):
                if os.path.exists(f):
                    cmd = ["tail", "-n", "50", "-F", f]
                    break
            else:
                return ("источник логов не найден "
                        "(нет journalctl и /var/log/syslog)")
        try:
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, errors="replace",
            )
        except Exception as e:  # noqa: BLE001
            return f"не удалось запустить {cmd[0]}: {e}"
        self.source = source
        self.following = True

        def _on(line: str) -> None:
            self.lines.append(line)
            if len(self.lines) > self.max_lines:
                del self.lines[: len(self.lines) - self.max_lines]
            if on_new_line:
                try:
                    on_new_line(line)
                except Exception:  # noqa: BLE001
                    pass

        self._thread = threading.Thread(target=self._reader,
                                        args=(self._proc.stdout, _on),
                                        daemon=True)
        self._thread.start()
        return f"перехват логов запущен: {' '.join(cmd)}"

    def stop_follow(self) -> None:
        if self._proc:
            try:
                self._proc.terminate()
            except Exception:  # noqa: BLE001
                pass
        self._proc = None
        self.following = False

    def recent(self, n: int = 100) -> str:
        return "\n".join(self.lines[-n:])

    def snapshot(self, source: str = "journal", lines: int = 100,
                 unit: Optional[str] = None, priority: Optional[str] = None,
                 grep: Optional[str] = None) -> str:
        """Однократный снимок логов."""
        result = ""
        if source == "dmesg":
            out = subprocess.run(["dmesg", "--color=never"],
                                 capture_output=True, text=True, errors="replace")
            data = out.stdout or out.stderr
            result = "\n".join(data.splitlines()[-lines:])
        else:
            cmd = ["journalctl", "--no-pager", "-o", "short-iso",
                   "-n", str(lines)]
            if unit:
                cmd += ["-u", unit]
            if priority:
                cmd += ["-p", priority]
            out = subprocess.run(cmd, capture_output=True, text=True,
                                 errors="replace")
            if out.returncode != 0 and not out.stdout:
                for f in ("/var/log/syslog", "/var/log/messages"):
                    if os.path.exists(f):
                        data = open(f, errors="replace").read()
                        result = "\n".join(data.splitlines()[-lines:])
                        break
                else:
                    result = f"journalctl недоступен: {out.stderr.strip()[:300]}"
            else:
                result = out.stdout
        if grep and result:
            pat = re.compile(grep, re.IGNORECASE)
            result = "\n".join(l for l in result.splitlines() if pat.search(l))
        return result


ERROR_PATTERNS = re.compile(
    r"(Traceback \(most recent call last\)|Segmentation fault|kernel panic|"
    r"FATAL|CRITICAL|\bERROR\b|\berror:\b|\bfailed\b|\bdenied\b|"
    r"cannot |No such file|command not found|Call Trace:|"
    r"Out of memory|OSError|Exception|core dumped|exit status [1-9])",
    re.IGNORECASE,
)


def find_errors(text: str, max_blocks: int = 80) -> str:
    """Выдергивает из текста подозрительные строки с контекстом."""
    lines = text.splitlines()
    flagged: set[int] = set()
    for i, l in enumerate(lines):
        if ERROR_PATTERNS.search(l):
            for j in range(max(0, i - 2), min(len(lines), i + 4)):
                flagged.add(j)
    if not flagged:
        return ""
    idx = sorted(flagged)[: max_blocks * 6]
    out: list[str] = []
    prev: Optional[int] = None
    for j in idx:
        if prev is not None and j != prev + 1:
            out.append("---")
        out.append(lines[j])
        prev = j
    return "\n".join(out)
