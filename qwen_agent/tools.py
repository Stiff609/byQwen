"""Инструменты агента (function calling) + диспетчер цикла «модель ↔ инструмент».

Инструменты:
  run_command   — выполнение shell-команд (одноразово или в PTY-сессии хоста)
  read_file     — чтение файлов
  write_file    — создание/перезапись файлов (написание кода)
  edit_file     — точечная замена подстроки в файле
  list_dir      — список каталога
  search_files  — grep/поиск по содержимому и именам
  read_logs     — снимок системных логов (journal/dmesg/syslog) с фильтром
  analyze_error — автоматический анализ произвольного текста ошибки
"""

from __future__ import annotations

import fnmatch
import json
import os
import subprocess
from typing import Any, Callable, Optional

from .llm import ChatResponse, QwenClient, ToolCall
from .shell import (LogWatcher, find_errors, get_console, reset_console,
                    run_command)

# --------------------------------------------------------------------- #
#  OpenAI-compatible tool schemas
# --------------------------------------------------------------------- #

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": (
                "Выполнить shell-команду на хосте Ubuntu (bash). "
                "use_session=true — выполнить в постоянной интерактивной "
                "PTY-сессии (сохраняются cd, env-переменные, ssh-туннели). "
                "Возвращает exit_code, stdout, stderr."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Команда bash"},
                    "timeout": {"type": "integer",
                                "description": "Таймаут в секундах (default 60)"},
                    "cwd": {"type": "string",
                            "description": "Рабочий каталог (опционально)"},
                    "use_session": {"type": "boolean",
                                    "description": "Выполнять в PTY-сессии хоста"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Прочитать файл с диска (текст). Можно указать диапазон строк.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer",
                                   "description": "с 1, default 1"},
                    "end_line": {"type": "integer",
                                 "description": "включительно, default все"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Создать или полностью перезаписать файл (написание кода, конфигов).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Заменить точное вхождение old_string на new_string в файле.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string"},
                    "replace_all": {"type": "boolean"},
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "Список файлов и каталогов.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "pattern": {"type": "string",
                                "description": "glob-фильтр имён, например *.py"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_files",
            "description": "Поиск по содержимому файлов (regex) и/или по имени (glob).",
            "parameters": {
                "type": "object",
                "properties": {
                    "root": {"type": "string"},
                    "regex": {"type": "string",
                              "description": "регулярное выражение для содержимого"},
                    "name_glob": {"type": "string",
                                  "description": "glob для имён файлов"},
                    "max_results": {"type": "integer"},
                },
                "required": ["root"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_logs",
            "description": (
                "Получить системные логи: journal (systemd), dmesg (ядро) или "
                "syslog. Поддерживает фильтр по unit, приоритету и regex. "
                "errors_only=true — вернуть только строки с признаками ошибок."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {"type": "string", "enum": ["journal", "dmesg", "syslog"]},
                    "lines": {"type": "integer", "description": "сколько последних строк"},
                    "unit": {"type": "string",
                             "description": "systemd unit, напр. nginx.service"},
                    "priority": {"type": "string",
                                 "description": "err / warning / info ..."},
                    "grep": {"type": "string", "description": "regex-фильтр"},
                    "errors_only": {"type": "boolean"},
                },
                "required": [],
            },
        },
    },
]

SYSTEM_PROMPT = """Ты — Qwen Agent, автономный терминальный агент-ассистент для Ubuntu Linux \
(аналог Claude Code / Codex / Kimi CLI на базе модели Qwen).

Твои возможности:
- Полный захват консоли Linux: выполняешь команды через bash и постоянную PTY-сессию, \
управляешь службами systemd, пакетами (apt), файловой системой, сетью, процессами.
- Чтение, запись и редактирование кода и конфигураций (write_file / edit_file).
- Перехват и анализ системных логов (journalctl, dmesg, syslog) и сообщений ядра.
- Диагностика ошибок: если команда завершилась с ненулевым кодом или в выводе есть \
трейсбек — разбери причину, предложи и (после подтверждения) выполни исправление.

Правила:
1. Для нетривиальных задач действуй циклом: план → действие (инструмент) → анализ вывода → следующее действие.
2. Опасные команды (rm -rf, mkfs, dd, chmod -R 777, остановка критичных сервисов, \
изменение /etc/passwd, iptables flush и т.п.) явно помечай словом [ОПАСНО] в аргументе purpose — \
пользователь подтвердит или отклонит.
3. Не выдумывай вывод команд — всегда получай его через инструменты.
4. Пиши пользователю на языке, на котором он обращается (обычно русский). Код и конфиги — с комментариями при необходимости.
5. После серии действий давай краткий итог: что сделано, что обнаружено, рекомендации.
6. Текущий каталог: {cwd}. ОС: {osinfo}. Пользователь: {user}.
"""


