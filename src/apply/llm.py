"""Optional LLM behind the planner. It only ever answers multiple-choice style questions in JSON (which fact key,
which option, which button); guard.py checks the answer like any other input. Providers: none | ollama |
anthropic | scripted (trials). Any failure returns None, and the caller falls back to asking the user."""
import base64
import json
import re
import urllib.request

import config


class LLM:
    name = "none"

    def ask_json(self, system, user, image_png=None):
        return None


class Ollama(LLM):
    name = "ollama"

    def ask_json(self, system, user, image_png=None):
        msg = {"role": "user", "content": user}
        if image_png and config.OLLAMA_VISION:
            msg["images"] = [base64.b64encode(image_png).decode()]
        body = json.dumps({"model": config.OLLAMA_MODEL, "stream": False, "format": "json",
                           "options": {"temperature": 0},
                           "messages": [{"role": "system", "content": system}, msg]}).encode()
        req = urllib.request.Request(f"{config.OLLAMA_URL}/api/chat", data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=config.LLM_TIMEOUT) as r:
                return _parse(json.load(r)["message"]["content"])
        except Exception as e:  # noqa: BLE001 — any failure means "ask the user"
            config.log(f"llm(ollama) failed: {e}")
            return None


class Anthropic(LLM):
    name = "anthropic"

    def ask_json(self, system, user, image_png=None):
        if not config.ANTHROPIC_API_KEY:
            return None
        content = []
        if image_png:
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                        "data": base64.b64encode(image_png).decode()}})
        content.append({"type": "text", "text": user + "\n\nReply with one JSON object only."})
        body = json.dumps({"model": config.ANTHROPIC_MODEL, "max_tokens": 800, "system": system,
                           "messages": [{"role": "user", "content": content}]}).encode()
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, headers={
            "content-type": "application/json", "x-api-key": config.ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01"})
        try:
            with urllib.request.urlopen(req, timeout=config.LLM_TIMEOUT) as r:
                data = json.load(r)
            return _parse("".join(b.get("text", "") for b in data.get("content", [])))
        except Exception as e:  # noqa: BLE001
            config.log(f"llm(anthropic) failed: {e}")
            return None


class Scripted(LLM):
    """Deterministic stand-in for trials: answers from a dict keyed by a substring of the prompt."""
    name = "scripted"

    def __init__(self, script):
        self.script = script
        self.calls = []

    def ask_json(self, system, user, image_png=None):
        self.calls.append(user[:200])
        for needle, reply in self.script.items():
            if needle.lower() in user.lower():
                return reply
        return None


def _parse(text):
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        out = json.loads(m.group(0))
        return out if isinstance(out, dict) else None
    except json.JSONDecodeError:
        return None


def get(name=None):
    name = (name or config.LLM).lower()
    return {"ollama": Ollama, "anthropic": Anthropic}.get(name, LLM)()
