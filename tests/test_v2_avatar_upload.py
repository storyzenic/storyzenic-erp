"""Phase 1 Exit Test: Avatar upload security pipeline (caps, magic bytes, polyglots, bombs, EXIF strip, WebP)."""
from __future__ import annotations

import hashlib
import io

from PIL import ExifTags, Image
from PIL.TiffImagePlugin import IFDRational

from app.db import query_one
from tests.conftest import login_as

EDITOR = ("editor@storyzenic.com", "Editor!2026")
OWNER = ("owner@storyzenic.com", "StoryZenic!2026")
PM = ("pm@storyzenic.com", "PM!2026")


def _make_jpeg_with_gps() -> bytes:
    img = Image.new("RGB", (800, 600), color=(255, 243, 62))
    exif = Image.Exif()
    exif[ExifTags.Base.Orientation] = 6
    exif[ExifTags.Base.Make] = "TestCameraGPS"
    exif[ExifTags.Base.GPSInfo] = {
        1: "N",
        2: (IFDRational(23, 1), IFDRational(48, 1), IFDRational(0, 1)),
        3: "E",
        4: (IFDRational(90, 1), IFDRational(24, 1), IFDRational(0, 1)),
    }
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes(), quality=90)
    return buf.getvalue()


def _make_20mp_jpeg_bomb() -> bytes:
    # Solid 4500x4500 JPEG compresses under 600 KB (~40 KB) but unpacks to 20.25 MP > 16 MP cap.
    img = Image.new("RGB", (4500, 4500), color=(9, 11, 15))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=20)
    data = buf.getvalue()
    assert len(data) < 600 * 1024
    return data
def _make_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=(10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


def test_avatar_upload_validation_exif_stripping_and_deletion(app, tmp_path, monkeypatch):
    monkeypatch.setenv("AVATAR_STORAGE_DIR", str(tmp_path / "avatars"))
    with app.app_context():
        ed_emp = query_one("SELECT e.id FROM employees e JOIN users u ON u.id = e.user_id WHERE u.email = %s", (EDITOR[0],))
        pm_emp = query_one("SELECT e.id FROM employees e JOIN users u ON u.id = e.user_id WHERE u.email = %s", (PM[0],))
        assert ed_emp and pm_emp

    c = app.test_client()
    csrf = login_as(c, *EDITOR)
    h = {"X-CSRF-Token": csrf}
    url = f"/people/api/{ed_emp['id']}/avatar"

    # 1. Non-self without people.edit gets 403/404
    r_other = c.post(f"/people/api/{pm_emp['id']}/avatar", headers=h, data={"avatar": (io.BytesIO(_make_jpeg_with_gps()), "a.jpg")}, content_type="multipart/form-data")
    assert r_other.status_code in (403, 404)

    # 2. >600 KB rejected with 413
    r_big = c.post(url, headers=h, data={"avatar": (io.BytesIO(b"\xff\xd8\xff" + b"A" * (610 * 1024)), "big.jpg")}, content_type="multipart/form-data")
    assert r_big.status_code == 413

    # 3. PNG masquerading as image/jpeg rejected by magic byte sniff -> 422
    r_png = c.post(url, headers=h, data={"avatar": (io.BytesIO(_make_png()), "fake.jpg", "image/jpeg")}, content_type="multipart/form-data")
    assert r_png.status_code == 422

    # 4. Polyglot/corrupt JPEG rejected -> 422
    r_poly = c.post(url, headers=h, data={"avatar": (io.BytesIO(b"\xff\xd8\xff\xe0<script>alert(1)</script>not-an-image"), "poly.jpg")}, content_type="multipart/form-data")
    assert r_poly.status_code == 422

    # 5. Real 20.25 MP decompression bomb (>16 MP limit) rejected -> 422
    r_bomb = c.post(url, headers=h, data={"avatar": (io.BytesIO(_make_20mp_jpeg_bomb()), "bomb.jpg")}, content_type="multipart/form-data")
    assert r_bomb.status_code == 422

    # 6. Valid JPEG with EXIF GPS succeeds, re-encoded 512x512 WebP with all EXIF stripped
    raw_gps = _make_jpeg_with_gps()
    r_ok = c.post(url, headers=h, data={"avatar": (io.BytesIO(raw_gps), "me.jpg")}, content_type="multipart/form-data")
    assert r_ok.status_code == 201, r_ok.get_json()
    body = r_ok.get_json()
    sha = body["sha256"]
    disk_file = tmp_path / "avatars" / f"{sha}.webp"
    assert disk_file.is_file()
    stored_bytes = disk_file.read_bytes()
    assert hashlib.sha256(stored_bytes).hexdigest() == sha
    assert b"TestCameraGPS" not in stored_bytes

    with Image.open(io.BytesIO(stored_bytes)) as out_img:
        assert out_img.format == "WEBP"
        assert out_img.size == (512, 512)
        assert not out_img.getexif()

    # 7. Logged-in fetch returns WebP + security cache headers; anon gets 302 redirect
    r_get = c.get(body["url"])
    assert r_get.status_code == 200
    assert r_get.mimetype == "image/webp"
    assert "private" in r_get.headers.get("Cache-Control", "")
    assert r_get.headers.get("X-Content-Type-Options") == "nosniff"

    anon = app.test_client()
    assert anon.get(body["url"]).status_code in (302, 401)

    # 8. Delete marks removed & clears employees.avatar_id
    r_del = c.delete(url, headers=h)
    assert r_del.status_code == 200
    with app.app_context():
        emp_after = query_one("SELECT avatar_id FROM employees WHERE id = %s", (ed_emp["id"],))
        av_after = query_one("SELECT status FROM employee_avatars WHERE id = %s", (body["avatar_id"],))
        assert emp_after["avatar_id"] is None and av_after["status"] == "removed"
