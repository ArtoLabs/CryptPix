"""Source images on storages without local paths (S3, DigitalOcean Spaces).

Reading the source through the storage API must give exactly the same
pixels as reading it from disk, and local storages must keep using the path.
Run with:  python -m unittest discover -s tests  (needs Django + Pillow installed)
"""

import os
import random
import tempfile
import unittest
from io import BytesIO

from django.conf import settings

if not settings.configured:
    settings.configure(SECRET_KEY="test")

import django  # noqa: E402

django.setup()

from PIL import Image  # noqa: E402

from cryptpix.integrations import django as integ  # noqa: E402


class _MemoryStorage:
    """Minimal remote-style storage: no ``path``, only open/exists."""

    def __init__(self, files):
        self.files = files

    def exists(self, name):
        return name in self.files

    def open(self, name, mode="rb"):
        return BytesIO(self.files[name])


class _RemoteFieldFile:
    def __init__(self, storage, name):
        self.storage = storage
        self.name = name

    @property
    def path(self):
        raise NotImplementedError("This backend doesn't support absolute paths.")


class _LocalFieldFile:
    def __init__(self, path):
        self.path = path
        self.name = os.path.basename(path)


def _sample_png() -> bytes:
    img = Image.new("RGB", (37, 23))
    for x in range(37):
        for y in range(23):
            img.putpixel((x, y), (x * 7 % 256, y * 11 % 256, (x + y) * 5 % 256))
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class RemoteStorageTests(unittest.TestCase):
    def setUp(self):
        self.data = _sample_png()
        fd, self.path = tempfile.mkstemp(suffix=".png")
        with os.fdopen(fd, "wb") as f:
            f.write(self.data)
        self.remote = _RemoteFieldFile(_MemoryStorage({"photos/a.png": self.data}), "photos/a.png")

    def tearDown(self):
        os.remove(self.path)

    def test_local_path_kept_for_local_storage(self):
        self.assertEqual(integ._local_path(_LocalFieldFile(self.path)), self.path)

    def test_no_local_path_for_remote_storage(self):
        self.assertIsNone(integ._local_path(self.remote))
        self.assertTrue(integ._storage_can_open(self.remote))
        missing = _RemoteFieldFile(_MemoryStorage({}), "photos/a.png")
        self.assertFalse(integ._storage_can_open(missing))

    def test_distorted_pixels_match_local(self):
        random.seed(5)
        local_img, local_hue = integ.distort_image(self.path)
        random.seed(5)
        remote_img, remote_hue = integ._load_from_storage(self.remote, use_distortion=True)
        self.assertEqual(local_hue, remote_hue)
        self.assertEqual(local_img.tobytes(), remote_img.tobytes())

    def test_undistorted_pixels_match_local(self):
        with Image.open(self.path) as src:
            local_img = src.convert("RGBA")
        remote_img, hue = integ._load_from_storage(self.remote, use_distortion=False)
        self.assertIsNone(hue)
        self.assertEqual(local_img.tobytes(), remote_img.tobytes())


if __name__ == "__main__":
    unittest.main()
