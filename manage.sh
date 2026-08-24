#!/bin/bash

# Configuration: resolve paths from this script, not the caller's working
# directory (important for systemd/cron and remote administration).
BOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="$BOT_DIR/venv/bin/python"
MAIN_SCRIPT="$BOT_DIR/main.py"
PID_FILE="$BOT_DIR/bot.pid"
LOG_FILE="$BOT_DIR/data/logs/bot.log"
TOKEN_FILE="$BOT_DIR/.tokens.env"

# Ensure log directory exists
mkdir -p "$BOT_DIR/data/logs"

# Colors for pretty printing
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
NC='\033[0m' # No Color

load_tokens() {
    if [ ! -f "$TOKEN_FILE" ]; then
        echo -e "${YELLOW}Token file not found: $TOKEN_FILE${NC}"
        return 1
    fi

    # Export every variable declared in the private token file to child
    # processes started by this script.
    set -a
    # shellcheck disable=SC1090
    . "$TOKEN_FILE"
    set +a
}

is_running() {
    if [ -f "$PID_FILE" ]; then
        PID=$(cat "$PID_FILE")
        if ps -p "$PID" > /dev/null 2>&1; then
            return 0 # Running
        fi
    fi
    return 1 # Not running
}

rotate_log() {
    if [ -f "$LOG_FILE" ] && [ -s "$LOG_FILE" ]; then
        TIMESTAMP=$(date +"%Y%m%d_%H%M%S")
        RAND_NUM=$((1000 + RANDOM % 9000))
        ARCHIVE_LOG="$BOT_DIR/data/logs/bot_${TIMESTAMP}_${RAND_NUM}.log"
        mv "$LOG_FILE" "$ARCHIVE_LOG"
        echo -e "${YELLOW}Archived previous log to: $ARCHIVE_LOG${NC}"
    fi
}

start() {
    if is_running; then
        echo -e "${YELLOW}Bot is already running (PID: $(cat "$PID_FILE")).${NC}"
        return
    fi

    load_tokens || echo -e "${YELLOW}Starting without Telegram credentials.${NC}"
    rotate_log

    echo -e "${GREEN}Starting Bot...${NC}"
    # Run python unbuffered (-u) in background, redirect stdout and stderr to LOG_FILE
    # Use nohup so it detaches from terminal
    nohup "$PYTHON_BIN" -u "$MAIN_SCRIPT" >> "$LOG_FILE" 2>&1 &
    
    # Save PID
    PID=$!
    echo "$PID" > "$PID_FILE"
    
    # Wait briefly to verify it started successfully
    sleep 1.5
    if is_running; then
        echo -e "${GREEN}Bot started successfully (PID: $PID).${NC}"
        echo -e "Logs are being written to: ${YELLOW}$LOG_FILE${NC}"
    else
        echo -e "${RED}Bot failed to start. Check logs for details: $LOG_FILE${NC}"
        tail -n 20 "$LOG_FILE"
    fi
}

stop() {
    if ! is_running; then
        echo -e "${YELLOW}Bot is not running.${NC}"
        # Cleanup stale pid file if exists
        [ -f "$PID_FILE" ] && rm "$PID_FILE"
        return
    fi

    PID=$(cat "$PID_FILE")
    echo -e "${GREEN}Stopping Bot (PID: $PID)...${NC}"
    
    # Try SIGTERM first
    kill "$PID"
    
    # Wait for up to 10 seconds for clean shutdown
    for i in {1..10}; do
        if ! ps -p "$PID" > /dev/null 2>&1; then
            break
        fi
        sleep 1
    done

    # Force kill if still running after 10 seconds
    if ps -p "$PID" > /dev/null 2>&1; then
        echo -e "${YELLOW}Bot did not stop cleanly. Forcing shutdown (SIGKILL)...${NC}"
        kill -9 "$PID"
    fi

    rm "$PID_FILE"
    echo -e "${GREEN}Bot stopped successfully.${NC}"
}

status() {
    if is_running; then
        PID=$(cat "$PID_FILE")
        UPTIME=$(ps -p "$PID" -o etime= 2>/dev/null | xargs)
        echo -e "${GREEN}Bot Status: RUNNING${NC}"
        echo -e "PID: ${YELLOW}$PID${NC}"
        echo -e "Uptime: ${YELLOW}$UPTIME${NC}"
        echo -e "Log File: ${YELLOW}$LOG_FILE${NC}"
    else
        echo -e "${RED}Bot Status: STOPPED${NC}"
    fi
}

