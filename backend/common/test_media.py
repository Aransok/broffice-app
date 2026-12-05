from common.media import resolve_media_path


def test_resolve_media_path_finds_real_file(settings, tmp_path):
    (tmp_path / "products").mkdir()
    (tmp_path / "products" / "a.png").write_bytes(b"x")
    settings.HTTRACK_ROOT = ""
    path = resolve_media_path("products/a.png")
    assert path is not None and path.read_bytes() == b"x"


def test_resolve_media_path_refuses_traversal_out_of_root(settings, tmp_path):
    media = tmp_path / "media"
    (media / "products").mkdir(parents=True)
    (tmp_path / "secret.txt").write_text("s")
    settings.MEDIA_ROOT = str(media)
    httrack = tmp_path / "httrack"
    httrack.mkdir()
    settings.HTTRACK_ROOT = str(httrack)
    assert resolve_media_path("products/../../secret.txt") is None
    assert resolve_media_path("../secret.txt") is None
