"""条目图片 WebP 化：新图落盘转码 / 缩略图按需 WebP / 存量渐进转换钩子

钉死口径（NovaEmby 借鉴 6，我方补落盘一头）：
- ``localize`` 新下载的图在不显著损质前提下存 WebP（默认开，
  ``EMBY_IMAGE_WEBP=0`` 可关）；转换失败 / 已是 WebP / GIF（动图）
  一律回退存原格式，绝不丢图；
- 缩略图默认仍是 JPEG（老链接、老客户端行为不变），客户端显式
  协商（``format=webp`` 参数或 Accept 带 image/webp）才出 WebP，
  content-type 跟文件格式走；
- 存量不搞大迁移：只有一个渐进转换钩子 ``backfill_webp``，
  开关 ``EMBY_IMAGE_WEBP_BACKFILL`` 默认关、每批上限走配置，
  转换后改写条目路径、旧文件留给 prune 按引用集回收。
"""
import io
import os
import sys

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.emby_server import image_store
from backend.emby_server import models as em
from backend import models as base_models  # noqa: F401 — 注册被 FK 引用的表

pytestmark = pytest.mark.skipif(
    not image_store.pil_available(), reason="Pillow 未安装"
)

POSTER_URL = "https://image.tmdb.org/t/p/w500/webpme.jpg"
GIF_URL = "https://image.tmdb.org/t/p/w500/anim.gif"
WEBP_URL = "https://image.tmdb.org/t/p/w500/already.webp"


@pytest.fixture()
def imgdir(tmp_path, monkeypatch):
    d = tmp_path / "images"
    d.mkdir()
    monkeypatch.setattr(image_store, "image_dir", lambda: str(d))
    monkeypatch.setenv("EMBY_THUMB_WIDTHS", "320,640")
    monkeypatch.setenv("EMBY_LOCALIZE_IMAGES", "1")
    # 确定性：缩略图只走 Pillow（vips 在场与否不影响本文件结论）
    monkeypatch.setattr(image_store, "_vips_ok_cache", False)
    # 落盘后预热与本文件无关，关掉避免后台线程干扰断言
    monkeypatch.setattr(image_store, "enqueue_thumb_warm", lambda *a, **k: None)
    return str(d)


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:")
    em.Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _jpeg_bytes(w=800, h=1200):
    from PIL import Image

    img = Image.new("RGB", (w, h))
    px = img.load()
    for x in range(w):  # 渐变+纹理：照片类内容，WebP 明显小于高质量 JPEG
        for y in range(h):
            px[x, y] = ((x * 255) // w, (y * 255) // h, (x + y) % 255)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=95)
    return out.getvalue()


def _gif_bytes():
    from PIL import Image

    out = io.BytesIO()
    img = Image.new("RGB", (64, 64), (10, 200, 10))
    img.save(out, "GIF")
    return out.getvalue()


def _webp_bytes():
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (64, 64), (10, 10, 200)).save(out, "WEBP", quality=85)
    return out.getvalue()


def _fmt_of(path):
    from PIL import Image

    with Image.open(path) as im:
        return im.format


def _stub_download(monkeypatch, payload):
    calls = []

    def fake_download(url, attempts=1):
        calls.append(url)
        return payload

    monkeypatch.setattr(image_store, "_download", fake_download)
    return calls


# ---------- 落盘转码 ----------

def test_localize_stores_new_image_as_webp(imgdir, monkeypatch):
    calls = _stub_download(monkeypatch, _jpeg_bytes())
    path = image_store.localize(POSTER_URL)
    assert path and path.endswith(".webp")
    assert _fmt_of(path) == "WEBP"
    # 内容寻址命中：第二次不再下载、allow_download=False 也认
    assert image_store.localize(POSTER_URL) == path
    assert image_store.localize(POSTER_URL, allow_download=False) == path
    assert image_store.existing_local_path(POSTER_URL) == path
    assert image_store.landed_path(POSTER_URL) == path
    assert len(calls) == 1


def test_localize_falls_back_to_original_on_undecodable(imgdir, monkeypatch):
    _stub_download(monkeypatch, b"this is not an image at all")
    path = image_store.localize(POSTER_URL)
    assert path == image_store.local_path(POSTER_URL)
    assert path.endswith(".jpg")
    with open(path, "rb") as fh:
        assert fh.read() == b"this is not an image at all"


def test_localize_webp_disabled_by_env(imgdir, monkeypatch):
    monkeypatch.setenv("EMBY_IMAGE_WEBP", "0")
    payload = _jpeg_bytes()
    _stub_download(monkeypatch, payload)
    path = image_store.localize(POSTER_URL)
    assert path.endswith(".jpg")
    with open(path, "rb") as fh:
        assert fh.read() == payload