restart() {
    stop
    sleep 2
    start
}

logs() {
    if [ ! -f "$LOG_FILE" ]; then
        echo -e "${RED}Log file does not exist yet.${NC}"
        return
    fi
    echo -e "${GREEN}Displaying last 50 lines of log (Press Ctrl+C to exit):${NC}"
    tail -n 50 -f "$LOG_FILE"
}

# ─── Config Bot Management ───
CONFIG_BOT_SCRIPT="$BOT_DIR/tools/config_bot.py"
CONFIG_PID_FILE="$BOT_DIR/config_bot.pid"
CONFIG_LOG_FILE="$BOT_DIR/data/logs/config_bot.log"

config_is_running() {
    if [ -f "$CONFIG_PID_FILE" ]; then
        PID=$(cat "$CONFIG_PID_FILE")
        if ps -p "$PID" > /dev/null 2>&1; then
            return 0
        fi
    fi
    return 1
}

config_start() {
    if config_is_running; then
        echo -e "${YELLOW}Config Bot is already running (PID: $(cat "$CONFIG_PID_FILE")).${NC}"
        return
    fi

    if ! load_tokens; then
        return 1
    fi
    if [ -z "$TOPTION_CONFIG_BOT_TOKEN" ]; then
        echo -e "${RED}TOPTION_CONFIG_BOT_TOKEN is not configured in $TOKEN_FILE.${NC}"
        return 1
    fi
    if [ -z "$TOPTION_TELEGRAM_ALLOWED_USERS" ]; then
        echo -e "${RED}TOPTION_TELEGRAM_ALLOWED_USERS is not configured in $TOKEN_FILE.${NC}"
        return 1
    fi

    echo -e "${GREEN}Starting Config Bot...${NC}"
    nohup "$PYTHON_BIN" -u "$CONFIG_BOT_SCRIPT" >> "$CONFIG_LOG_FILE" 2>&1 &
    PID=$!
    echo "$PID" > "$CONFIG_PID_FILE"
    sleep 1.5
    if config_is_running; then
        echo -e "${GREEN}Config Bot started (PID: $PID).${NC}"
    else
        echo -e "${RED}Config Bot failed to start. Check: $CONFIG_LOG_FILE${NC}"
        tail -n 10 "$CONFIG_LOG_FILE"
    fi
}

config_stop() {
    if ! config_is_running; then
        echo -e "${YELLOW}Config Bot is not running.${NC}"
        [ -f "$CONFIG_PID_FILE" ] && rm "$CONFIG_PID_FILE"
        return
    fi
    PID=$(cat "$CONFIG_PID_FILE")
    echo -e "${GREEN}Stopping Config Bot (PID: $PID)...${NC}"
    kill "$PID"
    for i in {1..5}; do
        if ! ps -p "$PID" > /dev/null 2>&1; then break; fi
        sleep 1
    done
    if ps -p "$PID" > /dev/null 2>&1; then
        kill -9 "$PID"
    fi
    rm "$CONFIG_PID_FILE"
    echo -e "${GREEN}Config Bot stopped.${NC}"
}

config_status() {
    if config_is_running; then
        PID=$(cat "$CONFIG_PID_FILE")
        UPTIME=$(ps -p "$PID" -o etime= 2>/dev/null | xargs)
        echo -e "${GREEN}Config Bot: RUNNING${NC} (PID: $PID, Uptime: $UPTIME)"
    else
        echo -e "${RED}Config Bot: STOPPED${NC}"
    fi
}

case "$1" in
    start)
        start
        ;;
    stop)
        stop
        ;;
    restart)
        restart
        ;;
    status)
        status
        config_status
        ;;
    logs)
        logs
        ;;
    config-start)
        config_start
        ;;
    config-stop)
        config_stop
        ;;
    config-restart)
        config_stop
        sleep 1
        config_start
        ;;
    config-status)
        config_status
        ;;
    *)
        echo "Usage: $0 {start|stop|restart|status|logs|config-start|config-stop|config-restart|config-status}"
        exit 1
        ;;
esac
