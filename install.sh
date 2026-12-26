#!/usr/bin/env bash
# ============================================================================
# install.sh — установка Qwen Agent (TUI) из Git-репозитория на Ubuntu Linux
#
#   Скачать и запустить одной строкой:
#     curl -fsSL https://raw.githubusercontent.com/<you>/qwen-agent/main/install.sh | bash
#   Или клонировать репозиторий и выполнить:
#     ./install.sh
#
#   Что делает скрипт:
#     1. Проверяет систему (Ubuntu/Debian, python3 >= 3.10, git).
#     2. Ставит недостающие зависимости через apt (git, python3, venv).
#     3. Клонирует (или обновляет через git pull) репозиторий в ~/.local/src/qwen-agent.
#     4. Создаёт виртуальное окружение ~/.local/share/qwen-agent/venv.
#     5. Устанавливает пакет qwen-agent (pip install .) внутрь venv.
#     6. Создаёт симлинк ~/.local/bin/qwen-agent и добавляет его в PATH.
#     7. Генерирует .desktop-файл для запуска из меню приложений (опционально).
#     8. Пишет шаблон конфига с DASHSCOPE_API_KEY, если конфига ещё нет.
#
#   Флаги:
#     --repo URL      другой URL репозитория (по умолчанию REPO_URL ниже)
#     --branch NAME   ветка (по умолчанию main)
#     --prefix DIR    куда ставить (по умолчанию ~/.local)
#     --uninstall     удалить всё установленное этим скриптом
#     --no-desktop    не создавать .desktop-файл
#     -h, --help      справка
# ============================================================================
set -euo pipefail

# ----------------------------- Настройки по умолчанию ----------------------
REPO_URL="${REPO_URL:-https://github.com/qwen-tui/qwen-agent.git}"
BRANCH="${BRANCH:-main}"
PREFIX="${PREFIX:-$HOME/.local}"
SRC_DIR="$PREFIX/src/qwen-agent"          # git-клон
VENV_DIR="$PREFIX/share/qwen-agent/venv"  # виртуальное окружение
BIN_LINK="$PREFIX/bin/qwen-agent"         # команда в PATH
DESKTOP_FILE="$HOME/.local/share/applications/qwen-agent.desktop"
ENV_FILE="$HOME/.config/qwen-agent/env"   # хранение API-ключа
MIN_PY=10                                 # минорная версия python3 (3.10)

C_RED=$'\e[31m'; C_GRN=$'\e[32m'; C_YEL=$'\e[33m'; C_BLU=$'\e[36m'; C_RST=$'\e[0m'

log()  { printf '%s[qwen-agent]%s %s\n' "$C_BLU" "$C_RST" "$*"; }
ok()   { printf '%s ✔%s %s\n' "$C_GRN" "$C_RST" "$*"; }
warn() { printf '%s ⚠%s %s\n' "$C_YEL" "$C_RST" "$*"; }
die()  { printf '%s ✘ %s%s\n' "$C_RED" "$*" "$C_RST" >&2; exit 1; }

usage() { sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'; exit 0; }

UNINSTALL=0
WITH_DESKTOP=1
while [[ $# -gt 0 ]]; do
    case "$1" in
        --repo)      REPO_URL="$2"; shift 2 ;;
        --branch)    BRANCH="$2"; shift 2 ;;
        --prefix)    PREFIX="$2"; shift 2 ;;
        --no-desktop) WITH_DESKTOP=0; shift ;;
        --uninstall) UNINSTALL=1; shift ;;
        -h|--help)   usage ;;
        *) die "Неизвестный аргумент: $1 (см. --help)" ;;
    esac
done
# пересчёт путей при другом --prefix
SRC_DIR="$PREFIX/src/qwen-agent"
VENV_DIR="$PREFIX/share/qwen-agent/venv"
BIN_LINK="$PREFIX/bin/qwen-agent"

# ----------------------------- Деинсталляция --------------------------------
do_uninstall() {
    log "Удаление Qwen Agent..."
    [[ -e "$BIN_LINK" ]] && rm -f "$BIN_LINK" && ok "Удалён $BIN_LINK"
    [[ -d "$VENV_DIR" ]] && rm -rf "$(dirname "$VENV_DIR")" && ok "Удалено venv: $VENV_DIR"
    [[ -d "$SRC_DIR" ]]  && rm -rf "$SRC_DIR" && ok "Удалён клон: $SRC_DIR"
    [[ -f "$DESKTOP_FILE" ]] && rm -f "$DESKTOP_FILE" && ok "Удалён ярлык меню"
    if command -v update-desktop-database >/dev/null 2>&1; then
        update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
    fi
    warn "Конфиг с API-ключом ($ENV_FILE) оставлен. Удалите вручную: rm -f '$ENV_FILE'"
    ok "Готово."
    exit 0
}
[[ $UNINSTALL -eq 1 ]] && do_uninstall