def _default_system_prompt() -> str:
    try:
        osinfo = open("/etc/os-release").read().split("\n")[0]
    except OSError:
        osinfo = "Linux"
    return SYSTEM_PROMPT.format(
        cwd=os.getcwd(), osinfo=osinfo, user=os.environ.get("USER", "unknown"))


# --------------------------------------------------------------------- #
#  Реализации инструментов
# --------------------------------------------------------------------- #

class ToolContext:
    def __init__(self, watcher: LogWatcher) -> None:
        self.watcher = watcher


def tool_run_command(ctx: ToolContext, command: str, timeout: int = 60,
                     cwd: Optional[str] = None,
                     use_session: bool = False, **_) -> str:
    res = run_command(command, timeout=timeout, cwd=cwd,
                      use_session=bool(use_session))
    return res.summary()


def tool_read_file(ctx: ToolContext, path: str, start_line: int = 1,
                   end_line: Optional[int] = None, **_) -> str:
    try:
        with open(os.path.expanduser(path), errors="replace") as f:
            lines = f.readlines()
    except OSError as e:
        return f"Ошибка чтения: {e}"
    s = max(1, int(start_line))
    e_ = len(lines) if end_line is None else min(len(lines), int(end_line))
    body = "".join(lines[s - 1:e_])
    if len(body) > 30000:
        body = body[:30000] + "\n[обрезано]"
    numbered = "\n".join(f"{i}\t{l.rstrip()}" for i, l in
                         enumerate(body.splitlines(), start=s))
    return numbered or "(пусто)"


def tool_write_file(ctx: ToolContext, path: str, content: str, **_) -> str:
    p = os.path.expanduser(path)
    d = os.path.dirname(p)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(p, "w") as f:
        f.write(content)
    return f"Файл {p} записан ({len(content)} символов)."


def tool_edit_file(ctx: ToolContext, path: str, old_string: str,
                   new_string: str, replace_all: bool = False, **_) -> str:
    p = os.path.expanduser(path)
    try:
        src = open(p, errors="replace").read()
    except OSError as e:
        return f"Ошибка чтения: {e}"
    n = src.count(old_string)
    if n == 0:
        return "Ошибка: old_string не найден в файле. Прочитай файл и повтори точно."
    if n > 1 and not replace_all:
        return f"Ошибка: old_string встречается {n} раз — уточни контекст или поставь replace_all."
    out = src.replace(old_string, new_string) if replace_all else \
        src.replace(old_string, new_string, 1)
    with open(p, "w") as f:
        f.write(out)
    return f"Отредактировано: {p} (замен {n if replace_all else 1})."


def tool_list_dir(ctx: ToolContext, path: str, pattern: str = "*", **_) -> str:
    p = os.path.expanduser(path)
    try:
        entries = sorted(os.scandir(p), key=lambda e: (not e.is_dir(), e.name))
    except OSError as e:
        return f"Ошибка: {e}"
    out = []
    for e in entries:
        if not fnmatch.fnmatch(e.name, pattern):
            continue
        tag = "/" if e.is_dir() else ""
        try:
            size = e.stat().st_size
        except OSError:
            size = 0
        out.append(f"{e.name}{tag}" + (f"  ({size} B)" if not tag else ""))
    return "\n".join(out) if out else "(пусто)"


