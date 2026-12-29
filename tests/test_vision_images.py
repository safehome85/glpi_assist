"""T7: сжатие и кэш картинок для Vision (нужен Pillow)."""
import base64
import io

import pytest

PIL = pytest.importorskip("PIL")
from PIL import Image

from assist.glpi_client import GLPIClient, _img_cache


class Resp:
    def __init__(self, status=200, json_data=None, content=b""):
        self.status_code = status
        self._json = json_data
        self.content = content

    def json(self):
        return self._json


def _png(w, h):
    buf = io.BytesIO()
    Image.effect_noise((w, h), 60).convert("RGB").save(buf, format="PNG")
    return buf.getvalue()


class SpyGLPI(GLPIClient):
    def __init__(self, files):
        super().__init__(base_url="http://g", app_token="a", user_token="u")
        self.files = files
        self.downloads = []

    def request_with_retry(self, method, url, **kw):
        if "/Document/" in url:
            did = url.rsplit("/", 1)[1]
            self.downloads.append(did)
            return Resp(content=self.files[did])
        return Resp(json_data={"_documents": [
            {"id": did, "mime": "image/png", "filename": f"{did}.png"} for did in self.files]})


def test_image_resized_to_jpeg_and_cached():
    _img_cache.clear()
    raw = _png(3000, 2000)
    assert len(raw) > 5_000
    c = SpyGLPI({"501": raw})
    imgs = c.get_ticket_images(1, max_bytes=50_000_000)
    assert len(imgs) == 1 and imgs[0]["mime"] == "image/jpeg"
    out = Image.open(io.BytesIO(base64.b64decode(imgs[0]["b64"])))
    assert max(out.size) == 1024
    # повторный расчёт: файл не скачивается заново
    imgs2 = c.get_ticket_images(1, max_bytes=50_000_000)
    assert imgs2 == imgs
    assert c.downloads == ["501"]


def test_broken_image_skipped():
    _img_cache.clear()
    c = SpyGLPI({"502": b"x" * 10_000})
    assert c.get_ticket_images(2) == []


def test_size_filter_applies_to_original():
    _img_cache.clear()
    c = SpyGLPI({"503": _png(3000, 2000)})
    assert c.get_ticket_images(3, max_bytes=1000) == []
