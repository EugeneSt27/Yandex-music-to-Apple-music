import json
from dataclasses import dataclass
from pathlib import Path

from music_transfer.errors import TransferError

PREFERENCE_KEYS = frozenset(
    {
        "playlist_thorough",
        "playlist_allow_alternates",
        "playlist_deep_search",
        "prefer_explicit",
        "prefer_deluxe",
    }
)


@dataclass(frozen=True)
class Settings:
    """Local paths and non-secret preferences. Auth secrets never come from files."""

    data_dir: Path = Path("data")
    apple_profile_dir: Path = Path("data/apple-browser-profile")
    playlist_thorough: bool = True
    playlist_allow_alternates: bool = True
    playlist_deep_search: bool = True
    prefer_explicit: bool = True
    prefer_deluxe: bool = True

    @classmethod
    def load(cls, data_dir: Path | None = None) -> "Settings":
        base_dir = data_dir or Path("data")
        profile_dir = base_dir / "apple-browser-profile"
        settings_path = base_dir / "settings.json"
        if not settings_path.exists():
            return cls(data_dir=base_dir, apple_profile_dir=profile_dir)
        try:
            raw = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise TransferError(
                f"Не удалось прочитать настройки в {settings_path}; проверьте синтаксис JSON."
            ) from None
        if not isinstance(raw, dict):
            raise TransferError(f"Файл настроек {settings_path} должен содержать JSON-объект.")
        unknown = sorted(set(raw) - PREFERENCE_KEYS)
        if unknown:
            raise TransferError(
                f"Неизвестные параметры в {settings_path}: {', '.join(unknown)}."
            )
        for key, value in raw.items():
            if not isinstance(value, bool):
                raise TransferError(
                    f"Параметр {key} в {settings_path} должен быть true или false."
                )
        return cls(data_dir=base_dir, apple_profile_dir=profile_dir, **raw)
