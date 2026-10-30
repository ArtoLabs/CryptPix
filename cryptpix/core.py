"""Core image-processing utilities for CryptPix.

This module is intentionally framework-agnostic (no Django imports).

Concepts
  - Distortion: random hue rotation (30–180 degrees) + RGB inversion.
  - Split: checkerboard tiling split into two RGBA layers.

The Django model mixin can use these helpers to generate either:
  - a single processed image (optionally distorted), or
  - two split layers (optionally distorted before splitting).
"""

from __future__ import annotations

import random
from io import BytesIO
from pathlib import Path
from typing import Optional, Tuple, Union

from PIL import Image, ImageOps


PILImageOrPath = Union[Image.Image, str, Path]


def choose_tile_size(width: int, height: int) -> int:
    """Pick a tile size based on max dimension."""
    max_dim = max(width, height)
    if max_dim > 1536:
        return 48
    if max_dim > 768:
        return 24
    return 12


def _open_image(image_or_path: PILImageOrPath) -> Image.Image:
    if isinstance(image_or_path, Image.Image):
        return image_or_path
    return Image.open(str(image_or_path))


# Rows are processed in bands of roughly this many pixels so the temporary
# HSV/RGB/mask images stay small no matter how large the source image is.
_BAND_PIXELS = 1_000_000


