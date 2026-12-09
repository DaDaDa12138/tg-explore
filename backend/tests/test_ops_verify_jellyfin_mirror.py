from pathlib import Path

from scripts.ops.verify_jellyfin_mirror import dedicated_folder, expected_sidecars, target_sidecars


def touch(path: Path, size: int = 4) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def test_dedicated_folder_is_recognised_by_name() -> None:
    folder = Path("/x/Movies/2026/ABC-001")
    assert dedicated_folder(folder, folder / "ABC-001-title.mp4") is True
    assert dedicated_folder(Path("/x/Movies/2026"), folder / "ABC-001-title.mp4") is False


def test_dedicated_folder_contributes_every_file_but_the_video(tmp_path: Path) -> None:
    folder = tmp_path / "ABC-001"
    video = touch(folder / "ABC-001-title.mp4", 100)
    touch(folder / "ABC-001-title.nfo")
    touch(folder / "poster.jpg")
    touch(folder / "extrafanart" / "1.jpg")
    touch(folder / "poster.jpg.part")

    found = expected_sidecars(folder, [video])

    assert sorted(found) == ["ABC-001-title.nfo", "extrafanart/1.jpg", "poster.jpg"]


def test_shared_folder_only_takes_files_named_after_the_favorite(tmp_path: Path) -> None:
    folder = tmp_path / "2026"
    video = touch(folder / "SNOS-461-title.mp4", 100)
    touch(folder / "SNOS-461-title.nfo")
    touch(folder / "OTHER-999-title.nfo")
    touch(folder / "OTHER-999" / "poster.jpg")

    found = expected_sidecars(folder, [video])

    assert sorted(found) == ["SNOS-461-title.nfo"]


def test_target_sidecars_only_recurses_for_dedicated_folders(tmp_path: Path) -> None:
    folder = tmp_path / "2026"
    touch(folder / "A.nfo")
    touch(folder / "OTHER" / "extrafanart" / "1.jpg")

    assert sorted(target_sidecars(folder, deep=False)) == ["A.nfo"]
    assert sorted(target_sidecars(folder, deep=True)) == ["A.nfo", "OTHER/extrafanart/1.jpg"]