# ----------------------------- Проверки системы -----------------------------
log "Проверка системы..."
if [[ -r /etc/os-release ]]; then
    . /etc/os-release
    case "${ID:-}" in
        ubuntu|debian|pop|linuxmint|elementary|zorin) ok "Дистрибутив: ${PRETTY_NAME:-$ID}" ;;
        "") warn "os-release пуст — продолжаем" ;;
        *)  warn "Скрипт рассчитан на Ubuntu/Debian-подобные (${ID:-?}). Пробуем продолжить..." ;;
    esac
else
    warn "/etc/os-release не найден — продолжаем вслепую"
fi

SUDO=""
if [[ $EUID -ne 0 ]]; then
    if command -v sudo >/dev/null 2>&1; then
        SUDO="sudo"
    else
        warn "Нет root и нет sudo: системные пакеты не будут установлены автоматически"
    fi
fi

need_apt=()
command -v git >/dev/null 2>&1 || need_apt+=(git)
if ! command -v python3 >/dev/null 2>&1; then
    need_apt+=(python3 python3-pip)
else
    PYVER=$(python3 -c 'import sys; print(sys.version_info[1] >= '"$MIN_PY"')' 2>/dev/null || echo False)
    [[ "$PYVER" == "True" ]] || die "Нужен python3 >= 3.$MIN_PY (найден $(python3 -V 2>&1)). Обновите систему."
fi
python3 -c 'import ensurepip' 2>/dev/null || need_apt+=(python3-venv)

