# Invoices, credit notes and shipping labels move off the public media
# storage (served by Caddy at /media/*) to PrivateMediaStorage, reachable
# only through the owner/admin views. The data step moves files already on
# disk to the same relative path under PRIVATE_MEDIA_ROOT, so the names
# stored in the DB stay valid without touching any row.
import logging
import shutil
from pathlib import Path

import common.storage
from django.conf import settings
from django.db import migrations, models

logger = logging.getLogger(__name__)

PRIVATE_DIRS = ("invoices", "credit-notes", "speedy-labels", "pigeon-express-labels")


def move_private_files(apps, schema_editor):
    public_root = Path(settings.MEDIA_ROOT).resolve()
    private_root = Path(settings.PRIVATE_MEDIA_ROOT).resolve()
    if public_root == private_root:
        return
    for folder in PRIVATE_DIRS:
        source_dir = public_root / folder
        if not source_dir.is_dir():
            continue
        for source in source_dir.rglob("*"):
            if not source.is_file():
                continue
            target = private_root / source.relative_to(public_root)
            # Never overwrite and never fail the deploy over one file: a file
            # left behind only stays public, it is not lost.
            if target.exists():
                logger.warning("Not moving %s: %s already exists", source, target)
                continue
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(source), str(target))
            except OSError:
                logger.exception("Could not move %s to %s", source, target)


class Migration(migrations.Migration):

    dependencies = [
        ("orders", "0020_shipping_label_internal_transport"),
    ]

    operations = [
        migrations.AlterField(
            model_name="creditnote",
            name="pdf_file",
            field=models.FileField(
                blank=True,
                null=True,
                storage=common.storage.PrivateMediaStorage(),
                upload_to="credit-notes/",
            ),
        ),
        migrations.AlterField(
            model_name="invoice",
            name="pdf_file",
            field=models.FileField(
                blank=True,
                null=True,
                storage=common.storage.PrivateMediaStorage(),
                upload_to="invoices/",
            ),
        ),
        migrations.AlterField(
            model_name="order",
            name="pigeon_express_label_pdf",
            field=models.FileField(
                blank=True,
                null=True,
                storage=common.storage.PrivateMediaStorage(),
                upload_to="pigeon-express-labels/",
            ),
        ),
        migrations.AlterField(
            model_name="order",
            name="speedy_label_pdf",
            field=models.FileField(
                blank=True,
                null=True,
                storage=common.storage.PrivateMediaStorage(),
                upload_to="speedy-labels/",
            ),
        ),
        migrations.RunPython(move_private_files, migrations.RunPython.noop),
    ]
