"""TUI-приложение Qwen Agent (Textual).

Вкладки:
  Chat     — диалог с агентом (стриминг, инструменты, подтверждение опасных команд)
  Console  — живой захват PTY-консоли хоста + прямой ввод команд
  Logs     — перехват journal/dmesg/syslog в реальном времени
  Errors   — лента ошибок + авто-анализ моделью

Горячие клавиши: Ctrl+P смена вкладки, Ctrl+C прервать ход/команду,
Ctrl+Q выход, Esc закрыть диалог подтверждения.
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
from typing import Any, Optional

from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import (Footer, Header, Input, Label, Log, Markdown,
                             RichLog, Static, TabbedContent, TabPane)
from rich.markup import escape as esc

from .llm import DEFAULT_MODEL, QwenClient
from .shell import (LogWatcher, find_errors, get_console, reset_console,
                    run_command, strip_ansi)
from .tools import Agent, AgentEvents, is_dangerous


# --------------------------------------------------------------------- #
#  Диалог подтверждения опасной команды
# --------------------------------------------------------------------- #

class ConfirmScreen(ModalScreen[bool]):
    BINDINGS = [Binding("y", "submit(True)", "Разрешить"),
                Binding("n", "submit(False)", "Отклонить"),
                Binding("escape", "submit(False)", "Отмена")]

    def __init__(self, command: str, reason: str) -> None:
        super().__init__()
        self.command = command
        self.reason = reason

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-box"):
            yield Static("[bold red]⚠ ОПАСНАЯ КОМАНДА[/]", id="confirm-title")
            yield Static(f"[dim]{esc(self.reason)}[/dim]")
            yield Log(id="confirm-cmd", wrap=True)
            yield Static("[yellow]y — выполнить, n / Esc — отклонить[/]")

    def on_mount(self) -> None:
        log = self.query_one("#confirm-cmd", Log)
        log.write_line(self.command)

    def action_submit(self, value: bool) -> None:
        self.dismiss(value)


# --------------------------------------------------------------------- #
#  Приложение
# --------------------------------------------------------------------- #

class QwenAgentApp(App):
    TITLE = "Qwen Agent"
    CSS = """
    #chat-log { height: 1fr; }
    #chat-input { dock: bottom; }
    #console-log { height: 1fr; }
    #logs-log { height: 1fr; }
    #errors-log { height: 1fr; }
    #status-bar { height: 1; background: $panel; color: $text; padding: 0 1; }
    #confirm-box {
        width: 80%; max-width: 100; max-height: 90%;
        padding: 1 2; background: $surface; border: thick $error;
    }
    #confirm-cmd { height: auto; max-height: 14; background: $boost; padding: 0 1; }
    """

    BINDINGS = [
        Binding("ctrl+q", "quit_agent", "Выход"),
        Binding("ctrl+c", "interrupt", "Прервать", priority=True),
        Binding("ctrl+p", "next_tab", "Вкладка"),
    ]

    def __init__(self, model: str = DEFAULT_MODEL) -> None:
        super().__init__()
        self.model_name = model
        self.client = QwenClient(model=model)
        self.watcher = LogWatcher()
        self.agent = Agent(self.client, self.watcher)
        self.busy = False
        self._confirm_q: queue.Queue = queue.Queue()
        self._stream_buf = ""
        self._last_cmd_output = ""

    # ----------------------------- layout ----------------------------- #

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with TabbedContent(initial="tab-chat"):
            with TabPane("💬 Чат", id="tab-chat"):
                with Vertical():
                    yield RichLog(id="chat-log", markup=True, wrap=True,
                                  highlight=False)
                    yield Input(placeholder="Задача для агента… "
                                "(/bash <cmd> — прямая команда, /help — команды)",
                                id="chat-input")
            with TabPane("🖥 Консоль хоста", id="tab-console"):
                with Vertical():
                    yield RichLog(id="console-log", markup=False, wrap=True,
                                  highlight=True)
                    yield Input(placeholder="Команда в PTY-сессию хоста "
                                "(Enter — выполнить, /reset — новая сессия)",
                                id="console-input")
            with TabPane("📜 Логи системы", id="tab-logs"):
                with Vertical():
                    yield Horizontal(
                        Label("Источник:", id="lbl-src"),
                        *[],
                        id="logs-controls",
                    )
                    yield RichLog(id="logs-log", markup=False, wrap=True,
                                  highlight=True)
                    yield Input(placeholder="/follow journal|dmesg|syslog "
                                "[unit=nginx.service]  /stop  /clear  — снимок логов",
                                id="logs-input")
            with TabPane("🐞 Ошибки", id="tab-errors"):
                with Vertical():
                    yield RichLog(id="errors-log", markup=True, wrap=True,
                                  highlight=False)
                    yield Input(placeholder="Вставь текст ошибки/трейсбек и нажми Enter "
                                "— агент разберёт её", id="errors-input")
        yield Footer()

    def on_mount(self) -> None:
        chat = self.query_one("#chat-log", RichLog)
        chat.write("[b cyan]Qwen Agent[/] — терминальный агент для Ubuntu "
                   f"(модель: [green]{self.model_name}[/])")
        if not self.client.api_key:
            chat.write("[red]API-ключ не задан![/] Экспортируй: "
                       "[bold]export DASHSCOPE_API_KEY=sk-...[/] и перезапусти. "
                       "Также можно задать QWEN_API_KEY и QWEN_BASE_URL.")
        else:
            chat.write("[dim]Ключ API загружен. Опиши задачу — агент сам выполнит "
                       "команды, напишет код, разберёт логи и ошибки.[/]")
        chat.write("[dim]/help — список slash-команд. Ctrl+C — прервать ход.[/]")
        self.set_interval(1.0, self._tick_logs)
        self._update_status()

    # --------------------------- статус-бар --------------------------- #

    def _update_status(self) -> None:
        try:
            c = self.query_one("#chat-input", Input)
            state = "⏳ выполняет…" if self.busy else "✔ готов"
            logs = "▶" if self.watcher.following else "⏸"
            c.placeholder = (f"[{state}] | PTY: "
                             f"{'активна' if self._console_started() else 'нет'} "
                             f"| логи {logs} | модель {self.model_name} | "
                             "Задача для агента… (/help)")
        except Exception:  # noqa: BLE001
            pass

    def _console_started(self) -> bool:
        from .shell import _console
        return bool(_console and _console.alive)

    # ------------------------- события ввода -------------------------- #

    @on(Input.Submitted, "#chat-input")
    def on_chat_submit(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if not text:
            return
        event.input.value = ""
        if self.busy:
            self._chat_write("[yellow]Агент занят — дождись окончания "
                             "хода или нажми Ctrl+C[/]")
            return
        if text.startswith("/"):
            self._slash(text)
            return
        self._chat_write(f"[bold cyan]❯[/] [white]{esc(text)}[/]")
        self._run_agent_turn(text)

    @on(Input.Submitted, "#console-input")
    def on_console_submit(self, event: Input.Submitted) -> None:
        cmd = event.value
        event.input.value = ""
        if not cmd.strip():
            return
        clog = self.query_one("#console-log", RichLog)
        if cmd.strip() == "/reset":
            reset_console()
            clog.write("[yellow]PTY-сессия сброшена.[/]")
            return
        clog.write(f"$ {cmd}")
        self._exec_console(cmd)

    @on(Input.Submitted, "#logs-input")
    def on_logs_submit(self, event: Input.Submitted) -> None:
        cmd = event.value.strip()
        event.input.value = ""
        llog = self.query_one("#logs-log", RichLog)
        if not cmd:
            return
        if cmd == "/clear":
            llog.clear()
        elif cmd == "/stop":
            self.watcher.stop_follow()
            llog.write("[yellow]перехват остановлен[/]")
        elif cmd.startswith("/follow"):
            parts = cmd.split()
            source = parts[1] if len(parts) > 1 else "journal"
            unit = None
            for p in parts[2:]:
                if p.startswith("unit="):
                    unit = p[5:]
            msg = self.watcher.start_follow(source=source, unit=unit)
            llog.write(f"[green]{esc(msg)}[/]")
        else:
            # снимок: <source> [lines] [unit=...] [grep=...]
            self._logs_snapshot(cmd)
        self._update_status()

    @on(Input.Submitted, "#errors-input")
    def on_errors_submit(self, event: Input.Submitted) -> None:
        text = event.value
        event.input.value = ""
        if not text.strip():
            return
        self._analyze_pasted_error(text)

    # ------------------------- чат-хелперы ---------------------------- #

    def _chat_write(self, markup: str) -> None:
        self.query_one("#chat-log", RichLog).write(markup)

    def _slash(self, text: str) -> None:
        parts = text.split(maxsplit=1)
        name, arg = parts[0], (parts[1] if len(parts) > 1 else "")
        if name == "/help":
            self._chat_write(
                "[b]Slash-команды:[/]\n"
                "  /bash <cmd> — быстро выполнить команду вне контекста агента\n"
                "  /model <name> — сменить модель (qwen-max, qwen-plus, qwen3…)\n"
                "  /clear — очистить чат (история агента сбрасывается)\n"
                "  /session <cmd> — команда в постоянной PTY-сессии хоста\n"
                "  /logs [n] — последние n строк журнала в чат\n"
                "  /compact — ужать историю сообщений\n"
                "  /quit — выход")
        elif name == "/bash":
            self._quick_bash(arg)
        elif name == "/session":
            self._chat_write(f"[dim]$ {esc(arg)}[/]")
            self._exec_console(arg, to_chat=True)
        elif name == "/model":
            if arg:
                self.client.model = arg
                self.model_name = arg
                self._chat_write(f"[green]Модель: {arg}[/]")
            self._update_status()
        elif name == "/clear":
            self.agent.messages = self.agent.messages[:1]
            self.query_one("#chat-log", RichLog).clear()
        elif name == "/compact":
            self.agent.compact_history(max_chars=30_000)
            self._chat_write("[green]История сжата.[/]")
        elif name == "/logs":
            n = int(arg) if arg.isdigit() else 40
            snap = self.watcher.snapshot(lines=n, priority="warning")
            self._chat_write("[b]journal (warning+):[/]\n" +
                             "\n".join(f"[dim]{esc(l)}[/]"
                                       for l in snap.splitlines()[-n:]) or "(пусто)")
        elif name == "/quit":
            self.exit()
        else:
            self._chat_write(f"[red]Неизвестная команда: {name}[/]")

    @work(thread=True)
    def _quick_bash(self, cmd: str) -> None:
        if not cmd:
            return
        res = run_command(cmd, timeout=120)
        body = esc(res.summary(4000))
        self.call_from_thread(
            self._chat_write,
            f"[b magenta]⚙ bash[/] exit={res.exit_code}\n{body}")

    # --------------------------- консоль ------------------------------ #

    @work(thread=True)
    def _exec_console(self, cmd: str, to_chat: bool = False) -> None:
        clog = self.query_one("#console-log", RichLog)
        try:
            res = get_console().run(cmd, timeout=120)
            out = res.stdout or "(нет вывода)"
            if res.stderr:
                out += f"\nstderr: {res.stderr}"
            line = f"[exit {res.exit_code}] {out}"
        except Exception as e:  # noqa: BLE001
            line = f"ошибка: {e}"
        def _show() -> None:
            if to_chat:
                self._chat_write(esc(line)[:6000])
            else:
                clog.write(line)
        self.call_from_thread(_show)

    # ------------------------- лог-перехват --------------------------- #

    _seen_log_lines = 0

    def _tick_logs(self) -> None:
        """Перенос новых перехваченных строк в вкладку Logs."""
        if not self.watcher.following:
            return
        lines = self.watcher.lines
        new = lines[self._seen_log_lines:]
        if not new:
            return
        self._seen_log_lines = len(lines)
        try:
            llog = self.query_one("#logs-log", RichLog)
        except Exception:  # noqa: BLE001
            return
        for l in new[-50:]:
            style = ("[red]" if find_errors(l) else
                     "[yellow]" if "warn" in l.lower() else "")
            llog.write(f"{style}{l}[/]" if style else l)

    @work(thread=True)
    def _logs_snapshot(self, spec: str) -> None:
        parts = spec.split()
        source = parts[0] if parts[0] in ("journal", "dmesg", "syslog") else "journal"
        lines = 100
        unit = grep = prio = None
        for p in parts[1:]:
            if p.isdigit():
                lines = int(p)
            elif p.startswith("unit="):
                unit = p[5:]
            elif p.startswith("grep="):
                grep = p[5:]
            elif p.startswith("prio"):
                prio = p.split("=", 1)[1]
        text = self.watcher.snapshot(source=source, lines=lines, unit=unit,
                                     priority=prio, grep=grep)
        def _show() -> None:
            llog = self.query_one("#logs-log", RichLog)
            llog.write(f"────── снимок {source} ──────")
            for l in text.splitlines():
                llog.write(l)
        self.call_from_thread(_show)

    # --------------------------- ошибки ------------------------------- #

    def _note_error(self, text: str, origin: str) -> None:
        errs = find_errors(text)
        if not errs:
            return
        try:
            elog = self.query_one("#errors-log", RichLog)
        except Exception:  # noqa: BLE001
            return
        elog.write(f"[b red]✖ {origin}[/] [dim]{time.strftime('%H:%M:%S')}[/]")
        for l in errs.splitlines()[:40]:
            elog.write(f"  [red]{esc(l)}[/]")
        elog.write("")

    @work(thread=True)
    def _analyze_pasted_error(self, text: str) -> None:
        elog = self.query_one("#errors-log", RichLog)
        self.call_from_thread(
            lambda: elog.write("[cyan]⏳ Qwen анализирует ошибку…[/]"))
        analysis = self.agent.auto_analyze_error(text)
        def _show() -> None:
            elog.write("[b green]🧠 Разбор ошибки:[/]")
            for l in analysis.splitlines():
                elog.write(f"  {esc(l)}")
            elog.write("")
        self.call_from_thread(_show)

    # ---------------------------- агент ------------------------------- #

    def _make_events(self) -> AgentEvents:
        current_block = {"w": None}

        def ensure_block():
            w = current_block["w"]
            if w is None:
                w = self.query_one("#chat-log", RichLog)
                w.write("[b green]⏺ Qwen:[/] ")
                current_block["w"] = w

        def on_text_delta(s: str) -> None:
            self._stream_buf += s
            # пакетная отправка через call_from_thread тяжела для стрима;
            # накапливаем и показываем по окончанию блока

        def on_assistant_done(full: str) -> None:
            buf = self._stream_buf or full
            self._stream_buf = ""
            def _w() -> None:
                w = self.query_one("#chat-log", RichLog)
                w.write("[b green]⏺[/] " + esc(buf) if buf.strip()
                        else "[dim](без текста)[/]")
            self.call_from_thread(_w)

        def on_tool_start(name: str, args: dict) -> None:
            shown = json.dumps(args, ensure_ascii=False)[:300] \
                if isinstance(args, dict) else str(args)[:300]
            def _w() -> None:
                self._chat_write(f"[b yellow]🔧 {name}[/] [dim]{esc(shown)}[/dim]")
            self.call_from_thread(_w)

        def on_tool_end(name: str, result: str) -> None:
            short = result[:1500]
            self._note_error(result, f"результат {name}")
            def _w() -> None:
                self._chat_write("[dim]↳ " + esc(short).replace("\n", "\n[dim]")
                                 + ("…" if len(result) > 1500 else "") + "[/]")
            self.call_from_thread(_w)

        def confirm(command: str, reason: str) -> bool:
            q = self._confirm_q

            def _open() -> None:
                self.push_screen(ConfirmScreen(command, reason),
                                 on_result=q.put)
            self.call_from_thread(_open)
            return q.get(timeout=600)

        return AgentEvents(on_text_delta=on_text_delta,
                           on_assistant_done=on_assistant_done,
                           on_tool_start=on_tool_start,
                           on_tool_end=on_tool_end,
                           confirm=confirm)

    @work(thread=True, exclusive=True)
    def _run_agent_turn(self, user_text: str) -> None:
        self.busy = True
        self.call_from_thread(self._update_status)
        ev = self._make_events()
        try:
            self.agent.run_turn(ev, user_text)
        except Exception as e:  # noqa: BLE001
            self.call_from_thread(
                lambda: self._chat_write(f"[red]Сбой агента: {e}[/]"))
        finally:
            self.busy = False
            self.call_from_thread(self._update_status)

    # ------------------------- действия/биндинги ---------------------- #

    def action_next_tab(self) -> None:
        tabs = self.query_one(TabbedContent)
        ids = tabs.tab_names
        i = ids.index(tabs.active) if tabs.active in ids else 0
        tabs.active = ids[(i + 1) % len(ids)]

    def action_interrupt(self) -> None:
        if self.busy:
            self.agent.cancelled = True
            get_console().interrupt()
            self._chat_write("[yellow]■ прерывание запрошено…[/]")
        else:
            self.notify("Нажми Ctrl+Q для выхода", severity="warning")

    def action_quit_agent(self) -> None:
        self.watcher.stop_follow()
        reset_console()
        self.exit()

    def on_unmount(self) -> None:
        self.watcher.stop_follow()
        reset_console()


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(prog="qwen-agent",
                                 description="TUI-агент на базе Qwen для Ubuntu")
    ap.add_argument("--model", default=os.environ.get("QWEN_MODEL", DEFAULT_MODEL))
    ap.add_argument("task", nargs="*", help="первая задача (опционально)")
    args = ap.parse_args()
    initial = " ".join(args.task)

    class StartupApp(QwenAgentApp):
        def on_mount(self) -> None:  # noqa: D102
            super().on_mount()
            if initial:
                inp = self.query_one("#chat-input", Input)
                inp.value = initial
                self.post_message(Input.Submitted(inp, initial))

    StartupApp(model=args.model).run()


if __name__ == "__main__":
    main()
