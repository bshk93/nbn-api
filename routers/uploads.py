"""Opening an image someone else sent us.

A small file can hold a huge picture: a 1 MB PNG of one colour can be 20,000
pixels a side, which takes over a gigabyte once decoded. This box has a few
hundred MB free, so the size in the header is checked before anything decodes."""
import io

MAX_JPEG_PIXELS = 50_000_000    # a phone photo; decoded at reduced size below
MAX_PIXELS = 20_000_000         # PNG, WebP, GIF: these can only decode in full


class TooManyPixels(ValueError):
    pass


def open_image(contents: bytes, target_px: int):
    """The picture, not yet decoded. `target_px` is the longest side the caller
    will shrink it to: a JPEG then decodes at the nearest size above that."""
    from PIL import Image
    img = Image.open(io.BytesIO(contents))
    limit = MAX_JPEG_PIXELS if img.format == "JPEG" else MAX_PIXELS
    w, h = img.size
    if w * h > limit:
        raise TooManyPixels(f"{w} x {h} is too many pixels (up to {limit // 1_000_000} megapixels)")
    if img.format == "JPEG":
        # draft keeps both sides at or above this, so size it on the short side.
        img.draft("RGB", (target_px, target_px))
    return img
