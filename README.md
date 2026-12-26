# Qwen Agent — TUI-агент для Ubuntu

Агент в терминале (TUI) на базе **Qwen** с полным управлением хостом Linux:
захват консоли через PTY, выполнение команд, мониторинг системных логов
(journalctl / dmesg / syslog), анализ ошибок, написание и правка кода.

## Возможности

- **Чат-агент**: модель вызывает инструменты (shell, файлы, логи) в цикле, как Claude Code / Codex / Kimi CLI.
- **Вкладка «Консоль»**: интерактивный PTY-терминал — состояние (cd, env) сохраняется между командами агента и вашими `/bash`.
- **Вкладка «Логи»**: живой захват `journalctl -f`, `dmesg -w`, syslog; фильтры по приоритету.
- **Вкладка «Ошибки»**: автодетект ошибок в выводе команд и логах + запрос анализа модели.
- **Подтверждение опасных команд** (rm -rf, dd, mkfs и т.п.) перед выполнением.
- **Slash-команды**: `/bash <cmd>`, `/logs [n]`, `/errors [query]`, `/model <имя>`, `/clear`, `/help`.

## Установка из Git (одной командой)

```bash
curl -fsSL https://raw.githubusercontent.com/<ВАШ_ЛОГИН>/qwen-agent/main/install.sh | bash
```

Скрипт:
1. проверит Ubuntu/Debian и Python ≥ 3.10, доустановит зависимости через apt;
2. клонирует репозиторий в `~/.local/src/qwen-agent` (повторный запуск = обновление через git pull);
3. создаст venv `~/.local/share/qwen-agent/venv` и установит пакет;
4. добавит команду `qwen-agent` в PATH (`~/.local/bin`) и ярлык в меню приложений;
5. создаст шаблон конфига `~/.config/qwen-agent/env`.

Другие опции:

```bash
bash install.sh --repo https://gitlab.com/me/qwen-agent.git --branch dev
bash install.sh --no-desktop      # без .desktop-ярлыка
bash install.sh --uninstall       # удалить всё (конфиг сохраняется)
```

## Первый запуск

```bash
nano ~/.config/qwen-agent/env     # впишите DASHSCOPE_API_KEY=sk-...
qwen-agent
```

Ключ получается на https://dashscope.console.aliyun.com/ (Alibaba Cloud Model Studio).
Можно использовать любой OpenAI-совместимый эндпоинт, изменив `QWEN_BASE_URL`
и `QWEN_MODEL` в том же файле (или экспортировав переменные окружения).

## Обновление

Просто повторно запустите установку:

```bash
curl -fsSL https://raw.githubusercontent.com/<ВАШ_ЛОГИН>/qwen-agent/main/install.sh | bash
```

## Ручная установка

```bash
git clone https://github.com/<ВАШ_ЛОГИН>/qwen-agent.git
cd qwen-agent
python3 -m venv .venv && .venv/bin/pip install .
.venv/bin/python -m qwen_agent
```

## Переменные окружения

| Переменная        | По умолчанию                              | Описание                        |
|-------------------|-------------------------------------------|---------------------------------|
| DASHSCOPE_API_KEY | —                                         | API-ключ Qwen (обязательно)     |
| QWEN_MODEL        | qwen-plus                                 | Модель (qwen-max, qwen-turbo…)  |
| QWEN_BASE_URL     | https://dashscope…compatible-mode/v1      | OpenAI-совместимый endpoint     |

## Лицензия

MIT — см. [LICENSE](LICENSE).
