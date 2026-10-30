"""The banded/vectorized core must produce exactly what the original
per-pixel implementation produced, so photos processed before and after the
change reconstruct identically in the browser.

``_reference_*`` below are verbatim copies of the original implementations.
Run with:  python -m unittest discover -s tests  (needs Django + Pillow installed)
"""

import random
import unittest
from io import BytesIO

from django.conf import settings

if not settings.configured:  # cryptpix/__init__ imports Django-dependent modules
    settings.configure(SECRET_KEY="test")

from PIL import Image, ImageOps  # noqa: E402

from cryptpix import core  # noqa: E402


# --------------------------------------------------------------------------
# Original implementations (kept only as the reference for these tests)
# --------------------------------------------------------------------------

def _reference_distort(img_in, hue_rotation):
    img = img_in.convert("RGB")
    hsv = img.convert("HSV")
    h, s, v = hsv.split()
    hue_shift = int((hue_rotation / 360.0) * 255)
    h_data = h.load()
    for y in range(h.size[1]):
        for x in range(h.size[0]):
            h_data[x, y] = (h_data[x, y] + hue_shift) % 256
    distorted_rgb = Image.merge("HSV", (h, s, v)).convert("RGB")
    return ImageOps.invert(distorted_rgb)


def _reference_split(image):
    image = image.convert("RGBA")
    width, height = image.size
    block_size = core.choose_tile_size(width, height)
    cropped_image = core.crop_to_divisible(image, block_size)
    width, height = cropped_image.size
    layer1 = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    layer2 = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    original_pixels = cropped_image.load()
    pixels1 = layer1.load()
    pixels2 = layer2.load()
    for y in range(0, height, block_size):
        for x in range(0, width, block_size):
            use_first_layer = ((x // block_size) + (y // block_size)) % 2 == 0
            for dy in range(block_size):
                for dx in range(block_size):
                    px, py = x + dx, y + dy
                    pixel = original_pixels[px, py]
                    if use_first_layer:
                        pixels1[px, py] = pixel
                    else:
                        pixels2[px, py] = pixel
    return layer1, layer2, block_size, width, height


def _noise_image(mode, size, seed):
    rng = random.Random(seed)
    bands = len(Image.new(mode, (1, 1)).getbands())
    data = bytes(rng.randrange(256) for _ in range(size[0] * size[1] * bands))
    return Image.frombytes(mode, size, data)


class DistortEquivalenceTests(unittest.TestCase):
    def _check(self, source):
        random.seed(1234)
        result, hue_rotation = core.distort_image(source)
        expected = _reference_distort(source, hue_rotation)
        self.assertEqual(result.mode, "RGB")
        self.assertEqual(result.size, expected.size)
        self.assertEqual(result.tobytes(), expected.tobytes())

    def test_rgb(self):
        self._check(_noise_image("RGB", (97, 61), 1))

    def test_rgba_alpha_is_dropped_not_blended(self):
        self._check(_noise_image("RGBA", (64, 40), 2))

    def test_grayscale(self):
        self._check(_noise_image("L", (50, 33), 3))

    def test_palette(self):
        self._check(_noise_image("RGB", (40, 40), 4).convert("P"))

    def test_spans_several_bands(self):
        old = core._BAND_PIXELS
        core._BAND_PIXELS = 700  # forces many bands incl. a short last one
        try:
            self._check(_noise_image("RGB", (53, 91), 5))
        finally:
            core._BAND_PIXELS = old

    def test_accepts_path(self):
        import os
        import tempfile

        source = _noise_image("RGB", (30, 30), 6)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.png")
            source.save(path)
            self._check_path(path, source)

    def _check_path(self, path, source):
        random.seed(99)
        result, hue_rotation = core.distort_image(path)
        expected = _reference_distort(source, hue_rotation)
        self.assertEqual(result.tobytes(), expected.tobytes())

    def test_hue_rotation_range(self):
        for _ in range(20):
            _, hue = core.distort_image(_noise_image("RGB", (8, 8), 7))
            self.assertTrue(30 <= hue <= 180)


class SplitEquivalenceTests(unittest.TestCase):
    def _check(self, source, include_cropped=True):
        cropped_buf, buf1, buf2, block, width, height = core.process_and_split_image(
            source, include_cropped=include_cropped
        )
        exp1, exp2, exp_block, exp_w, exp_h = _reference_split(source)
        self.assertEqual((block, width, height), (exp_block, exp_w, exp_h))
        got1 = Image.open(buf1).convert("RGBA")
        got2 = Image.open(buf2).convert("RGBA")
        self.assertEqual(got1.tobytes(), exp1.tobytes())
        self.assertEqual(got2.tobytes(), exp2.tobytes())
        return cropped_buf

    def test_rgb_small_tiles(self):
        self._check(_noise_image("RGB", (100, 70), 10))

    def test_rgba_with_real_alpha(self):
        self._check(_noise_image("RGBA", (96, 72), 11))

    def test_medium_tile_size(self):
        # max dimension > 768 selects 24px tiles
        self._check(_noise_image("RGB", (800, 50), 12))

    def test_large_tile_size_with_crop(self):
        # max dimension > 1536 selects 48px tiles; 1601x97 is cropped
        self._check(_noise_image("RGB", (1601, 97), 13))

    def test_not_multiple_of_tile_size_is_cropped(self):
        self._check(_noise_image("RGB", (101, 79), 14))

    def test_many_bands(self):
        old = core._BAND_PIXELS
        core._BAND_PIXELS = 500
        try:
            self._check(_noise_image("RGB", (120, 130), 15))
        finally:
            core._BAND_PIXELS = old

    def test_cropped_buffer_matches_when_requested(self):
        source = _noise_image("RGB", (101, 79), 16)
        cropped_buf = self._check(source, include_cropped=True)
        _, _, _, block, width, height = core.process_and_split_image(source)
        expected = core.crop_to_divisible(source.convert("RGBA"), block)
        self.assertEqual(Image.open(cropped_buf).convert("RGBA").tobytes(), expected.tobytes())

    def test_cropped_buffer_omitted_on_request(self):
        cropped_buf = self._check(_noise_image("RGB", (60, 60), 17), include_cropped=False)
        self.assertIsNone(cropped_buf)

    def test_too_small_for_one_tile_raises(self):
        with self.assertRaises(ValueError):
            core.process_and_split_image(_noise_image("RGB", (5, 5), 18))

    def test_layers_are_disjoint_and_cover_everything(self):
        source = _noise_image("RGB", (96, 96), 19)
        _, b1, b2, *_ = core.process_and_split_image(source, include_cropped=False)
        l1, l2 = Image.open(b1).convert("RGBA"), Image.open(b2).convert("RGBA")
        b1, b2 = l1.tobytes(), l2.tobytes()
        empty = bytes(4)
        for i in range(0, len(b1), 4):
            self.assertTrue(b1[i:i + 4] == empty or b2[i:i + 4] == empty)


class BuildLayersTests(unittest.TestCase):
    def test_build_cryptpix_layers_contract(self):
        source = _noise_image("RGB", (96, 72), 20)
        layer1, layer2, tile, w, h, hue = core.build_cryptpix_layers(
            source, use_distortion=True, use_split=True
        )
        self.assertIsInstance(layer1, BytesIO)
        self.assertIsInstance(layer2, BytesIO)
        self.assertEqual((tile, w, h), (12, 96, 72))
        self.assertTrue(30 <= hue <= 180)

        layer1, layer2, tile, w, h, hue = core.build_cryptpix_layers(
            source, use_distortion=False, use_split=False
        )
        self.assertIsNone(layer2)
        self.assertIsNone(tile)
        self.assertIsNone(hue)


if __name__ == "__main__":
    unittest.main()