def tool_search_files(ctx: ToolContext, root: str, regex: str = "",
                      name_glob: str = "*", max_results: int = 60, **_) -> str:
    import re as _re
    pat = _re.compile(regex, _re.IGNORECASE) if regex else None
    hits: list[str] = []
    skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv",
                 ".mypy_cache", "dist", "build"}
    for dirpath, dirnames, filenames in os.walk(os.path.expanduser(root)):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for fn in filenames:
            if not fnmatch.fnmatch(fn, name_glob):
                continue
            fp = os.path.join(dirpath, fn)
            if not pat:
                hits.append(fp)
            else:
                try:
                    if os.path.getsize(fp) > 2_000_000:
                        continue
                    with open(fp, errors="ignore") as f:
                        for i, line in enumerate(f, 1):
                            if pat.search(line):
                                hits.append(f"{fp}:{i}: {line.strip()[:200]}")
                                if len(hits) >= max_results:
                                    return "\n".join(hits)
                except OSError:
                    continue
            if len(hits) >= max_results:
                break
        if len(hits) >= max_results:
            break
    return "\n".join(hits) if hits else "Ничего не найдено."


def tool_read_logs(ctx: ToolContext, source: str = "journal",
                   lines: int = 100, unit: str = "", priority: str = "",
                   grep: str = "", errors_only: bool = False, **_) -> str:
    text = ctx.watcher.snapshot(source=source, lines=int(lines),
                                unit=unit or None, priority=priority or None,
                                grep=grep or None)
    if errors_only:
        errs = find_errors(text)
        text = errs if errs else "Явных признаков ошибок не найдено."
    if len(text) > 20000:
        text = text[:20000] + "\n[обрезано]"
    return text or "(логи пусты или недоступны)"


TOOL_IMPLS: dict[str, Callable[..., str]] = {
    "run_command": tool_run_command,
    "read_file": tool_read_file,
    "write_file": tool_write_file,
    "edit_file": tool_edit_file,
    "list_dir": tool_list_dir,
    "search_files": tool_search_files,
    "read_logs": tool_read_logs,
}

DANGEROUS_RE = (
    r"rm\s+(-[a-zA-Z]*r[a-zA-Z]*f|--force)|mkfs|dd\s+if=|>\s*/dev/sd|"
    r"chmod\s+(-R\s+)?777\s+/|chown\s+-R|iptables\s+-F|ufw\s+disable|"
    r"shutdown|reboot|halt|poweroff|systemctl\s+(stop|mask)\s+(ssh|sshd|networking)|"
    r"killall|pkill\s+-9|apt(-get)?\s+(remove|purge)|dpkg\s+-r|"
    r"userdel|passwd|/etc/(passwd|shadow|sudoers)|curl.*\|\s*(ba)?sh|wget.*\|\s*(ba)?sh|"
    r":\(\)\s*\{|fork\s*bomb|history\s+-c|crontab\s+-r"
)

import re as _re_mod  # noqa: E402

DANGEROUS_PAT = _re_mod.compile(DANGEROUS_RE, _re_mod.IGNORECASE)


def is_dangerous(command: str) -> bool:
    return bool(DANGEROUS_PAT.search(command or ""))


# --------------------------------------------------------------------- #
#  Цикл агента
# --------------------------------------------------------------------- #

class AgentEvents:
    """Коллбеки, которые UI предоставляет агенту."""

    def __init__(self,
                 on_text_delta: Callable[[str], None] = lambda s: None,
                 on_assistant_done: Callable[[str], None] = lambda s: None,
                 on_tool_start: Callable[[str, dict], None] =
                 lambda n, a: None,
                 on_tool_end: Callable[[str, str], None] = lambda n, r: None,
                 confirm: Callable[[str, str], bool] =
                 lambda cmd, why: True,
                 ) -> None:
        self.on_text_delta = on_text_delta
        self.on_assistant_done = on_assistant_done
        self.on_tool_start = on_tool_start
        self.on_tool_end = on_tool_end
        self.confirm = confirm