if [[ ${#need_apt[@]} -gt 0 ]]; then
    log "Установка недостающих пакетов: ${need_apt[*]}"
    if [[ -n "$SUDO" ]] || [[ $EUID -eq 0 ]]; then
        $SUDO apt-get update -qq
        $SUDO DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${need_apt[@]}"
        ok "APT-пакеты установлены"
    else
        die "Не хватает: ${need_apt[*]} (нет sudo для установки)"
    fi
else
    ok "Зависимости на месте (git, python3$(python3 -V 2>&1 | awk '{print $2}'))"
fi

# ----------------------------- Клон / обновление ----------------------------
mkdir -p "$PREFIX/bin" "$(dirname "$SRC_DIR")"
if [[ -d "$SRC_DIR/.git" ]]; then
    log "Репозиторий уже клонирован — обновление (git pull)..."
    git -C "$SRC_DIR" fetch --quiet origin "$BRANCH"
    git -C "$SRC_DIR" checkout --quiet "$BRANCH"
    git -C "$SRC_DIR" reset --hard --quiet "origin/$BRANCH"
    ok "Код обновлён до origin/$BRANCH ($(git -C "$SRC_DIR" rev-parse --short HEAD))"
elif [[ -e "$SRC_DIR" ]]; then
    die "$SRC_DIR существует, но это не git-репозиторий. Удалите каталог или укажите другой --prefix."
else
    log "Клонирование $REPO_URL (ветка $BRANCH)..."
    git clone --quiet --depth 1 --branch "$BRANCH" "$REPO_URL" "$SRC_DIR"
    ok "Клонировано в $SRC_DIR"
fi

# Если локальный /workspace — это тот же проект, даём возможность поставить отсюда
if [[ -f "$SRC_DIR/pyproject.toml" ]]; then
    ok "pyproject.toml найден"
else
    die "В клоне нет pyproject.toml — репозиторий не похож на qwen-agent. Проверьте --repo."
fi

# ----------------------------- Виртуальное окружение ------------------------
if [[ ! -x "$VENV_DIR/bin/python" ]]; then
    log "Создание виртуального окружения $VENV_DIR..."
    python3 -m venv "$VENV_DIR"
    ok "venv создано"
else
    ok "venv уже существует"
fi
VPY="$VENV_DIR/bin/python"

log "Обновление pip/setuptools/wheel..."
"$VPY" -m pip install --quiet --upgrade pip setuptools wheel
log "Установка пакета из $SRC_DIR..."
"$VPY" -m pip install --quiet "$SRC_DIR"
ok "Пакет qwen-agent установлен"

# Быстрая самопроверка импорта
"$VPY" - <<'PYEOF' || die "Самопроверка модуля не прошла"
import qwen_agent, qwen_agent.app, qwen_agent.shell, qwen_agent.tools
print("import ok:", getattr(qwen_agent, "__version__", "?"))
PYEOF

# ----------------------------- Симлинк в PATH --------------------------------
ln -sf "$VENV_DIR/bin/qwen-agent" "$BIN_LINK"
ok "Создана команда: $BIN_LINK -> $VENV_DIR/bin/qwen-agent"

PATH_NOTE=""
case ":$PATH:" in
    *":$PREFIX/bin:"*) : ;;
    *)
        SHELLRC="$HOME/.bashrc"
        if ! grep -qs 'qwen-agent PATH' "$SHELLRC"; then
            printf '\n# qwen-agent PATH\nexport PATH="%s:$PATH" # qwen-agent PATH\n' "$PREFIX/bin" >> "$SHELLRC"
        fi
        PATH_NOTE="В $SHELLRC добавлен PATH. Выполните: source ~/.bashrc"
        ;;
esac

# ----------------------------- Конфиг с API-ключом --------------------------
mkdir -p "$(dirname "$ENV_FILE")"
if [[ ! -f "$ENV_FILE" ]]; then
    cat > "$ENV_FILE" <<'ENVEOF'
# Qwen Agent — переменные окружения (загружается автоматически)
# Ключ DashScope (Alibaba Cloud Model Studio): https://dashscope.console.aliyun.com/
export DASHSCOPE_API_KEY="sk-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
# Модель по умолчанию (qwen-max, qwen-plus, qwen-turbo, qwen2.5-coder-32b-instruct ...)
export QWEN_MODEL="qwen-plus"
# Совместимый OpenAI-эндпоинт (для self-hosted vLLM/Ollama укажите свой):
export QWEN_BASE_URL="https://dashscope.aliyuncs.com/compatible-mode/v1"
ENVEOF
    chmod 600 "$ENV_FILE"
    ok "Создан шаблон конфига: $ENV_FILE"
else
    ok "Конфиг уже существует: $ENV_FILE"
fi
if [[ -z "${DASHSCOPE_API_KEY:-}" ]] && grep -q 'sk-xxxx' "$ENV_FILE" 2>/dev/null; then
    warn "API-ключ не заполнен. Отредактируйте $ENV_FILE (строка DASHSCOPE_API_KEY)."
fi

# Автозагрузка конфига в bashrc
if ! grep -qs 'qwen-agent env' "$HOME/.bashrc"; then
    printf '\n[ -f "%s" ] && source "%s" # qwen-agent env\n' "$ENV_FILE" "$ENV_FILE" >> "$HOME/.bashrc"
fi

# ----------------------------- Desktop-ярлык ---------------------------------
if [[ $WITH_DESKTOP -eq 1 ]] && command -v desktop-file-validate >/dev/null 2>&1 || [[ $WITH_DESKTOP -eq 1 && -d "$HOME/.local/share/applications" ]]; then
    mkdir -p "$HOME/.local/share/applications"
    cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=Qwen Agent (TUI)
Comment=Терминальный агент на Qwen: консоль, логи, код
Exec=bash -lc 'source "$ENV_FILE" 2>/dev/null; "$BIN_LINK"'
Terminal=true
Categories=Development;Utility;SystemMonitor;
Keywords=qwen;agent;tui;terminal;logs;
EOF
    command -v update-desktop-database >/dev/null 2>&1 && \
        update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
    ok "Ярлык меню: $DESKTOP_FILE"
fi

# ----------------------------- Итог -----------------------------------------
echo
ok "Установка завершена!"
echo
echo "  Запуск:        qwen-agent"
echo "  Конфиг/ключ:   $ENV_FILE"
echo "  Исходники:     $SRC_DIR (обновление повторным запуском install.sh)"
echo "  Логи агента:   внутри TUI, вкладка «Логи»"
[[ -n "$PATH_NOTE" ]] && echo "  $PATH_NOTE"
echo
echo "  Обновление:    bash install.sh"
echo "  Удаление:      bash install.sh --uninstall"
echo
