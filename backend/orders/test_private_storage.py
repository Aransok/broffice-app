import importlib
from pathlib import Path

migration = importlib.import_module("orders.migrations.0021_private_documents")


def test_migration_moves_documents_out_of_public_media(settings):
    public = Path(settings.MEDIA_ROOT)
    private = Path(settings.PRIVATE_MEDIA_ROOT)
    for rel, content in (
        ("invoices/INV-1.pdf", b"invoice"),
        ("pigeon-express-labels/2026/P1.pdf", b"label"),
        ("speedy-labels/W1.pdf", b"old"),
        ("products/p.jpg", b"img"),
    ):
        (public / rel).parent.mkdir(parents=True, exist_ok=True)
        (public / rel).write_bytes(content)
    (private / "speedy-labels").mkdir(parents=True)
    (private / "speedy-labels/W1.pdf").write_bytes(b"new")

    migration.move_private_files(None, None)

    # Same relative path, so the names stored in the DB stay valid.
    assert (private / "invoices/INV-1.pdf").read_bytes() == b"invoice"
    assert (private / "pigeon-express-labels/2026/P1.pdf").read_bytes() == b"label"
    assert not (public / "invoices/INV-1.pdf").exists()
    # An existing private file is never overwritten.
    assert (private / "speedy-labels/W1.pdf").read_bytes() == b"new"
    # Public media is not touched.
    assert (public / "products/p.jpg").read_bytes() == b"img"
    # Re-running (e.g. migrate after restoring an old dump) is harmless.
    migration.move_private_files(None, None)
