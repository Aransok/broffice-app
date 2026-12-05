"""Shared resolution of a ProductImage/Category.image_path-style relative
path to a real file on this disk — used anywhere server-side code needs to
actually open image bytes (order emails, banner generation), not just link
to them from the frontend."""

from pathlib import Path

from django.conf import settings


def resolve_media_path(image_path: str) -> Path | None:
    if not image_path:
        return None
    if image_path.startswith(("products/", "categories/", "brands/")):
        root = Path(settings.MEDIA_ROOT)
        candidate = root / image_path
    elif settings.HTTRACK_ROOT:
        root = Path(settings.HTTRACK_ROOT)
        candidate = root / image_path.lstrip("/")
    else:
        return None
    # The path comes from the DB: refuse "../" (or absolute-path) escapes
    # out of the root so it can never read arbitrary files off the disk.
    if not candidate.resolve().is_relative_to(root.resolve()):
        return None
    return candidate if candidate.exists() and candidate.is_file() else None
