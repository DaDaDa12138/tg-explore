"""Reusable select helpers (kept out of the model modules)."""
from __future__ import annotations

from sqlalchemy import select

from app.db.models import Folder, FolderSource, Source


def select_folder(account_id: int, folder_id: int):
    return select(Folder).where(Folder.account_id == account_id, Folder.folder_id == folder_id)


def select_source(account_id: int, channel_id: int):
    return select(Source).where(Source.account_id == account_id, Source.channel_id == channel_id)


def select_folder_source(folder_id: int, source_id: int):
    return select(FolderSource).where(FolderSource.folder_id == folder_id, FolderSource.source_id == source_id)


def select_folder_source_ids(folder_id: int):
    return select(FolderSource.id, FolderSource.source_id).where(FolderSource.folder_id == folder_id)
