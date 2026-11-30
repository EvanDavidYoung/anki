from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import AliasChoices, Field

from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

_PROJECT_ROOT = Path(__file__).parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_PROJECT_ROOT / ".env"),
        extra="ignore",
    )

    llm_base_url: str
    llm_api_key: str
    llm_model: str
    # Quiz writing is far more error-prone than vocab extraction (it has to
    # invent distractors that are wrong but plausible), so it can point at a
    # different, stronger model - possibly on a different provider entirely.
    # Each of these falls back to its llm_* counterpart when left empty.
    llm_quiz_base_url: str = ""
    # Also accepts OPEN_ROUTER_API_KEY, which is what an OpenRouter key is
    # naturally called in .env.
    llm_quiz_api_key: str = Field(
        default="",
        validation_alias=AliasChoices(
            "llm_quiz_api_key", "open_router_api_key", "openrouter_api_key"
        ),
    )
    llm_quiz_model: str = ""
    default_deck: str
    input_dir: Path = _PROJECT_ROOT / "input"
    output_dir: Path = _PROJECT_ROOT / "output"

    # --- Ingestion pipeline (chat logs / podcasts) ---
    chatlog_dir: Path = _PROJECT_ROOT / "input" / "chatlogs"
    # Intermediate message store: parsed chat messages persist here (typed,
    # deduped) before being batched into LLM requests. Doubles as the future
    # web-app backend.
    message_db: Path = _PROJECT_ROOT / "input" / "messages.db"
    # How many text messages to pack into a single card-generation request.
    message_batch_size: int = 25
    # Deck names. These are placeholder fallbacks -- set the real ones in
    # config.toml or .env rather than editing them here.
    staging_deck: str = "Staging"
    target_deck: str = "Chinese"
    cloze_deck: str = "Chinese"  # post-MVP; defaults to target_deck
    hsk_deck: str = "Chinese::HSK"
    study_decks: list[str] = ["Chinese"]
    vision_model: str = ""  # post-MVP; vision-capable model id for image OCR

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            TomlConfigSettingsSource(settings_cls, toml_file=str(_PROJECT_ROOT / "config.toml")),
            file_secret_settings,
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


class TTSSettings(BaseSettings):
    """Text-to-speech settings. Every field is optional, so TTS works from
    standalone scripts without the LLM settings that `Settings` requires.

    The OpenRouter key itself is not a setting: it is read only from the
    OPENROUTER_TTS_KEY environment variable, so it never lands in config.toml.
    """

    model_config = SettingsConfigDict(
        env_file=str(_PROJECT_ROOT / ".env"),
        extra="ignore",
    )

    # "auto": OpenRouter when OPENROUTER_TTS_KEY is set, else edge-tts.
    # "edge": always edge-tts. "openrouter": same as auto (falls back per clip).
    tts_provider: str = "auto"
    tts_openrouter_model: str = "fish-audio/s2.1-pro-free:free"
    # Empty sends no voice field; the default model picks its own.
    tts_openrouter_voice: str = ""
    # Cap on simultaneous OpenRouter requests; excess clips wait their turn.
    tts_openrouter_concurrency: int = Field(default=4, ge=1)
    tts_openrouter_timeout: float = 30.0

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            TomlConfigSettingsSource(settings_cls, toml_file=str(_PROJECT_ROOT / "config.toml")),
            file_secret_settings,
        )


def get_tts_settings() -> TTSSettings:
    """Read fresh each call: cheap, and lets env changes take effect immediately."""
    return TTSSettings()
