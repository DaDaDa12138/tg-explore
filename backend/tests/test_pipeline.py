from __future__ import annotations

from types import SimpleNamespace

from app.pipeline.dedupe import fingerprints
from app.pipeline.transform import (
    Transform,
    apply,
    clamp_text,
    matches,
    render_template,
    shift_entities,
    utf16_len,
)
from telethon.tl import types


def _photo_message(photo_id: int, text: str = "caption") -> SimpleNamespace:
    photo = types.Photo(
        id=photo_id,
        access_hash=1,
        file_reference=b"",
        date=None,
        sizes=[],
        dc_id=2,
    )
    return SimpleNamespace(
        id=1,
        message=text,
        media=types.MessageMediaPhoto(photo=photo),
        photo=photo,
        document=None,
        action=None,
        grouped_id=None,
    )


def _document_message(doc_id: int, size: int = 1024) -> SimpleNamespace:
    document = types.Document(
        id=doc_id,
        access_hash=1,
        file_reference=b"",
        date=None,
        mime_type="video/mp4",
        size=size,
        dc_id=2,
        attributes=[types.DocumentAttributeVideo(duration=12, w=640, h=360)],
    )
    return SimpleNamespace(
        id=2,
        message="",
        media=types.MessageMediaDocument(document=document),
        photo=None,
        document=document,
        action=None,
        grouped_id=None,
    )


def _text_message(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=3,
        message=text,
        media=None,
        photo=None,
        document=None,
        action=None,
        grouped_id=None,
    )


def test_photo_fingerprint_uses_media_id():
    assert fingerprints(_photo_message(777)) == ["photo:777"]


def test_document_fingerprint_includes_stable_metadata():
    fps = fingerprints(_document_message(9001))
    assert fps[0] == "doc:9001"
    assert fps[1].startswith("file:")


def test_text_fingerprint_ignores_whitespace_case():
    first = fingerprints(_text_message("Hello   World"))
    second = fingerprints(_text_message("hello world"))
    assert first == second
    assert first[0].startswith("text:")


def test_service_message_has_no_fingerprint():
    message = _text_message("")
    assert fingerprints(message) == []


def test_transform_prefix_shifts_entities():
    entity = types.MessageEntityBold(offset=0, length=5)
    transform = Transform(prefix="[src] ", suffix="", silent=False)
    text, entities = apply("hello", [entity], transform)
    assert text == "[src] hello"
    assert entities[0].offset == 6


def test_transform_suffix_appends():
    text, _ = apply("hello", [], Transform(prefix="", suffix=" (via TG Copy)", silent=False))
    assert text.endswith("(via TG Copy)")


def test_shift_entities_handles_none():
    assert shift_entities(None, 3) is None


def test_filter_keywords():
    message = _text_message("限时免费，速看")
    assert matches(message, None)
    assert matches(message, {"keywords": ["免费"]})
    assert not matches(message, {"keywords": ["付费"]})
    assert not matches(message, {"blocked_keywords": ["免费"]})
    assert matches(message, {"min_length": 3})


def test_apply_returns_entity_list_when_none():
    text, entities = apply(None, None, Transform())
    assert text == ""
    assert entities == [], "Telethon needs a list, not None, for album captions"


def test_transform_footer_is_appended_on_its_own_paragraph():
    text, _ = apply("hello", [], Transform(footer="📎 来源：测试源频道"))
    assert text == "hello\n\n📎 来源：测试源频道"


def test_clamp_text_keeps_short_text_untouched():
    text, entities = clamp_text("hello", [], 1024)
    assert (text, entities) == ("hello", [])


def test_clamp_text_counts_utf16_units():
    # An emoji is two UTF-16 code units, so 600 emoji already exceed a 1024 caption.
    text, _ = clamp_text("🎉" * 600, [], 1024)
    assert utf16_len(text) <= 1024
    assert text.endswith("…")


def test_transform_footer_link_points_at_the_label_only():
    text, entities = apply(
        "hello",
        [],
        Transform(footer="📎 来源：测试源频道", footer_url="https://t.me/test_src/7", footer_link="测试源频道"),
    )
    assert text == "hello\n\n📎 来源：测试源频道"
    entity = entities[0]
    assert isinstance(entity, types.MessageEntityTextUrl)
    assert entity.url == "https://t.me/test_src/7"
    # Offsets are UTF-16 code units, so the emoji counts twice.
    raw = text.encode("utf-16-le")
    linked = raw[entity.offset * 2 : (entity.offset + entity.length) * 2].decode("utf-16-le")
    assert linked == "测试源频道"


def test_transform_footer_stands_alone_for_empty_caption():
    text, _ = apply("", [], Transform(footer="📎 来源：测试源频道"))
    assert text == "📎 来源：测试源频道"


def test_transform_with_only_footer_is_active():
    assert Transform(footer="x").active
    assert not Transform().active


def test_a_video_template_prints_the_size_and_the_duration():
    text = render_template(
        "\n\n📦 {size} · ⏱ {duration} · {resolution}",
        message=_document_message(5, size=448_900_000),
    )
    assert text == "\n\n📦 428.1 MB · ⏱ 0:12 · 640×360"


def test_a_photo_post_does_not_get_the_video_line():
    # Every value is empty here; without dropping the emptied line the caption would
    # gain a bare "📦  · ⏱ " on every photo.
    assert render_template("\n\n📦 {size} · ⏱ {duration}", message=_photo_message(1)) == ""


def test_the_label_describes_the_film_beside_the_cover_photo():
    cover = _photo_message(1)
    film = _document_message(2, size=3 * 1024**3)
    text = render_template("📦 {size} · ⏱ {duration}", message=cover, post=[cover, film])
    assert text == "📦 3.00 GB · ⏱ 0:12"


def test_a_post_with_two_films_gets_no_label():
    first = _document_message(2, size=1024)
    second = _document_message(3, size=2048)
    assert render_template("📦 {size}", message=first, post=[first, second]) == ""


def test_a_one_pixel_report_is_not_printed_as_a_resolution():
    message = _document_message(5)
    message.document.attributes = [types.DocumentAttributeVideo(duration=12, w=1, h=1)]
    assert render_template("{resolution}", message=message) == ""


def test_a_blank_line_the_author_wrote_survives():
    assert render_template("A\n\nB", message=_photo_message(1)) == "A\n\nB"
