#!/bin/bash

# Configuration
BOT_DIR="/Users/mt/workspace/toption-algo"
PYTHON_BIN="$BOT_DIR/venv/bin/python"
MAIN_SCRIPT="$BOT_DIR/main.py"
PID_FILE="$BOT_DIR/bot.pid"
LOG_FILE="$BOT_DIR/data/logs/bot.log"

# Ensure log directory exists
mkdir -p "$BOT_DIR/data/logs"

# Colors for pretty printing
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
NC='\033[0m' # No Color

is_running() {
    if [ -f "$PID_FILE" ]; then
        PID=$(cat "$PID_FILE")
        if ps -p "$PID" > /dev/null 2>&1; then
            return 0 # Running
        fi
    fi
    return 1 # Not running
}

start() {
    if is_running; then
        echo -e "${YELLOW}Bot is already running (PID: $(cat "$PID_FILE")).${NC}"
        return
    fi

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
        ;;
    logs)
        logs
        ;;
    *)
        echo "Usage: $0 {start|stop|restart|status|logs}"
        exit 1
        ;;
esac
