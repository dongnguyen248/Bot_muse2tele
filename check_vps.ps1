param(
    [switch]$Tunnel,
    [switch]$NoAutoPost
)

$ErrorActionPreference = "Stop"

$Key = "$HOME\.ssh\oci_vps.key"
$Target = "ubuntu@168.110.44.100"
$AppDir = "/opt/Muse2Tele"
$StartAutoPost = if ($NoAutoPost) { "0" } else { "1" }

if (-not (Test-Path $Key)) {
    Write-Error "Khong tim thay SSH key: $Key"
    exit 1
}

$RemoteScript = @"
set -e
APP_DIR="$AppDir"
PY="$AppDir/.venv/bin/python"
LOG_DIR="$AppDir/logs_vps"
START_AUTOPOST="$StartAutoPost"

mkdir -p "`$LOG_DIR"

if [ -f "`$APP_DIR/.env" ]; then
    set -a
    . "`$APP_DIR/.env"
    set +a
fi

export FOXPROFILE_API_HOST="`${FOXPROFILE_API_HOST:-127.0.0.1}"
export FOXPROFILE_API_PORT="`${FOXPROFILE_API_PORT:-8090}"

echo "=== Kiem tra services Muse2Tele tren VPS ==="

# 1. FoxProfile server
if pgrep -f "src\.server" >/dev/null 2>&1; then
    echo "[OK] FoxProfile dang chay (PID: `$(pgrep -f 'src\.server' | tr '\n' ' '))"
else
    echo "[START] Dang khoi dong FoxProfile..."
    cd "`$APP_DIR/foxprofile/repo"
    nohup "`$PY" -m src.server > "`$LOG_DIR/foxprofile.log" 2>&1 < /dev/null &
    sleep 2
fi

# Cho FoxProfile API san sang
for i in `$(seq 1 15); do
    if curl -sf "http://127.0.0.1:`${FOXPROFILE_API_PORT}/api/v1/health" >/dev/null 2>&1; then
        echo "[OK] FoxProfile API san sang tai http://127.0.0.1:`${FOXPROFILE_API_PORT}"
        break
    fi
    if [ "`$i" -eq 15 ]; then
        echo "[WARN] FoxProfile API chua phan hoi sau 15s. Xem log: `$LOG_DIR/foxprofile.log"
    fi
    sleep 1
done

# 2. Muse2Tele Telegram Bot
if pgrep -f "muse_telebot\.py" >/dev/null 2>&1; then
    echo "[OK] Muse2Tele Bot dang chay (PID: `$(pgrep -f 'muse_telebot\.py' | tr '\n' ' '))"
else
    echo "[START] Dang khoi dong Muse2Tele Bot..."
    cd "`$APP_DIR/muse_telebot"
    nohup "`$PY" muse_telebot.py > "`$LOG_DIR/bot.log" 2>&1 < /dev/null &
    sleep 2
    if pgrep -f "muse_telebot\.py" >/dev/null 2>&1; then
        echo "[OK] Da bat Muse2Tele Bot (PID: `$(pgrep -f 'muse_telebot\.py' | tr '\n' ' '))"
    else
        echo "[ERR] Khong bat duoc Muse2Tele Bot. Xem log: `$LOG_DIR/bot.log"
    fi
fi

# 3. AutoPost (neu bat)
if [ "`$START_AUTOPOST" = "1" ]; then
    if pgrep -f "auto_post\.py" >/dev/null 2>&1; then
        echo "[OK] AutoPost dang chay (PID: `$(pgrep -f 'auto_post\.py' | tr '\n' ' '))"
    else
        echo "[START] Dang khoi dong AutoPost..."
        cd "`$APP_DIR/social_post"
        nohup "`$PY" auto_post.py > "`$LOG_DIR/autopost.log" 2>&1 < /dev/null &
        sleep 2
        if pgrep -f "auto_post\.py" >/dev/null 2>&1; then
            echo "[OK] Da bat AutoPost (PID: `$(pgrep -f 'auto_post\.py' | tr '\n' ' '))"
        else
            echo "[ERR] Khong bat duoc AutoPost. Xem log: `$LOG_DIR/autopost.log"
        fi
    fi
fi

echo "=== Log luu tai: `$LOG_DIR ==="
"@

# Chuan hoa CRLF -> LF truoc khi gui sang Linux bash
$RemoteScriptLF = $RemoteScript -replace "`r`n", "`n"

Write-Host "Dang ket noi toi $Target ..." -ForegroundColor Cyan
$RemoteScriptLF | ssh -i $Key -o StrictHostKeyChecking=accept-new $Target "bash -s"

if ($Tunnel) {
    Write-Host "`nDang mo SSH tunnel http://127.0.0.1:8090/ (nhan Ctrl+C de dong)..." -ForegroundColor Green
    ssh -i $Key -N -L 8090:127.0.0.1:8090 $Target
}