class Agent:
    MAX_TOOL_ROUNDS = 40

    def __init__(self, client: QwenClient, watcher: LogWatcher) -> None:
        self.client = client
        self.ctx = ToolContext(watcher)
        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": _default_system_prompt()}]
        self.cancelled = False

    # ------------------------------------------------------------------ #

    def cancel(self) -> None:
        self.cancelled = True

    def add_user(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def compact_history(self, max_chars: int = 90_000) -> None:
        """Грубая защита от переполнения контекста: старые tool-результаты
        урезаем, диалог обрезаем с начала (system сохраняем)."""
        total = sum(len(str(m.get("content", ""))) for m in self.messages)
        if total <= max_chars:
            return
        for m in self.messages[:-10]:
            c = m.get("content")
            if m["role"] == "tool" and isinstance(c, str) and len(c) > 800:
                m["content"] = c[:400] + "\n[старый результат обрезан]"
        while sum(len(str(m.get("content", ""))) for m in self.messages) > max_chars * 1.2:
            # удаляем самое старое сообщение после system
            if len(self.messages) > 3:
                del self.messages[1]
            else:
                break

    # ------------------------------------------------------------------ #

    def _exec_tool(self, tc: ToolCall, ev: AgentEvents) -> str:
        impl = TOOL_IMPLS.get(tc.name)
        args = tc.args_dict()
        ev.on_tool_start(tc.name, args)
        if impl is None:
            result = f"Неизвестный инструмент: {tc.name}"
        elif tc.name == "run_command":
            cmd = str(args.get("command", ""))
            dangerous = is_dangerous(cmd) or "[опасно]" in str(
                args.get("purpose", "")).lower()
            if dangerous:
                ok = ev.confirm(cmd, "команда распознана как потенциально опасная")
                if not ok:
                    result = ("ПОЛЬЗОВАТЕЛЬ ОТКЛОНИЛ выполнение команды "
                              f"`{cmd}`. Предложи безопасную альтернативу.")
                else:
                    result = impl(self.ctx, **args)
            else:
                result = impl(self.ctx, **args)
        else:
            try:
                result = impl(self.ctx, **args)
            except TypeError as e:
                result = f"Ошибка аргументов инструмента: {e}"
            except Exception as e:  # noqa: BLE001
                result = f"Ошибка выполнения инструмента: {e}"
        ev.on_tool_end(tc.name, result)
        return result

    # ------------------------------------------------------------------ #

    def run_turn(self, ev: AgentEvents, user_text: Optional[str] = None) -> None:
        """Один полный ход: пользователь → модель → инструменты → … → ответ."""
        self.cancelled = False
        if user_text is not None:
            self.add_user(user_text)

        for _ in range(self.MAX_TOOL_ROUNDS):
            if self.cancelled:
                ev.on_assistant_done("[ход прерван пользователем]")
                return
            self.compact_history()
            streamed_any = {"v": False}

            def _delta(s: str, _=streamed_any) -> None:
                _["v"] = True
                ev.on_text_delta(s)

            try:
                resp: ChatResponse = self.client.chat_stream(
                    self.messages, tools=TOOL_SCHEMAS, on_delta=_delta)
            except Exception as e:  # noqa: BLE001
                msg = f"[Ошибка API Qwen] {e}"
                ev.on_assistant_done(msg)
                self.messages.append({"role": "assistant", "content": msg})
                return

            if resp.tool_calls:
                if resp.content.strip():
                    ev.on_assistant_done(resp.content)
                self.messages.append({
                    "role": "assistant",
                    "content": resp.content or None,
                    "tool_calls": [
                        {"id": t.id, "type": "function",
                         "function": {"name": t.name,
                                      "arguments": t.arguments}}
                        for t in resp.tool_calls],
                })
                for tc in resp.tool_calls:
                    if self.cancelled:
                        break
                    result = self._exec_tool(tc, ev)
                    self.messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result[:30000],
                    })
                continue

            # обычный текстовый ответ
            final = resp.content or ("(пустой ответ)" if not streamed_any["v"]
                                     else resp.content)
            ev.on_assistant_done(final if final else "")
            self.messages.append({"role": "assistant",
                                  "content": final or ""})
            return

        ev.on_assistant_done("[достигнут лимит инструментов за один ход]")

    # ------------------------------------------------------------------ #

    def auto_analyze_error(self, text: str) -> str:
        """Фоновый разбор ошибки моделью (для авто-анализа в UI)."""
        snippet = text[:12000]
        prompt = (
            "Проанализируй ошибку/лог ниже. Дай: 1) суть проблемы в одну строку, "
            "2) вероятную причину, 3) конкретные шаги исправления (команды/код). "
            "Максимально кратко, на русском.\n\n```\n" + snippet + "\n```"
        )
        try:
            return self.client.complete(prompt, system=(
                "Ты — эксперт по Linux-диагностике. Отвечай коротко и по делу."))
        except Exception as e:  # noqa: BLE001
            return f"(не удалось получить разбор: {e})"
