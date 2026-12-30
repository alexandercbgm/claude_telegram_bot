#!/bin/bash
# Installs or updates the bot as the systemd service "claude-bot". Run as root:
#   bash install.sh
# Messages are in Latin letters because a Windows console may not show Cyrillic.
set -euo pipefail
umask 022

REPO="${REPO:-alexandercbgm/claude_telegram_bot}"
BRANCH="${BRANCH:-main}"
APP=/opt/claude-bot
ENV_FILE=/etc/claude-bot.env
UNIT=/etc/systemd/system/claude-bot.service
RUN_AS=claudebot
MONEY='^(0*[1-9][0-9]*(\.[0-9]+)?|0*\.0*[1-9][0-9]*)$' # more than zero

say() { echo "==> $*"; }
fail() { echo "OSHIBKA: $*" >&2; exit 1; }

setting() { # setting NAME: the saved value or nothing
    [ -f "$ENV_FILE" ] && sed -n "s/^$1=//p" "$ENV_FILE" | tail -1 || true
}

ask_number() { # ask_number "question" "default" "what a good value looks like"
    local reply
    while true; do
        read -r -p "$1 [$2]: " reply < /dev/tty
        reply=$(echo "${reply:-$2}" | tr ',' '.' | tr -cd '0-9.-')
        [[ "$reply" =~ $3 ]] && break
        echo "Nuzhno chislo, poprobujte eshche raz." > /dev/tty
    done
    echo "$reply"
}

ask_secret() { # ask_secret "question" "what a good value looks like"
    local reply
    while true; do
        read -r -s -p "$1 (simvoly ne vidny): " reply < /dev/tty
        echo > /dev/tty
        reply=$(echo "$reply" | tr -d '[:space:]')
        [[ "$reply" =~ $2 ]] && break
        echo "Ne pohozhe na nuzhnuyu stroku, poprobujte eshche raz." > /dev/tty
    done
    echo "Prinyato, simvolov: ${#reply}" > /dev/tty
    echo "$reply"
}

find_python() {
    local p
    for p in python3 python3.13 python3.12 python3.11 python3.10; do
        if command -v "$p" > /dev/null && "$p" -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
            command -v "$p"
            return
        fi
    done
}

install_code() {
    say "Skachivayu kod i biblioteki"
    local new python
    python=$(find_python)
    [ -n "$python" ] || fail "nuzhen Python 3.10 ili novee, a zdes $(python3 --version 2>&1 || echo net)"
    if ! "$python" -c 'import ensurepip, venv' 2> /dev/null; then
        apt-get update -qq
        apt-get install -y -qq "python$("$python" -c 'import sys; print("%d.%d" % sys.version_info[:2])')-venv" > /dev/null
    fi
    new=$(mktemp -d "$APP.XXXXXX")
    trap "rm -rf '$new'" EXIT
    curl -fsSL "https://codeload.github.com/$REPO/tar.gz/refs/heads/$BRANCH" | tar xz -C "$new" --strip-components=1
    mkdir -p "$APP"
    [ -x "$APP/venv/bin/python" ] || "$python" -m venv "$APP/venv"
    nice "$APP/venv/bin/pip" install -q --no-cache-dir --disable-pip-version-check -r "$new/requirements.txt"
    rm -rf "$APP/bot"
    cp -r "$new/bot" "$APP/bot"
    "$APP/venv/bin/python" -m compileall -q "$APP/bot"
    chmod -R a+rX "$APP"
}

write_settings() { # token, key, code, day, week, offset
    (
        umask 077
        cat > "$ENV_FILE.new" << END
TELEGRAM_BOT_TOKEN=$1
ANTHROPIC_API_KEY=$2
PAIR_CODE=$3
LIMIT_DAY_USD=$4
LIMIT_WEEK_USD=$5
UTC_OFFSET=$6
END
        # Everything else that was set by hand stays.
        [ -f "$ENV_FILE" ] && grep -v -E "^(TELEGRAM_BOT_TOKEN|ANTHROPIC_API_KEY|PAIR_CODE|LIMIT_DAY_USD|LIMIT_WEEK_USD|UTC_OFFSET)=" \
            "$ENV_FILE" >> "$ENV_FILE.new" || true
    )
    mv "$ENV_FILE.new" "$ENV_FILE"
}

