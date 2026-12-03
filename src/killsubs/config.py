"""Configuration loaded from environment / .env. Secrets never get logged."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


class ConfigError(Exception):
    pass


def _env(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    return v.strip() if v and v.strip() else default


@dataclass
class Config:
    data_dir: Path
    telegram_token: str | None
    owner_id: int | None
    master_key: str | None
    anthropic_model: str = "claude-opus-5-5"
    anthropic_effort: str = "low"
    google_client_file: Path | None = None
    gmail_categories: list[str] = field(default_factory=lambda: ["primary", "updates"])
    default_window: str = "7d"
    extract_batch_size: int = 15

    @property
    def db_path(self) -> Path:
        return self.data_dir / "killsubs.db"

    @property
    def inbox_dir(self) -> Path:
        return self.data_dir / "inbox"

    def require(self, *names: str) -> None:
        missing = [n for n in names if not getattr(self, n)]
        if missing:
            raise ConfigError(
                "Missing configuration: " + ", ".join(missing) + ". Run `killsubs init` or edit your .env."
            )


def load_config(env_file: str | os.PathLike | None = None) -> Config:
    if env_file:
        load_dotenv(env_file, override=False)
    else:
        load_dotenv(override=False)
    data_dir = Path(_env("KILLSUBS_DATA_DIR", "./data")).expanduser().resolve()
    owner = _env("TELEGRAM_OWNER_ID")
    if owner is not None and not owner.lstrip("-").isdigit():
        raise ConfigError("TELEGRAM_OWNER_ID must be your numeric Telegram user id")
    cats = [c.strip().lower() for c in (_env("GMAIL_CATEGORIES", "primary,updates") or "").split(",") if c.strip()]
    allowed = {"primary", "updates", "promotions", "social", "forums"}
    bad = set(cats) - allowed
    if bad:
        raise ConfigError(f"GMAIL_CATEGORIES has unknown values: {bad}")
    gfile = _env("GOOGLE_CLIENT_SECRET_FILE")
    return Config(
        data_dir=data_dir,
        telegram_token=_env("TELEGRAM_BOT_TOKEN"),
        owner_id=int(owner) if owner else None,
        master_key=_env("KILLSUBS_MASTER_KEY"),
        anthropic_model=_env("KILLSUBS_MODEL", "claude-opus-5-5"),
        anthropic_effort=_env("KILLSUBS_EFFORT", "low"),
        google_client_file=Path(gfile).expanduser().resolve() if gfile else None,
        gmail_categories=cats,
        default_window=_env("KILLSUBS_DEFAULT_WINDOW", "7d"),
        extract_batch_size=int(_env("KILLSUBS_BATCH_SIZE", "15")),
    )


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
