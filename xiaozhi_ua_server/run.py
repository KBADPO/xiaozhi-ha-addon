import json
import os
import runpy
import shutil
from pathlib import Path

OPTIONS_PATH = Path("/data/options.json")
DATA_DIR = Path("/data")
DATA_DIR.mkdir(parents=True, exist_ok=True)

if OPTIONS_PATH.exists():
    opts = json.loads(OPTIONS_PATH.read_text(encoding="utf-8"))
    if opts.get("gemini_api_key"):
        os.environ["GEMINI_API_KEY"] = opts["gemini_api_key"]
    if opts.get("groq_api_key"):
        os.environ["GROQ_API_KEY"] = opts["groq_api_key"]
    if opts.get("openai_api_key"):
        os.environ["OPENAI_API_KEY"] = opts["openai_api_key"]
    if opts.get("tts_voice"):
        os.environ["XIAOZHI_VOICE"] = opts["tts_voice"]
    if opts.get("host_ip"):
        os.environ["XIAOZHI_HOST_IP"] = opts["host_ip"]
    if opts.get("port"):
        os.environ["XIAOZHI_PORT"] = str(opts["port"])

os.environ["XIAOZHI_DATA_DIR"] = "/data"
if OPTIONS_PATH.exists() and opts.get("system_prompt", "").strip():
    custom_prompt = DATA_DIR / "custom_prompt.txt"
    custom_prompt.write_text(opts["system_prompt"].strip(), encoding="utf-8")
    os.environ["XIAOZHI_PROMPT_FILE"] = str(custom_prompt)
else:
    os.environ["XIAOZHI_PROMPT_FILE"] = "/app/system_prompt.txt"

default_settings = Path("/app/device_settings.json")
target_settings = DATA_DIR / "device_settings.json"
if default_settings.exists() and not target_settings.exists():
    shutil.copy2(default_settings, target_settings)

runpy.run_path("/app/local_test_server.py", run_name="__main__")
