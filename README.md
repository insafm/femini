# Femini: Free & Unlimited AI API (Gemini & DeepSeek)

> [!IMPORTANT]
> **Educational & Personal Use Disclaimer**: This project is designed as an educational tool for exploring browser automation. Please note that automating web interfaces may technically bypass standard usage patterns and could conflict with a service provider's Terms of Service. We recommend using this software responsibly and for personal learning only, as the author assumes no responsibility for any account-related consequences or legal issues.

Femini provides a production-ready, high-performance REST API that automates both **Gemini** (gemini.google.com) and **DeepSeek** (chat.deepseek.com) via Playwright-based browser automation. It bypasses restrictive API quotas and costs by automating the web UIs, giving you a truly **free and unlimited** way to integrate state-of-the-art AI into your applications.

## 🌟 Why Femini?

- **Unlimited Access**: No more API credits or quota limits. If you can type it in the UI, Femini can automate it.
- **Dual Model Support**: Support for both Google's Gemini and DeepSeek (including DeepThink and Search features).
- **High-Speed Automation**: Built on modern Playwright (async/await) for lightning-fast prompts and generation.
- **Multi-Account Scaling**: Support for multiple accounts with automatic load balancing.
- **Developer First**: Clean REST API with real-time SSE streaming and comprehensive curl examples.
- **Privacy Focused**: All data and cookies are stored locally in your project root.

## 🔑 Key Features

### 💎 Gemini Automation
- **Image Intelligence**: Supports image generation, reference images, and multi-modal prompts.
- **Watermark Removal**: Automatically cleans watermarks from generated images for professional use.

### 🐋 DeepSeek Automation
- **DeepThink Control**: Toggle DeepThink reasoning models on or off per request.
- **Web Search**: Dynamically enable or disable web search per prompt.
- **Thread Continuity**: Use `chat_id` to continue conversations in specific existing threads.

### ⚙️ Universal Capabilities
- **Unified API**: A single, consistent REST endpoint for both Gemini and DeepSeek. Switch models instantly via the `service` parameter.
- **Adaptive Parsing**: Intelligent Markdown-to-Text conversion and auto-repairing JSON parser.

### 🏗️ Architecture & Scale
- **Multi-Account Load Balancing**: Spread requests across unlimited Google accounts (Random, Round-Robin, Least-Busy).
- **Native Concurrency**: Async queue system processes multiple tasks in parallel. Can run Gemini and DeepSeek workers concurrently on the same accounts.
- **FastAPI Core**: Modern REST API with Server-Sent Events (SSE) for real-time progress.
- **Persistence**: SQLite database tracks every request, response, and processing time.

### 🛠️ Control & Flexibility
- **Conditional Downloads**: Opt-in file saving for both text and images with full granularity.
- **Smart Pathing**: Custom `save_dir` and `filename_suffix` support for all responses.
- **Project-Root Centric**: Zero-config path resolution ensures all data stays inside your project.
- **Docker Ready**: Production-hardened containers with non-root security and health checks.

## 📂 Project Structure

- `femini-api/`: FastAPI server for RESTful access.
- `femini-playwright/`: Core automation engine and queue manager.
- `run_local.sh`: Helper script for running the system locally without Docker.
- `docker-compose.yml`: Ready-to-use container orchestration.

**Runtime Directories (Created automatically):**
- `data/`: SQLite database storage.
- `downloads/`: Saved generated images and text responses.
- `logs/`: Application logs.
- `cookies/`: Persisted Playwright browser state.
- `user_data/`: Chrome user data directory.

## 🚀 Quick Start

### 1. Prerequisites
- Python 3.11+
- [Optional] Docker & Docker Compose
- One or more Google accounts with Gemini or DeepSeek access

### 2. Configuration
Copy the template and add your credentials:

```bash
cp .env.example .env
```

Edit `.env` and set your credentials. You can provide credentials for either Gemini or DeepSeek (or both).

Example environment variable (single-line JSON string):

```env
# Google Credentials:
# This applies to both Gemini and DeepSeek as both use Google Sign-in.
GOOGLE_CREDENTIALS='[
  {"email":"you@example.com","password":"P@ssw0rd","key":"account1"}
]'

# Select which model to run workers for (comma-separated):
AI_SERVICE="gemini,deepseek"
```

Notes:
- The env var name used by the Playwright engine is `GOOGLE_CREDENTIALS`.
- Setting `AI_SERVICE="gemini,deepseek"` will spawn two separate Playwright workers per account (one for each service), allowing simultaneous usage of both models.
- Keep credentials secure and do not commit `.env` to source control.

### 3. Run with Script (Local)
```bash
chmod +x run_local.sh
./run_local.sh
```

### 4. Run with Docker
```bash
docker-compose up --build
```

## 🎯 Basic Usage

Submit a request via the API:
```bash
curl -X POST http://localhost:12000/api/v1/submit \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "What is quantum computing?",
    "service": "deepseek",
    "deepthink": true,
    "search": false,
    "download": true,
    "filename_suffix": "_quantum"
  }'
```

For more comprehensive examples, including Python and JavaScript clients, see [API_CURL_EXAMPLES.md](femini-api/API_CURL_EXAMPLES.md) and the [API Details](femini-api/README.md).

## 📄 Documentation

- [Femini API Details](femini-api/README.md)
- [Femini Playwright Library](femini-playwright/README.md)
- [API Examples](femini-api/API_CURL_EXAMPLES.md)

## 📜 License

This project is for **educational and personal use only**. Commercial use is strictly prohibited. See the [LICENSE](LICENSE) file for the full terms and conditions.
