"""Settings for the apply agent, as APPLY_* environment variables (also read from src/apply/.env).
Risky behaviour defaults off: approval is required, nothing auto-submits, the LLM is optional."""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
ENV_FILE = HERE / ".env"


def _load_env_file():
    if not ENV_FILE.exists():
        return
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env_file()


def env(name, default):
    raw = os.environ.get(name)
    if raw is None:
        return default
    if isinstance(default, bool):
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(default, int):
        return int(raw)
    if isinstance(default, float):
        return float(raw)
    if isinstance(default, (list, tuple)):
        return [x.strip() for x in raw.split(",") if x.strip()]
    return raw


DATA_DIR = Path(env("APPLY_DATA_DIR", str(HERE / "data")))
DB_PATH = DATA_DIR / "apply.db"
RUNS_DIR = DATA_DIR / "runs"                       # screenshots + review packets per application
FACTS_FILE = Path(env("APPLY_FACTS", str(ROOT / "config" / "private" / "facts.json")))
FACTS_EXAMPLE = ROOT / "config" / "facts.example.json"
COMPANIES_CSV = Path(env("APPLY_COMPANIES_CSV", str(ROOT / "config" / "companies.csv")))
LOG_FILE = DATA_DIR / "apply.log"

# Discovery / triage
TITLE_INCLUDE = env("APPLY_TITLE_INCLUDE", ["software engineer", "backend", "sde", "developer", "platform engineer",
                                            "full stack", "fullstack", "member of technical staff", "ml engineer"])
TITLE_EXCLUDE = env("APPLY_TITLE_EXCLUDE", ["senior staff", "principal", "director", "manager", "head of", "intern",
                                            "vp", "lead", "architect", "sales", "recruit", "android", "ios"])
LOCATIONS = env("APPLY_LOCATIONS", ["india", "bengaluru", "bangalore", "remote", "hyderabad", "pune", "chennai"])
MAX_POSTING_AGE_DAYS = env("APPLY_MAX_POSTING_AGE_DAYS", 30)
HTTP_TIMEOUT = env("APPLY_HTTP_TIMEOUT", 20)

# Caps
DAILY_CAP = env("APPLY_DAILY_CAP", 15)
PER_COMPANY_30D = env("APPLY_PER_COMPANY_30D", 2)

# Safety
REQUIRE_APPROVAL = env("APPLY_REQUIRE_APPROVAL", True)
AUTO_SUBMIT_ATS = env("APPLY_AUTO_SUBMIT_ATS", [])   # e.g. greenhouse,lever once trusted; empty = never
MAX_STEPS = env("APPLY_MAX_STEPS", 80)
MAX_SECONDS = env("APPLY_MAX_SECONDS", 600)
STUCK_STEPS = env("APPLY_STUCK_STEPS", 3)
FIELD_ATTEMPTS = env("APPLY_FIELD_ATTEMPTS", 2)
COMPOSE_MAX_CHARS = env("APPLY_COMPOSE_MAX_CHARS", 1200)

# Browser
HEADED = env("APPLY_HEADED", False)
BROWSER_CHANNEL = env("APPLY_BROWSER_CHANNEL", "")       # "chrome" = system Google Chrome (the Razer); "" = Playwright Chromium
CHROME_PROFILE = Path(env("APPLY_CHROME_PROFILE", str(Path.home() / ".apply_agent_chrome")))
ACTION_DELAY_MS = env("APPLY_ACTION_DELAY_MS", 250)

# LLM: ollama (default, on the Razer) | none | anthropic
LLM = env("APPLY_LLM", "ollama")           # unreachable model = every unplaced field goes to the user
OLLAMA_URL = env("APPLY_OLLAMA_URL", "http://localhost:11434")
OLLAMA_MODEL = env("APPLY_OLLAMA_MODEL", "qwen2.5:7b")
OLLAMA_VISION = env("APPLY_OLLAMA_VISION", False)   # send screenshots only to a model that reads images
ANTHROPIC_MODEL = env("APPLY_ANTHROPIC_MODEL", "claude-sonnet-5-5")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
LLM_TIMEOUT = env("APPLY_LLM_TIMEOUT", 60)

# Mailbox (the agent's dedicated Gmail; app password lives in .env only)
IMAP_HOST = env("APPLY_IMAP_HOST", "imap.gmail.com")
IMAP_USER = env("APPLY_IMAP_USER", "")
IMAP_PASSWORD = os.environ.get("APPLY_IMAP_PASSWORD", "")


def log(*parts):
    """Logs go to stderr and the log file; stdout is reserved for the one JSON result."""
    msg = " ".join(str(p) for p in parts)
    print(msg, file=sys.stderr)
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(msg + "\n")
    except OSError:
        pass