def test_localize_keeps_gif_untouched(imgdir, monkeypatch):
    payload = _gif_bytes()
    _stub_download(monkeypatch, payload)
    path = image_store.localize(GIF_URL)
    assert path.endswith(".gif")
    with open(path, "rb") as fh:
        assert fh.read() == payload


def test_localize_keeps_source_webp_bytes(imgdir, monkeypatch):
    payload = _webp_bytes()
    _stub_download(monkeypatch, payload)
    path = image_store.localize(WEBP_URL)
    assert path.endswith(".webp")
    with open(path, "rb") as fh:
        assert fh.read() == payload


def test_to_webp_bytes_rules(imgdir):
    from PIL import Image

    out = image_store.to_webp_bytes(_jpeg_bytes())
    assert out is not None
    with Image.open(io.BytesIO(out)) as im:
        assert im.format == "WEBP"
    assert len(out) < len(_jpeg_bytes())
    assert image_store.to_webp_bytes(b"garbage") is None
    assert image_store.to_webp_bytes(_gif_bytes()) is None
    assert image_store.to_webp_bytes(_webp_bytes()) is None
    assert image_store.to_webp_bytes(b"") is None


def test_webp_quality_env_is_clamped(imgdir, monkeypatch):
    monkeypatch.setenv("EMBY_IMAGE_WEBP_QUALITY", "85")
    assert image_store.webp_quality() == 85
    monkeypatch.setenv("EMBY_IMAGE_WEBP_QUALITY", "999")
    assert image_store.webp_quality() == 100
    monkeypatch.setenv("EMBY_IMAGE_WEBP_QUALITY", "abc")
    assert image_store.webp_quality() == 85


# ---------- 缩略图 / 协商 ----------

def test_resized_variant_webp(imgdir):
    src = os.path.join(imgdir, "srcposter.jpg")
    with open(src, "wb") as fh:
        fh.write(_jpeg_bytes())
    thumb = image_store.resized_variant(src, max_width=320, fmt="webp")
    assert thumb and thumb.endswith("_w320.webp")
    assert _fmt_of(thumb) == "WEBP"
    from PIL import Image

    with Image.open(thumb) as im:
        assert im.size[0] == 320
    # 默认仍是 JPEG（老行为不变）
    jpg = image_store.resized_variant(src, max_width=320)
    assert jpg and jpg.endswith("_w320.jpg")
    assert _fmt_of(jpg) == "JPEG"


def test_resized_variant_webp_falls_back_to_jpeg(imgdir, monkeypatch):
    """WebP 编码不可用时回退同尺寸 JPEG，不许退回发原图大图"""
    src = os.path.join(imgdir, "srcposter2.jpg")
    with open(src, "wb") as fh:
        fh.write(_jpeg_bytes())
    real = image_store._thumb_pillow

    def no_webp(path, target, box_w, box_h, fmt="jpg"):
        if fmt == "webp":
            raise RuntimeError("webp encoder missing")
        return real(path, target, box_w, box_h, fmt)

    monkeypatch.setattr(image_store, "_thumb_pillow", no_webp)
    thumb = image_store.resized_variant(src, max_width=320, fmt="webp")
    assert thumb and thumb.endswith("_w320.jpg")
    assert _fmt_of(thumb) == "JPEG"


def test_shrink_image_bytes_webp(imgdir):
    from PIL import Image

    data = _jpeg_bytes()
    out = image_store.shrink_image_bytes(data, 320, fmt="webp")
    assert out is not None
    with Image.open(io.BytesIO(out)) as im:
        assert im.format == "WEBP"
        assert im.size[0] == 320
    out_jpg = image_store.shrink_image_bytes(data, 320)
    with Image.open(io.BytesIO(out_jpg)) as im:
        assert im.format == "JPEG"


def test_wants_webp_negotiation():
    w = image_store.wants_webp
    assert w("webp", None) is True
    assert w("WEBP", None) is True
    assert w("jpg", "image/webp") is False       # 显式参数优先于 Accept
    assert w(None, "image/avif,image/webp,*/*") is True
    assert w(None, "*/*") is False
    assert w(None, "image/*") is False
    assert w(None, None) is False
    assert w("", None) is False


def test_serve_thumbnail_content_type_follows_format(imgdir):
    from backend.emby_server import media_routes

    src = os.path.join(imgdir, "ctposter.jpg")
    with open(src, "wb") as fh:
        fh.write(_jpeg_bytes())
    webp = image_store.resized_variant(src, max_width=320, fmt="webp")
    jpg = image_store.resized_variant(src, max_width=320)
    assert media_routes.serve_thumbnail(webp).media_type == "image/webp"
    assert media_routes.serve_thumbnail(jpg).media_type == "image/jpeg"


