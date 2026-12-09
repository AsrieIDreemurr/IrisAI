# IrisAI

[中文](README.md) | English

An all-in-one local AI workspace for Windows: chat and an agent, translation, OCR, image and video generation, and a knowledge base. All models run on your own computer; apart from web search, nothing is sent out. The interface is in Chinese or English, switchable in Settings.

![Chat: the agent builds a page, then checks it with screenshots and scripted drags until all four acceptance criteria pass; the file it wrote is open on the right](docs/images/chat-en.png)

## Features

**Chat and agent.** The agent reads and writes files in a sandbox folder, runs Python and page scripts, and searches the web. For tasks that produce files, it first sets acceptance criteria and verifies each one with code and screenshots; the server checks exit codes, page errors and syntax problems first, then a reviewer who cannot see the chat checks the evidence again. Writing or deleting outside the sandbox asks you first. Thinking has four levels (off / short / auto / long), and hitting the cap carries the existing reasoning into a direct answer. You can paste or drop images into the input box. The default model supports a 256K context and vision, and each model's context size is shown in the model selectors.

**Images and video.** Images are generated with ComfyUI: NoobAI (auto-detecting V-pred `ztsnr` with `RescaleCFG`) and Anima for anime styles, Qwen-Image 2.1 or H3 Image (about 4 MP; it first expands your description into a detailed English caption) for realistic pictures or text in images, with optional 1.5× Hires.fix, Style Reference (NoobAI IP-Adapter / H3 Image for lighting and material transfer), and a folder-organized gallery. You can edit an image with one sentence and upscale 2× or 4×. Video uses MiniMax H3 (accelerated losslessly via `comfy kitchen attention`), with sound, and takes up to 9 images as first frame, last frame or references (referenced as `<Picture 1>`, `<Picture 2>`); a 5-second 832×576 clip takes about 59 s with the turbo LoRA or 150 s at 20 steps on a 12 GB GPU. Multiple shots are supported (one shot per line starting with `[shot1]`, `[shot2]`). A Video Director sidebar lets you pick a model to refine shot scripts and duration over multiple turns and restore earlier revisions. Drag LoRAs into the panel to add them; each LoRA and model stores its own default strength, steps, CFG and shift.

**External API.** Other local programs (chat frontends, games, scripts) can call chat, image and video endpoints in OpenAI format at `http://127.0.0.1:8088/v1` (`/v1/chat/completions`, `/v1/images/generations`, `/v1/images/edits`, `/v1/videos`). Create a key per program under Settings → External API to toggle chat/image/video access, restrict models, set defaults, or allow LAN access; a master switch pauses all external calls at once. Control thinking length with `think_mode` or `reasoning_effort` (none / low / medium / high); streaming stops early if output falls into repeated lines.

**Call logs.** The Logs page in the activity bar records every model call (chat, agent, video director, prompt expansion, external API) with inputs, reasoning, output, timing, token counts, cache hit rate and generation speed; it supports 7-day date browsing, filtering by source/model/status/keyword, summary stats, pagination, per-block copy, Markdown/raw toggle, search highlighting, JSON/JSONL export and a resizable split view.

![Media: images](docs/images/image-en.png)

![Media: videos; hover to preview, click to play on the right](docs/images/video-en.png)

**Translation.** Paste text, or translate txt, srt, ass, docx and epub files; the translation is saved as a new file. Japanese uses Sakura, other languages Hy-MT2. Glossaries are supported.

**OCR.** Paste a screenshot or drop an image to recognize text, tables and formulas, then translate the result or ask about the image.

**Knowledge base.** Put files in the `knowledge` folder and the agent searches them on its own. Norms (writing rules, design rules) can be attached to a chat. The system prompt lives here too and can be edited directly.

![Knowledge base](docs/images/kb-en.png)

**Home page and desktop app.** The home page has a small model resident in memory for quick questions; the desktop app is its own window and minimizes to the tray.

![Home page](docs/images/portal-en.png)

## Requirements