def _band_rows(width: int, multiple: int = 1) -> int:
    """Rows per band: ~_BAND_PIXELS pixels, rounded down to ``multiple``."""
    rows = max(multiple, _BAND_PIXELS // max(width, 1))
    return rows - (rows % multiple)


def distort_image(image_or_path: PILImageOrPath) -> Tuple[Image.Image, int]:
    """Apply a random hue rotation (30–180 degrees) and invert colors.

    Accepts either a PIL Image or a filesystem path.

    Returns:
        (distorted_image_rgb, hue_rotation_degrees)

    The work is done in horizontal bands using Pillow's C routines (hue
    rotation is a 256-entry lookup table applied to the H band), so peak
    memory is roughly the decoded source plus one RGB output image, and no
    Python code runs per pixel.  Every operation is per-pixel, so banding
    produces exactly the same pixels as processing the whole image at once.
    """
    hue_rotation = random.randint(30, 180)

    # Pillow's hue is 0–255, so scale the rotation accordingly.
    hue_shift = int((hue_rotation / 360.0) * 255)
    hue_lut = [(value + hue_shift) % 256 for value in range(256)]

    owns_source = not isinstance(image_or_path, Image.Image)
    source = _open_image(image_or_path)
    try:
        width, height = source.size
        output = Image.new("RGB", (width, height))
        rows = _band_rows(width)
        for top in range(0, height, rows):
            bottom = min(top + rows, height)
            band = source.crop((0, top, width, bottom)).convert("RGB")
            h, s, v = band.convert("HSV").split()
            del band
            h = h.point(hue_lut)
            band = Image.merge("HSV", (h, s, v)).convert("RGB")
            output.paste(ImageOps.invert(band), (0, top))
            del band, h, s, v
    finally:
        if owns_source:
            source.close()

    return output, hue_rotation


def crop_to_divisible(image: Image.Image, block_size: int) -> Image.Image:
    """Crop image so width/height are divisible by block_size."""
    width, height = image.size
    new_width = width - (width % block_size)
    new_height = height - (height % block_size)
    return image.crop((0, 0, new_width, new_height))


def _image_to_png_bytes(image: Image.Image) -> BytesIO:
    buf = BytesIO()
    image.save(buf, format="PNG")
    buf.seek(0)
    return buf


def split_geometry(image: Image.Image) -> Tuple[int, int, int]:
    """Return ``(tile_size, cropped_width, cropped_height)`` for a split."""
    width, height = image.size
    block_size = choose_tile_size(width, height)
    cropped_width = width - (width % block_size)
    cropped_height = height - (height % block_size)
    if cropped_width == 0 or cropped_height == 0:
        raise ValueError(
            f"Image {width}x{height} is smaller than the {block_size}px tile size"
        )
    return block_size, cropped_width, cropped_height


def _checkerboard_band_mask(
    width: int, top: int, bottom: int, block_size: int, layer_index: int
) -> Image.Image:
    """'L' mask (255 = this layer owns the pixel) for rows ``top:bottom``.

    ``top``/``bottom`` and ``width`` are multiples of ``block_size``.  A tile
    at column ``tx`` and global tile row ``ty`` belongs to layer 0 when
    ``(tx + ty)`` is even, otherwise to layer 1.
    """
    tiles_x = width // block_size
    even = bytes(255 if tx % 2 == 0 else 0 for tx in range(tiles_x))
    odd = bytes(0 if tx % 2 == 0 else 255 for tx in range(tiles_x))
    first_tile_row = top // block_size
    tiles_y = (bottom - top) // block_size
    rows = bytearray()
    for ty in range(first_tile_row, first_tile_row + tiles_y):
        rows += even if (ty + layer_index) % 2 == 0 else odd
    tile_mask = Image.frombytes("L", (tiles_x, tiles_y), bytes(rows))
    return tile_mask.resize((width, bottom - top), Image.NEAREST)


def split_layers(image: Image.Image, block_size: int, width: int, height: int):
    """Yield the two checkerboard layers as PNG ``BytesIO`` objects.

    Layers are produced one at a time (the first is encoded and released
    before the second is built) so only one full-size RGBA layer exists at
    once.  Pixels a layer does not own are fully transparent black.
    """
    rows = _band_rows(width, block_size)
    for layer_index in (0, 1):
        layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        for top in range(0, height, rows):
            bottom = min(top + rows, height)
            band = image.crop((0, top, width, bottom)).convert("RGBA")
            mask = _checkerboard_band_mask(width, top, bottom, block_size, layer_index)
            layer.paste(band, (0, top), mask)
            del band, mask
        buf = _image_to_png_bytes(layer)
        del layer
        yield buf


def process_and_split_image(image: Image.Image, *, include_cropped: bool = True):
    """Split an image into two checkerboard layers.

    Args:
        image: PIL.Image to split
        include_cropped: when False the first element of the result is
            ``None`` and no PNG of the cropped image is encoded (callers
            that only store the layers should pass False).

    Returns:
        (cropped_buffer, layer1_buffer, layer2_buffer, block_size, width, height)
    """
    block_size, width, height = split_geometry(image)

    cropped_buffer = None
    if include_cropped:
        cropped_buffer = _image_to_png_bytes(
            image.crop((0, 0, width, height)).convert("RGBA")
        )

    buffer1, buffer2 = split_layers(image, block_size, width, height)
    return cropped_buffer, buffer1, buffer2, block_size, width, height


def build_cryptpix_layers(
    source: PILImageOrPath,
    *,
    use_distortion: bool,
    use_split: bool,
) -> Tuple[BytesIO, Optional[BytesIO], Optional[int], int, int, Optional[int]]:
    """Generate the derivative(s) CryptPix stores.

    Convenience wrapper around distortion + splitting.

    Contract:
      - If use_split is True: returns (layer1, layer2, tile_size, w, h, hue_rotation)
      - If use_split is False: returns (layer1, None, None, w, h, hue_rotation)

    Notes:
      - Returned images are PNG BytesIO objects.
      - hue_rotation is only returned when use_distortion is True.
    """
    img = _open_image(source)
    hue_rotation: Optional[int] = None

    if use_distortion:
        img, hue_rotation = distort_image(img)

    if use_split:
        _, layer1_io, layer2_io, tile_size, width, height = process_and_split_image(
            img, include_cropped=False
        )
        return layer1_io, layer2_io, tile_size, width, height, hue_rotation

    # Not split: store a single PNG derivative in layer 1
    img_rgba = img.convert("RGBA")
    width, height = img_rgba.size
    layer1_io = _image_to_png_bytes(img_rgba)
    return layer1_io, None, None, width, height, hue_rotation
