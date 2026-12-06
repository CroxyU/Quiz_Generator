"""Подготовка фото к распознаванию: HEIC → JPEG, поворот по EXIF, сжатие, удаление метаданных."""
import io
import os
from typing import Optional

from PIL import Image, ImageOps

try:  # HEIC/HEIF (iPhone). Без pillow-heif такие файлы просто не принимаются.
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIC_SUPPORTED = True
except ImportError:  # pragma: no cover
    HEIC_SUPPORTED = False

# Защита от «бомб декомпрессии»: маленький файл, который разворачивается в гигапиксели.
Image.MAX_IMAGE_PIXELS = 60_000_000

MAX_SIDE = int(os.getenv("OCR_MAX_SIDE", "2200"))
# Бесплатный тариф OCR.space принимает файлы только до 1 МБ; на платном можно поднять через .env.
MAX_BYTES = int(os.getenv("OCR_MAX_BYTES", "1000000"))


class ImageError(ValueError):
    """Файл не удалось прочитать как изображение."""


AVATAR_SIDE = 256


def _open_rgb(data: bytes) -> Image.Image:
    """Открывает изображение, исправляет поворот по EXIF и приводит к RGB (прозрачность — на белом фоне)."""
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except Exception as exc:  # битый файл, неподдерживаемый формат, слишком большое изображение
        raise ImageError("Не удалось прочитать изображение") from exc

    image = ImageOps.exif_transpose(image)
    if image.mode in ("RGBA", "LA", "P"):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[-1])
        return background
    return image.convert("RGB")


def make_avatar(data: bytes, side: int = AVATAR_SIDE) -> bytes:
    """Фото профиля: квадрат по центру, side×side, JPEG без метаданных (EXIF с GPS не сохраняется)."""
    image = ImageOps.fit(_open_rgb(data), (side, side), Image.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=85, optimize=True)
    return buffer.getvalue()


def normalize_for_ocr(data: bytes, max_side: Optional[int] = None, max_bytes: Optional[int] = None) -> bytes:
    """Возвращает JPEG, пригодный для OCR: исправлен поворот, уменьшен размер, удалён EXIF (в т. ч. GPS)."""
    max_side = max_side or MAX_SIDE
    max_bytes = max_bytes or MAX_BYTES
    image = _open_rgb(data)

    side = max_side
    while True:
        work = image.copy()
        work.thumbnail((side, side), Image.LANCZOS)
        for quality in (88, 80, 70, 60, 50):
            buffer = io.BytesIO()
            work.save(buffer, format="JPEG", quality=quality, optimize=True)
            if buffer.tell() <= max_bytes:
                return buffer.getvalue()
        if side <= 600:  # дальше уменьшать бессмысленно — текст уже не прочитать
            return buffer.getvalue()
        side = int(side * 0.8)