run_bot() { # runs the bot's own command with the saved settings, not as root
    systemd-run --quiet --pipe --wait --collect -p User="$RUN_AS" -p EnvironmentFile="$ENV_FILE" \
        -p WorkingDirectory="$APP" -p StateDirectory=claude-bot -p PrivateTmp=yes \
        "$APP/venv/bin/python" -m bot "$@"
}

settings() {
    local token key code day week offset status
    token=$(setting TELEGRAM_BOT_TOKEN) key=$(setting ANTHROPIC_API_KEY) code=$(setting PAIR_CODE)
    day=$(setting LIMIT_DAY_USD) week=$(setting LIMIT_WEEK_USD) offset=$(setting UTC_OFFSET)
    if [ -z "$offset" ]; then
        day=$(ask_number "Dnevnoj limit, dollarov" 1 "$MONEY")
        week=$(ask_number "Nedelnyj limit, dollarov" 5 "$MONEY")
        offset=$(ask_number "Chasovoj poyas, chasov ot UTC (Moskva 3)" 3 '^-?1?[0-9](\.[0-9]+)?$')
    fi
    [ -n "$code" ] || code=$(od -An -N12 -tx1 /dev/urandom | tr -d ' \n')
    while true; do
        [ -n "$token" ] || token=$(ask_secret "Token bota iz BotFather" '^[0-9]+:[A-Za-z0-9_-]{30,}$')
        [ -n "$key" ] || key=$(ask_secret "Klyuch Claude API" '^sk-ant-[A-Za-z0-9_-]{20,}$')
        write_settings "$token" "$key" "$code" "$day" "$week" "$offset"
        say "Proveryayu token, klyuch i pesochnicu (do minuty)"
        status=0
        run_bot --check || status=$?
        case $status in
            0) return ;;
            10) token="" ;;
            20) key="" ;;
            50)
                say "S fajlami ne poluchilos, ostalnoe rabotaet. Prishlite etot tekst Claude"
                return
                ;;
            30) fail "na schete Claude API net deneg. Popolnite ego na platform.claude.com i povtorite komandu" ;;
            *) fail "proverka ne proshla. Prishlite etot tekst Claude" ;;
        esac
    done
}

install_service() {
    cat > "$UNIT" << END
[Unit]
Description=Claude in Telegram
After=network-online.target
Wants=network-online.target

[Service]
User=$RUN_AS
WorkingDirectory=$APP
EnvironmentFile=$ENV_FILE
ExecStart=$APP/venv/bin/python -m bot
StateDirectory=claude-bot
StateDirectoryMode=0700
Restart=always
RestartSec=10
RestartPreventExitStatus=78
TimeoutStopSec=30

# If memory runs out, this service goes first, not its neighbours.
MemoryHigh=250M
MemoryMax=350M
OOMScoreAdjust=600
Nice=5

NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
CapabilityBoundingSet=

[Install]
WantedBy=multi-user.target
END
    systemctl daemon-reload
    systemctl enable --quiet claude-bot
    systemctl restart claude-bot
}

show_result() {
    local name
    sleep 5
    systemctl is-active --quiet claude-bot || {
        journalctl -u claude-bot -n 20 --no-pager
        fail "bot ne zapustilsya. Prishlite etot tekst Claude"
    }
    name=$(journalctl -u claude-bot -n 50 --no-pager -o cat | sed -n 's/.*started as @//p' | tail -1)
    say "GOTOVO. Bot rabotaet."
    echo
    echo "Otkrojte etu ssylku v Telegrame i nazhmite Start:"
    echo "https://t.me/$name?start=$(setting PAIR_CODE)"
    echo
}

[ "$(id -u)" = 0 ] || fail "zapustite ot imeni root"
command -v systemctl > /dev/null || fail "na servere net systemd"
[ -f "$ENV_FILE" ] || (: < /dev/tty) 2> /dev/null || fail "nuzhen terminal: dobavte k ssh klyuch -t"
free_mb=$(awk '/^MemAvailable/ { print int($2 / 1024) }' /proc/meminfo)
[ "$free_mb" -ge 200 ] || fail "svobodno tolko $free_mb MB pamyati, server chem-to zanyat. Povtorite pozzhe"
id "$RUN_AS" > /dev/null 2>&1 || useradd --system --home-dir /nonexistent --shell /usr/sbin/nologin "$RUN_AS"
install_code
settings
install_service
show_result
