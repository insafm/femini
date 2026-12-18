#!/bin/bash

# Activate virtual environment
if [ -d "venv" ]; then
    source venv/bin/activate
else
    echo "Virtual environment 'venv' not found. Please create it first."
    exit 1
fi

# Set project root
PROJECT_ROOT=$(pwd)

# Load environment variables from root .env file
if [ -f "$PROJECT_ROOT/.env" ]; then
    echo "Loading environment from .env file..."
    echo "Loading environment from .env file..."
    set -a
    source "$PROJECT_ROOT/.env"
    set +a
else
    echo "Warning: .env file not found at $PROJECT_ROOT/.env"
    exit 1
fi

# Update paths to use local directories (not container paths)
export USER_DATA_BASE_DIR=$PROJECT_ROOT/user_data
export COOKIES_BASE_DIR=$PROJECT_ROOT/cookies
export DOWNLOAD_DIR=$PROJECT_ROOT/downloads
export LOG_DIR=$PROJECT_ROOT/logs
export DEEPSEEK_DOM_DIR=$PROJECT_ROOT/deepseek_dom
export DATABASE_PATH=$PROJECT_ROOT/data/femini_api.db
export HEADLESS=False
ENABLE_CLOUDFLARED=False

# Parse command line arguments
while getopts "hc" opt; do
  case $opt in
    h)
      export HEADLESS=True
      echo "Headless mode enabled."
      ;;
    c)
      ENABLE_CLOUDFLARED=True
      echo "Cloudflared tunnel enabled."
      ;;
    \?)
      echo "Invalid option: -$OPTARG" >&2
      exit 1
      ;;
  esac
done
# Add to PYTHONPATH for local development
export PYTHONPATH=$PYTHONPATH:$PROJECT_ROOT/femini-playwright/src:$PROJECT_ROOT/femini-api

# Create necessary directories
mkdir -p data
mkdir -p downloads
mkdir -p user_data
mkdir -p logs
mkdir -p cookies
mkdir -p deepseek_dom

echo "Starting Femini API Server locally..."
echo "Environment loaded from .env"
echo "HEADLESS: $HEADLESS"
echo "DB_PATH: $DB_PATH"
echo "Credentials loaded: ${#GOOGLE_CREDENTIALS} characters"

# Start cloudflared tunnel if -c was passed
CLOUDFLARED_PID=""
cleanup_cloudflared() {
    if [ -n "$CLOUDFLARED_PID" ] && kill -0 "$CLOUDFLARED_PID" 2>/dev/null; then
        echo "Stopping cloudflared tunnel (PID $CLOUDFLARED_PID)..."
        kill "$CLOUDFLARED_PID" 2>/dev/null || true
    fi
}
trap cleanup_cloudflared EXIT INT TERM

if [ "$ENABLE_CLOUDFLARED" = "True" ]; then
    if ! command -v cloudflared >/dev/null 2>&1; then
        echo "Error: cloudflared is not installed. Run ./setup_cloudflared.sh first."
        exit 1
    fi
    if [ -n "${CLOUDFLARED_TOKEN:-}" ]; then
        echo "Starting cloudflared tunnel (femini / 2736bd4f-a97c-4397-852e-a698c198233d) with token..."
        cloudflared tunnel run --token "$CLOUDFLARED_TOKEN" &
    else
        TUNNEL_NAME="${CLOUDFLARED_TUNNEL:-femini}"
        echo "Starting cloudflared tunnel ($TUNNEL_NAME)..."
        cloudflared tunnel run "$TUNNEL_NAME" &
    fi
    CLOUDFLARED_PID=$!
fi

# Run the server
cd femini-api
python3 -m src.api_server
