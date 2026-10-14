import keyring

from music_transfer.errors import TransferError

SERVICE = "yandex_music_transfer"


def save_token(name: str, token: str) -> None:
    try:
        keyring.set_password(SERVICE, name, token)
    except Exception:  # noqa: BLE001 - Keyring backend exceptions vary by platform.
        raise TransferError("Не удалось сохранить токен в системном хранилище.") from None


def load_token(name: str) -> str | None:
    try:
        return keyring.get_password(SERVICE, name)
    except Exception:  # noqa: BLE001 - Keyring backend exceptions vary by platform.
        raise TransferError("Не удалось прочитать системное хранилище токенов.") from None
