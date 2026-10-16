from pathlib import Path


class Settings:
    """Local paths. Authentication secrets are never read from project files."""

    data_dir: Path = Path("data")
    apple_profile_dir: Path = Path("data/apple-browser-profile")
