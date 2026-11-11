"""Content fingerprints for cross-channel de-duplication."""
from __future__ import annotations

from telethon.tl import types

from app.utils import normalize_text, sha256_hex


def _document_meta(doc: types.Document) -> str | None:
    name = None
    duration = 0
    for attr in doc.attributes or []:
        if isinstance(attr, types.DocumentAttributeFilename):
            name = attr.file_name
        elif isinstance(attr, types.DocumentAttributeAudio):
            duration = attr.duration
        elif isinstance(attr, types.DocumentAttributeVideo):
            duration = attr.duration
    if not name and not duration:
        return None
    return sha256_hex("file", doc.size, doc.mime_type, name, duration)


def fingerprints(message: types.Message) -> list[str]:
    """Return every fingerprint that identifies this message's content.

    The first one is the primary key (stable Telegram media id); the second, when
    present, survives a re-upload where Telegram assigns a brand new document id.
    """
    fps: list[str] = []
    if isinstance(message.media, types.MessageMediaPhoto) and isinstance(message.photo, types.Photo):
        fps.append(f"photo:{message.photo.id}")
    elif isinstance(message.media, types.MessageMediaDocument) and isinstance(message.document, types.Document):
        fps.append(f"doc:{message.document.id}")
        meta = _document_meta(message.document)
        if meta:
            fps.append(f"file:{meta}")
    elif message.media is None or isinstance(message.media, types.MessageMediaWebPage):
        text = normalize_text(message.message)
        if text:
            fps.append(f"text:{sha256_hex(text)}")
    return fps
