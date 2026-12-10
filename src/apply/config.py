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
                                            "full stack", "fullstack", "member of technical staff", "ml engineer",
                                            "forward deployed engineer", "devops engineer", "cloud engineer",
                                            "data engineer", "machine learning engineer", "ai engineer",
                                            "software development engineer", "new grad", "graduate engineer"])
# Senior and level-3 titles are in (the user's choice, 2026-12-09); staff/principal/lead and level 4+ stay out.
TITLE_EXCLUDE = env("APPLY_TITLE_EXCLUDE", ["staff", "principal", "director", "manager", "head of", "intern", "vp",
                                            "lead", "architect", "sales", "recruit", "android", "ios", "advocate",
                                            "developer relations", "devrel", "brand",
                                            "iv", "l[5-9]", "(?:engineer|sde|developer) ?[4-9]"])
LOCATIONS = env("APPLY_LOCATIONS", ["india", "bengaluru", "bangalore", "remote", "hyderabad", "pune", "chennai"])
MAX_POSTING_AGE_DAYS = env("APPLY_MAX_POSTING_AGE_DAYS", 120)   # boards keep postings open for months
HTTP_TIMEOUT = env("APPLY_HTTP_TIMEOUT", 20)

# Caps
DAILY_CAP = env("APPLY_DAILY_CAP", 15)
PER_COMPANY_30D = env("APPLY_PER_COMPANY_30D", 2)

# Safety
REQUIRE_APPROVAL = env("APPLY_REQUIRE_APPROVAL", True)
AUTO_SUBMIT_ATS = env("APPLY_AUTO_SUBMIT_ATS", [])   # e.g. greenhouse,lever once trusted; empty = never
# Live mode: submit every application the agent filled, without waiting for approval (the user's choice,
# 2026-12-09). The guard still checks every typed value; CAPTCHAs and unanswered questions still stop that one job.
AUTO_SUBMIT = env("APPLY_AUTO_SUBMIT", False)
LIVE_HOURS = env("APPLY_LIVE_HOURS", 3.75)
LIVE_EXPLORE_SHARE = env("APPLY_LIVE_EXPLORE_SHARE", 0.35)   # at most this share of the window goes to exploring
MAX_STEPS = env("APPLY_MAX_STEPS", 80)
MAX_SECONDS = env("APPLY_MAX_SECONDS", 600)
STUCK_STEPS = env("APPLY_STUCK_STEPS", 3)
STUCK_SECONDS = env("APPLY_STUCK_SECONDS", 15)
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
# Exploring unknown career sites: a local vision model picks clicks from screenshots; Claude takes over when the
# local model has no answer or the page stops changing (needs ANTHROPIC_API_KEY; without it, the user is asked).
NAV_MODEL = env("APPLY_NAV_MODEL", "qwen2.5vl:7b")
OLLAMA_NUM_CTX = env("APPLY_OLLAMA_NUM_CTX", 16384)       # Ollama's default 4096 is too small for a screenshot + page
NAV_ESCALATE = env("APPLY_NAV_ESCALATE", True)
NAV_ESCALATE_AFTER = env("APPLY_NAV_ESCALATE_AFTER", 2)     # no-progress steps before Claude is asked
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
LLM_TIMEOUT = env("APPLY_LLM_TIMEOUT", 60)

# Mailbox (the agent's dedicated Gmail; app password lives in .env only)
# Accounts on career sites. Off by default: when on, the agent may create an account with the agent's Gmail and a
# password from the vault, and sign in with it. CAPTCHAs and phone/SMS checks always go to the user.
ALLOW_SIGNUP = env("APPLY_ALLOW_SIGNUP", False)
VAULT_FILE = DATA_DIR / "vault.bin"
VAULT_KEY_FILE = Path(env("APPLY_VAULT_KEY", str(DATA_DIR / "vault.key")))
CODE_WAIT_SECONDS = env("APPLY_CODE_WAIT_SECONDS", 180)   # how long to wait for an emailed code or link
CAREERS_CSV = ROOT / "config" / "careers_sites.csv"
SEARCH_TERMS = env("APPLY_SEARCH_TERMS", ["Software Engineer", "Backend Engineer", "Software Development Engineer",
                                          "Full Stack Engineer", "Java Developer"])
BRAVE_API_KEY = env("APPLY_BRAVE_API_KEY", "")            # optional: find careers sites not in careers_sites.csv
EXPLORE_MAX_JOBS = env("APPLY_EXPLORE_MAX_JOBS", 3)        # relevant openings to queue per company per run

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
