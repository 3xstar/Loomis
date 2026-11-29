import sys
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

FROZEN = getattr(sys, "frozen", False)
ASSET_ROOT = Path(sys._MEIPASS) if FROZEN else Path(__file__).resolve().parents[1]
ROOT = Path(sys.executable).resolve().parent if FROZEN else ASSET_ROOT


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    github_client_id: str = "Ov23li2WyGYFcsKt5kb0"
    loomis_relay_url: str = ""
    relay_secret: str = ""
    bot_token: str = ""
    loomis_worker_token: str = ""
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    database_url: str = "sqlite+aiosqlite:///./loomis.db"
    whisper_model: str = "base"
    secret_key: str = ""
    brevo_api_key: str = ""
    email_sender: str = "loomis.auth@gmail.com"
    email_sender_name: str = "Loomis"
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""


settings = Settings()