# ---------- 存量渐进转换钩子 ----------

def _add_item_with_poster(db, imgdir, idx, poster_path):
    item = em.MediaItem(guid=f"w{idx:08d}", library_id=1, item_type="movie",
                        name=f"w{idx}", poster_path=poster_path)
    db.add(item)
    db.commit()
    return item


def test_backfill_webp_default_off(db, imgdir, monkeypatch):
    monkeypatch.delenv("EMBY_IMAGE_WEBP_BACKFILL", raising=False)
    src = os.path.join(imgdir, "stock1.jpg")
    with open(src, "wb") as fh:
        fh.write(_jpeg_bytes())
    _add_item_with_poster(db, imgdir, 1, src)
    assert image_store.webp_backfill_enabled() is False
    r = image_store.backfill_webp(db, batch_size=10, max_seconds=60)
    assert r["converted"] == 0
    assert not os.path.exists(os.path.join(imgdir, "stock1.webp"))


def test_backfill_webp_converts_and_rewrites(db, imgdir, monkeypatch):
    monkeypatch.setenv("EMBY_IMAGE_WEBP_BACKFILL", "1")
    src = os.path.join(imgdir, "ab", "stock2.jpg")
    os.makedirs(os.path.dirname(src))
    with open(src, "wb") as fh:
        fh.write(_jpeg_bytes())
    a = _add_item_with_poster(db, imgdir, 2, src)
    b = _add_item_with_poster(db, imgdir, 3, src)  # 两条目共用同一文件
    r = image_store.backfill_webp(db, batch_size=10, max_seconds=60)
    assert r["converted"] >= 1
    assert r["done"]
    webp = os.path.join(imgdir, "ab", "stock2.webp")
    assert os.path.isfile(webp) and _fmt_of(webp) == "WEBP"
    assert os.path.isfile(src)  # 旧文件不删，留给 prune 按引用集回收
    db.refresh(a)
    db.refresh(b)
    assert a.poster_path == webp and b.poster_path == webp  # 共用文件的行全改
    # 水位已到尾：再跑一轮无事可做
    r2 = image_store.backfill_webp(db, batch_size=10, max_seconds=60)
    assert r2["converted"] == 0 and r2["done"]
    assert image_store.webp_backfill_status(db)["last_id"] == b.id


def test_backfill_webp_batch_cap(db, imgdir, monkeypatch):
    monkeypatch.setenv("EMBY_IMAGE_WEBP_BACKFILL", "1")
    for i in range(3):
        src = os.path.join(imgdir, f"cap{i}.jpg")
        with open(src, "wb") as fh:
            fh.write(_jpeg_bytes())
        _add_item_with_poster(db, imgdir, 10 + i, src)
    r = image_store.backfill_webp(db, batch_size=2, max_seconds=60)
    assert r["processed"] == 2
    assert not r["done"]


def test_backfill_webp_skips_nonlocal_and_webp(db, imgdir, monkeypatch):
    monkeypatch.setenv("EMBY_IMAGE_WEBP_BACKFILL", "1")
    _add_item_with_poster(db, imgdir, 20, "https://example.com/x.jpg")
    already = os.path.join(imgdir, "done.webp")
    with open(already, "wb") as fh:
        fh.write(_webp_bytes())
    _add_item_with_poster(db, imgdir, 21, already)
    r = image_store.backfill_webp(db, batch_size=10, max_seconds=60)
    assert r["converted"] == 0 and r["done"]


# ---------- 人物头像：引用集要认 WebP 落盘名 ----------

def test_people_referenced_basenames_include_webp(db, imgdir):
    item = em.MediaItem(guid="webp-person-item", library_id=1,
                        item_type="movie", name="占位条目",
                        file_path="/x/p.mkv")
    db.add(item)
    db.flush()
    person = em.EmbyPerson(item_id=item.id, name="某演员", image=POSTER_URL)
    db.add(person)
    db.commit()
    names = image_store.referenced_basenames(db)
    assert os.path.basename(image_store.local_path(POSTER_URL)) in names
    assert os.path.basename(image_store.webp_local_path(POSTER_URL)) in names


def test_existing_local_path_finds_webp_only(imgdir):
    target = image_store.webp_local_path(POSTER_URL)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "wb") as fh:
        fh.write(_webp_bytes())
    assert image_store.existing_local_path(POSTER_URL) == target
    assert image_store.landed_path(POSTER_URL) == target
