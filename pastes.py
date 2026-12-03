"""Private on-disk storage for images pasted into the board."""

import base64
import binascii
import os
import secrets
import stat
import time
from pathlib import Path


MAX_REQUEST_BYTES = 28 * 1024 * 1024
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_AGE_SECONDS = 7 * 86400
PASTES_DIR = Path("~/.cache/orcboard/pastes").expanduser()


class PasteError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _image_extension(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    return None


def _decode_image(encoded):
    if not isinstance(encoded, str) or not encoded:
        raise PasteError("data is required")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise PasteError("invalid base64") from None
    if len(data) > MAX_IMAGE_BYTES:
        raise PasteError("image too large", 413)
    extension = _image_extension(data)
    if not extension:
        raise PasteError("unsupported image type")
    return data, extension


def _remove_expired(directory, now):
    cutoff = now - MAX_AGE_SECONDS
    try:
        entries = list(directory.iterdir())
    except OSError:
        return
    for path in entries:
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                path.unlink()
        except FileNotFoundError:
            continue
        except OSError:
            continue


def save_image(encoded):
    data, extension = _decode_image(encoded)

    try:
        PASTES_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(PASTES_DIR, 0o700)
        _remove_expired(PASTES_DIR, time.time())
        while True:
            path = PASTES_DIR / f"{secrets.token_hex(16)}.{extension}"
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                break
            except FileExistsError:
                continue
        try:
            with os.fdopen(fd, "wb") as image:
                image.write(data)
            os.chmod(path, 0o600)
        except OSError:
            path.unlink(missing_ok=True)
            raise
    except OSError as error:
        raise PasteError(f"cannot save image: {error}", 500) from error

    return str(path.resolve())
