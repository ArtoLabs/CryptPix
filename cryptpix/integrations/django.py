import os

from django.core.files.base import ContentFile
from django.db import models

from cryptpix import distort_image
from cryptpix.core import split_geometry, split_layers


def _local_path(field_file):
    """Filesystem path of ``field_file``, or None when its storage has none.

    Storages without local files (S3, DigitalOcean Spaces, ...) raise
    NotImplementedError from ``path``; some raise AttributeError.
    """
    try:
        return field_file.path
    except (NotImplementedError, AttributeError):
        return None


def _storage_can_open(field_file) -> bool:
    try:
        return field_file.storage.exists(field_file.name)
    except Exception:
        return False


def _load_from_storage(field_file, use_distortion: bool):
    """Open the source image through the storage API.

    Returns ``(working_image, hue_rotation)`` exactly as the local-path code
    does.  The image is fully decoded before the remote file is closed.
    """
    from PIL import Image  # local import to keep import surface small

    with field_file.storage.open(field_file.name, "rb") as fh:
        with Image.open(fh) as source:
            source.load()
            if use_distortion:
                return distort_image(source)
            return source.convert("RGBA"), None


class CryptPixModelMixin(models.Model):
    cp_dir = "cryptpix/%Y-%m-%d-%H-%M"

    # Security toggles (set at save-time; if you want different settings, delete + re-upload)
    use_split = models.BooleanField(default=True)
    use_distortion = models.BooleanField(default=True)

    # Stored derivatives
    image_layer_1 = models.ImageField(
        upload_to=cp_dir, editable=False, null=True, blank=True, max_length=500
    )
    image_layer_2 = models.ImageField(
        upload_to=cp_dir, editable=False, null=True, blank=True, max_length=500
    )

    # Split metadata (only meaningful when use_split=True)
    tile_size = models.PositiveSmallIntegerField(editable=False, null=True, blank=True)
    image_width = models.PositiveIntegerField(editable=False, null=True, blank=True)
    image_height = models.PositiveIntegerField(editable=False, null=True, blank=True)

    # Distortion metadata (only meaningful when use_distortion=True)
    hue_rotation = models.PositiveSmallIntegerField(editable=False, null=True, blank=True)

    # Configurable attributes
    cryptpix_source_field = "image"

    class Meta:
        abstract = True

    def _save_derivative_to_field(self, field, base_filename: str, suffix: str, content: bytes) -> str:
        filename = f"{base_filename}_{suffix}.png"
        path = field.field.generate_filename(self, filename)
        field.storage.save(path, ContentFile(content))
        field.name = path
        return path

    # When True, save() only stores the row and source file; the derivatives
    # (layers, distortion, split) are NOT generated.  Call
    # generate_cryptpix_derivatives() later, e.g. from a background worker, to
    # produce them.  Override as a plain attribute or a property on the model.
    cryptpix_defer = False

    def generate_cryptpix_derivatives(self) -> bool:
        """Generate and store the protected derivatives for the source image.

        Idempotent: does nothing (returns False) when the source image is
        missing or the derivatives already exist.  Returns True after it has
        generated and saved them.  Memory use is bounded by the helpers in
        ``cryptpix.core`` (banded processing, one split layer at a time).
        """
        base_field = getattr(self, self.cryptpix_source_field, None)

        # Only generate derivatives once (no regeneration/toggle changes supported)
        if not (base_field and not self.image_layer_1):
            return False

        local_path = _local_path(base_field)
        if local_path is None and not _storage_can_open(base_field):
            return False

        base_filename = os.path.splitext(os.path.basename(base_field.name))[0]

        hue_rotation = None

        if local_path is not None:
            # Source image on local disk (FileSystemStorage): unchanged behaviour.
            if self.use_distortion:
                working_image, hue_rotation = distort_image(local_path)
            else:
                # If we are not distorting, we still need a PIL image object for split/non-split saves.
                from PIL import Image  # local import to keep import surface small

                with Image.open(local_path) as source:
                    working_image = source.convert("RGBA")
        else:
            # Remote storage (S3, DigitalOcean Spaces, ...): read through the storage API.
            working_image, hue_rotation = _load_from_storage(base_field, self.use_distortion)

        try:
            if self.use_split:
                # Split mode: always produces two layers, built and stored one at a time
                tile_size, width, height = split_geometry(working_image)
                layers = split_layers(working_image, tile_size, width, height)

                self._save_derivative_to_field(
                    self.image_layer_1, base_filename, "layer1", next(layers).getvalue()
                )
                self._save_derivative_to_field(
                    self.image_layer_2, base_filename, "layer2", next(layers).getvalue()
                )

                self.tile_size = tile_size
                self.image_width = width
                self.image_height = height

            else:
                # Non-split mode: store a single processed image in layer_1, keep layer_2 empty
                from io import BytesIO  # local import
                buf = BytesIO()
                working_image.save(buf, format="PNG")
                buf.seek(0)

                self._save_derivative_to_field(
                    self.image_layer_1, base_filename, "layer1", buf.getvalue()
                )

                # Explicitly keep layer 2 empty and clear split metadata
                if self.image_layer_2:
                    self.image_layer_2.delete(save=False)
                self.image_layer_2 = None

                # Set image dimensions from the processed image (working_image is a PIL Image)
                try:
                    width, height = working_image.size
                except Exception:
                    # If we can't determine size for any reason, keep fields cleared (null)
                    width = None
                    height = None

                self.tile_size = None
                self.image_width = width
                self.image_height = height
        finally:
            working_image.close()
            del working_image

        # Set/clear distortion metadata
        self.hue_rotation = hue_rotation if self.use_distortion else None

        update_fields = [
            "use_split",
            "use_distortion",
            "image_layer_1",
            "image_layer_2",
            "tile_size",
            "image_width",
            "image_height",
            "hue_rotation",
        ]

        # Keep existing behavior: if the concrete model has a thumbnail field, let it be updated too
        if hasattr(self, "thumbnail") and self.thumbnail:
            update_fields.append("thumbnail")

        super().save(update_fields=update_fields)
        return True

    def save(self, *args, **kwargs):
        if self.cryptpix_defer:
            super().save(*args, **kwargs)
            return

        # Save first to ensure PK exists (upload_to may depend on instance state)
        if self.pk is None:
            super().save(*args, **kwargs)

        if self.generate_cryptpix_derivatives():
            return

        super().save(*args, **kwargs)
