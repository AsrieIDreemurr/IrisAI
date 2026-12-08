# IrisAI

[中文](README.md) | English

An all-in-one local AI workspace for Windows: chat and an agent, translation, OCR, image and video generation, and a knowledge base. All models run on your own computer; apart from web search, nothing is sent out. The interface is in Chinese or English, switchable in Settings.

![Chat: the agent builds a page, then checks it with screenshots and scripted drags until all four acceptance criteria pass; the file it wrote is open on the right](docs/images/chat-en.png)

## Features

**Chat and agent.** The agent reads and writes files in a sandbox folder, runs Python and page scripts, and searches the web. For tasks that produce files, it first sets acceptance criteria, verifies each one with code and screenshots when done, and then a reviewer who can't see the chat checks the evidence again. Writing or deleting outside the sandbox asks you first. You can paste or drop images into the input box to send them with your message.

**Images and video.** Images are generated with ComfyUI: NoobAI and Anima for anime styles, Qwen-Image 2.1 or H3 Image (about 4 MP, stronger at posters and complex layouts; it first expands your description into a detailed English caption) for realistic pictures or pictures that need text in them. You can also edit an image with one sentence and upscale 2× or 4×. Video uses MiniMax H3, with sound; you can add up to 9 images as the first frame, the last frame, or just references (character, scene, style) that you mention as <Picture 1>, <Picture 2>; a 5-second 832×576 clip takes about 105 s on a 12 GB GPU. Multiple shots are supported: one shot per line, starting with [shot1], [shot2]; the description is first rewritten into H3's English format following the official guide. You can add your own LoRAs by dragging them into the LoRA panel.

**External API.** Other programs on this machine (chat bots, scripts) can call the chat models in OpenAI format at `http://127.0.0.1:8088/v1`. Create a key per program under Settings → External API; each key can be limited to certain models, have default parameters, and be opened to the LAN separately. Control thinking length with `reasoning_effort` (none / low / medium / high).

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
| RAM | 32 GB or more |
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
- The GPU holds one model at a time and switches automatically between features; idle models unload after 15 minutes.
- The chat API is OpenAI-compatible: `http://127.0.0.1:8080/v1`, with the header `Authorization: Bearer <password>`.

## Changing models

All models are listed in `config\models.yaml` (copied from `config\models.example.yaml` on first install): each model's files, parameters, purpose and download source, and which model each feature uses. Restart the service after editing; the scheduler config is regenerated from it. Every field is explained in the file.

Models you download yourself need no file editing: put a chat model (GGUF) in the `models` folder and click Add under Settings → Models → Add a model; put SDXL checkpoints for images (Illustrious, Pony, etc.) in ComfyUI's `checkpoints` folder and they appear in the Media model list.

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

The code is MIT-licensed. The bundled marked and DOMPurify keep their own licenses. Each model has its own license; check the model page before downloading. Qwen-Image 2.1 is non-commercial only; the H3 Image community license doesn't grant use in the US, EU, UK or South Korea.
