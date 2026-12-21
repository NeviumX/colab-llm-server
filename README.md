# colab-llm-server

[日本語](README_JP.md)

Run any GGUF LLM on a Google Colab GPU runtime ([llama.cpp](https://github.com/ggml-org/llama.cpp) `llama-server`) and use it from Windows as a local **OpenAI-compatible API** and **Chat WebUI**.

Because it uses [Colab CLI](https://github.com/googlecolab/google-colab-cli) inside WSL together with SSH local port forwarding, your API endpoint is never exposed to the public internet. Built-in **Router mode** lets you switch models on the fly from your API client or WebUI without restarting the server, similar to LM Studio.

## Requirements

- Windows 10 or 11 with WSL2 Ubuntu
- A paid Google Colab plan with GPU access
- A Google account

## Setup

1. Run `setup-wsl.bat` to install required packages and `google-colab-cli` in WSL.
2. Authenticate your Google account once in WSL:

```bash
colab usage
```

Default settings live in `config/config.env`. Create `config/config.local.env` in the same folder to override values without modifying tracked files:

```bash
# config/config.local.env
GPU=A100
CONTEXT=32768
KV_CACHE_K=q8_0
KV_CACHE_V=q8_0
```

Commonly used settings:

| Setting | Description | Default |
|---|---|---|
| `GPU` | Target GPU (`T4`, `L4`, `G4`, `H100`, `A100`) | `L4` |
| `RETRY_UNTIL_ASSIGNED` | Set to `1` to keep retrying indefinitely until a GPU runtime is allocated | `0` |
| `RETRY_INTERVAL_SEC` | Seconds to wait between GPU allocation retries | `30` |
| `USE_DRIVE` | Google Drive mode: `ask`, `1` (mount + API), `api` (API only), or `0` | `ask` |
| `SERVER_MODE` | `router` (dynamic multi-model switching) or `single` | `router` |
| `MODEL` | Model to preload on startup (empty = interactive menu or idle start) | empty |
| `CONTEXT` | Default context size (`-c`) | `16384` |
| `KV_CACHE_K` / `KV_CACHE_V` | KV cache quantization (`f16`, `q8_0`, `q4_0`, etc.) | `f16` |
| `OPEN_BROWSER` | Open the built-in WebUI in your browser when ready (`1` or `0`) | `1` |

## Commands

Every action is available as a `.bat` file for Windows and a `.sh` script for WSL.

| Action | Windows | WSL |
|---|---|---|
| Create runtime, start LLM server, and open tunnel | `start.bat` | `./up.sh` |
| Restart LLM server with updated settings/model | `restart.bat` | `./restart.sh` |
| Reconnect a closed SSH tunnel | `tunnel.bat` | `./tunnel.sh` |
| Stop and delete the Colab runtime (stops billing) | `stop.bat` | `./down.sh` |
| Download a GGUF model | `model-download.bat` | `./model-download.sh` |
| Authorize or revoke Google Drive API | `drive-auth.bat` | `./drive-auth.sh` / `./drive-auth.sh revoke` |
| Check runtime, GPU, loaded models, and tunnel | `status.bat` | `./status.sh` |
| Follow server logs | `logs.bat` | `./logs.sh` |
| Open a shell on the Colab VM | `ssh.bat` | `./ssh.sh` |

Local endpoints once started (with default `LOCAL_PORT=8080`):

- Chat WebUI: `http://localhost:8080`
- OpenAI-compatible API: `http://localhost:8080/v1`
- Anthropic-compatible API: `http://localhost:8080/v1/messages`

> [!IMPORTANT]
> Closing the `start.bat` window only disconnects the local SSH tunnel; the Colab runtime keeps running and consuming compute units. Always run `stop.bat` (`./down.sh`) when finished.

## Models & Router Mode

### Switching Models Dynamically (Router Mode)

In the default `SERVER_MODE=router`, `/v1/models` (and the built-in WebUI model selector) lists all models across:

1. Models already cached on the Colab VM's local SSD
2. `.gguf` files in `MyDrive/colab-llm-server/models/` on Google Drive (including subfolders, split GGUFs, and auto-paired `mmproj` files)
3. Models listed in `config/models.txt`, `config/models.local.txt`, and `config/presets.local.ini`

When your API client (Cline, Roo Code, Continue, Open WebUI, etc.) or the built-in WebUI selects a model that is not yet on the runtime SSD, the gateway automatically downloads it at high speed (via parallel Drive API Range requests, FUSE copy, or URL), unloads the previous model from VRAM (`MODELS_MAX=1`), and streams the response. Old cached files on the VM SSD are evicted automatically (LRU) if local disk space runs low, without deleting anything on Google Drive.

### Specifying a Model

Set `MODEL` in `config/config.local.env` or pass it as an argument to `./up.sh <model>` / `./restart.sh <model>`:

- **Google Drive filename:** `MODEL=Qwen3-32B-Q4_K_M.gguf` (`.gguf` extension optional)
- **Hugging Face repo + quant:** `MODEL=hf:unsloth/Qwen3-32B-GGUF:UD-Q4_K_XL`
- **Hugging Face file URL:** `MODEL=https://huggingface.co/owner/repo/blob/main/model.gguf`

For gated/private models, add `HF_TOKEN=hf_...` to `config/config.local.env`.

### Per-Model Parameter Overrides & External `mmproj`

Create `config/presets.local.ini` to override `llama-server` parameters (`ctx-size`, `cache-type-k/v`, `mmproj`, etc.) for specific models:

```ini
[Qwen3-32B-Q4_K_M]
ctx-size = 32768
cache-type-k = q8_0
cache-type-v = q8_0
```

If a community GGUF repository does not bundle an `mmproj` file, you can also attach an `mmproj` from the official repository (via `hf:owner/repo` or file URL) directly in `config/models.local.txt`

### Downloading Models

Run `model-download.bat` interactively or pass a URL / `hf:` spec. Add `--to-drive` to also persist the model on Google Drive:

```bash
./model-download.sh hf:bartowski/Qwen_Qwen3-14B-GGUF:Q4_K_M --to-drive
```

## Optional: Fast Drive API Setup

To transfer large GGUF files from Google Drive to the runtime SSD in parallel, you can authorize your own Google Cloud Desktop OAuth client (`drive.readonly`):

1. Create a project in [Google Cloud Console](https://console.cloud.google.com/) and enable **Google Drive API** (no billing account required).
2. Configure the OAuth consent screen as **External** and add your Google account as a test user.
3. Create an **OAuth client ID** of type **Desktop app**.
4. Save the downloaded JSON as `config/drive-oauth-client.json`.

On the next `start.bat` (or `drive-auth.bat`), your browser will open to authorize read-only Drive access.

- The refresh token stays exclusively on your PC at `.state/drive-token.json` (`0600`). Only short-lived (~1h) access tokens are sent to the Colab VM and refreshed every 40 minutes while connected.
- Set `USE_DRIVE=api` in `config/config.local.env` if you want to browse and fast-download Drive GGUFs via Drive API without running `colab drivemount` each session.
- Run `./drive-auth.sh revoke` (`drive-auth.bat revoke`) to revoke and delete the token.

## Notes

- **Single SSH connection limit:** Colab allows only one active `colab ssh` connection per runtime. Use `ssh.bat` (`./ssh.sh`), which multiplexes over the shared `ControlMaster`, rather than running `colab ssh` directly.
- **Binary caching:** On the first run for a given GPU architecture, `llama-server` is compiled natively (~2–3 minutes). When Google Drive is mounted, the compiled binary is cached under `MyDrive/colab-llm-server/cache/bin/` and restored in seconds on future runtimes.
- **Language:** Output defaults to Japanese in Japanese environments and English otherwise. Set `LLM_COLAB_LANG=ja` or `en` to force a language.
- **Custom WSL distro:** Set `LLM_COLAB_WSL_DISTRO` in Windows before running `.bat` files to target a non-default WSL distribution.
