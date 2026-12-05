import pytest
from django.contrib.auth import get_user_model

URL = "/django-admin/login/"


@pytest.mark.django_db
def test_admin_login_locks_after_10_failures_and_resets_on_success(client):
    get_user_model().objects.create_superuser("boss", "b@x.bg", "good-pass-123")
    for _ in range(10):
        r = client.post(URL, {"username": "boss", "password": "bad"})
        assert r.status_code == 200
    assert (
        client.post(URL, {"username": "boss", "password": "good-pass-123"}).status_code
        == 429
    )


@pytest.mark.django_db
def test_admin_login_success_clears_counter(client):
    get_user_model().objects.create_superuser("boss", "b@x.bg", "good-pass-123")
    for _ in range(5):
        client.post(URL, {"username": "boss", "password": "bad"})
    r = client.post(
        URL, {"username": "boss", "password": "good-pass-123", "next": "/django-admin/"}
    )
    assert r.status_code == 302
