"""Moves the Christmas banner that was hardcoded into the frontend (PR #71)
into the new HeroBanner table, active, with the same four buttons and links
- so visitors see no change, and from now on the owner manages it from the
admin "Банери" page."""

from pathlib import Path

from django.core.files import File
from django.core.files.storage import default_storage
from django.db import migrations

SEED = Path(__file__).resolve().parent.parent / "seed" / "christmas-banner.jpg"
TARGET = "hero-banners/christmas-banner.jpg"

HOTSPOTS = [
    {"label": "Пазарувайте сега", "url": "/promotions",
     "left": 4, "top": 65.5, "width": 39.6, "height": 12.8},
    {"label": "Изгодни цени", "url": "/promotions",
     "left": 16, "top": 35.5, "width": 13.6, "height": 22},
    {"label": "Отлично обслужване", "url": "/contact",
     "left": 33.4, "top": 35.5, "width": 14, "height": 22},
    {"label": "За индивидуални решения се свържете с нас", "url": "/contact",
     "left": 62, "top": 79, "width": 37, "height": 18},
]


def seed(apps, schema_editor):
    HeroBanner = apps.get_model("banners", "HeroBanner")
    if HeroBanner.objects.exists() or not SEED.exists():
        return
    if not default_storage.exists(TARGET):
        with SEED.open("rb") as handle:
            path = default_storage.save(TARGET, File(handle))
    else:
        path = TARGET
    HeroBanner.objects.create(
        title="Коледа 2026",
        image_path=path,
        width=1672,
        height=941,
        hotspots=HOTSPOTS,
        is_active=True,
    )


def unseed(apps, schema_editor):
    apps.get_model("banners", "HeroBanner").objects.filter(
        image_path=TARGET
    ).delete()


class Migration(migrations.Migration):
    dependencies = [("banners", "0004_hero_banner")]

    operations = [migrations.RunPython(seed, unseed)]