| Item | Requirement |
|---|---|
| System | Windows 10 or 11 |
| GPU | NVIDIA, 12 GB VRAM (the default models are chosen for this; with less, pick smaller models in `config\models.yaml`) |
| RAM | 32 GB or more (default Qwen4 needs about 20.5 GB free RAM; the launcher unloads the resident 9B model first if memory is tight, or you can switch to the commented Qwen3.6 entry) |
| Disk | About 42 GB for the basic set, about 165 GB for everything |
| Python | 3.11 or later (the installer offers to install 3.12 with winget) |

## Install

1. Download or clone this repository.
2. Double-click `安装.bat` (install). It creates the Python environment, generates a sign-in password, lists the models by feature, and lets you pick what to download. Missing llama.cpp, llama-swap, Seppia and ComfyUI are downloaded too. The installer's messages are in Chinese for now.
3. When it's done, double-click IrisAI on the desktop (the installer asks whether to add the shortcut), or open `http://127.0.0.1:8088` in a browser. The password is in `config\api_key.txt`. To switch the interface to English: Settings → Appearance → Language.

Downloads can be interrupted; run `安装.bat` again to resume. To add features later, tick them under Settings → Models → Download.

| Group | Contents | Size |
|---|---|---|
| Basic (required) | Chat and agent (Qwen4 35B-A3B via Seppia 256K + DFlash2 + vision), fast model (Qwen3.5 9B), knowledge embeddings and reranker | 40 GB |
| Translate | Sakura 14B, Hy-MT2 7B | 16 GB |
| OCR | PaddleOCR-VL 1.6 | 2 GB |
| Images | NoobAI-XL, Anima 2.9B, RealESRGAN | 12 GB |
| Image editing | Qwen-Image 2.1 (editing, also used for realistic images and images with text) | 17 GB |
| Video | MiniMax H3, turbo LoRA | 44 GB |
| FastH3 | Another video model with bigger motion | 22 GB |
| H3 Image | MiniMax H3 Image (shares the text encoder with video) | 22 GB, plus the shared 16 GB |

![Model table and downloads in Settings](docs/images/models-en.png)

## Use

- If the service isn't running, the desktop app starts it; the installer can also set it to start with Windows.
- LAN access: set `host` in `config\hub.json` to `0.0.0.0`, restart the service, and open `http://<this computer's IP>:8088`.
- The GPU holds one model at a time and switches automatically between features; idle models unload after 15 minutes. Qwen4 enables NVMe KV cache parking (`data\seppia_kv_disk`, 8 GB cap) by default so switching between long chats reuses cache.
- You can run `hub\.venv\Scripts\python.exe scripts\build_suffix_corpus.py` to build a local suffix corpus (`data\seppia_suffix.bin`) from your code and docs for faster code and structured output.
- Direct scheduler OpenAI endpoint: `http://127.0.0.1:8080/v1` with `Authorization: Bearer <password>` (use `8088/v1` above for per-client keys and image/video endpoints).

## Changing models

All models are listed in `config\models.yaml` (copied from `config\models.example.yaml` on first install): each model's files, parameters, purpose and download source, and which model each feature uses. After editing, click Restart service under Settings → Models to apply; the scheduler config is regenerated from it. Every field is explained in the file.

Models you download yourself need no file editing: put a chat model (GGUF) in the `models` folder, click Add under Settings → Models → Add a model, and toggle its chat menu visibility directly in the list; put SDXL checkpoints for images (Illustrious, Pony, etc.) in ComfyUI's `checkpoints` folder and they appear in the Media model list.

## Themes

Settings lets you change the language (Chinese, English), light or dark mode, accent color, corner radius and font size. In English, the agent also replies in English by default. To make your own theme, see [themes/README.md](themes/README.md).

## Folders

| Location | Contents |
|---|---|
| `hub\` | Web service (Python) and web pages |
| `scripts\` | Install, download, startup, desktop app |
| `config\` | Example configs; your own config and password also live here and are not uploaded |
| `sandbox\` | The agent's working folder; generated images, videos and translations go here |
| `knowledge\` | Knowledge base, norms, personas, system prompt |

## License

The code is MIT-licensed. The bundled marked and DOMPurify keep their own licenses. Downloaded runtimes and models have their own licenses; check each repository before use. Seppia uses BUSL-1.1 (free for personal and non-competing use); Qwen-Image 2.1 is non-commercial only; the H3 Image community license doesn't grant use in the US, EU, UK or South Korea.
