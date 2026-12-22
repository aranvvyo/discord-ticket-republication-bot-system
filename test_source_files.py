"""Copied-image storage and orphan cleanup."""
from source_files import campaign_ids_with_files, remove_source_files, save_source_files


def test_save_names_files_by_campaign_and_keeps_safe_extensions(tmp_path):
    paths = save_source_files(tmp_path, 7, [("a.PNG", b"1"), ("b.jpeg", b"2"), ("evil.exe", b"3")])
    names = [p.rsplit("/", 1)[-1] for p in paths]
    assert names == ["source-7-1.png", "source-7-2.jpeg", "source-7-3.png"]


def test_remove_only_touches_that_campaign(tmp_path):
    save_source_files(tmp_path, 1, [("a.png", b"x")])
    save_source_files(tmp_path, 2, [("a.png", b"x")])
    (tmp_path / "campaign-000001-abcd.png").write_bytes(b"card")
    assert remove_source_files(tmp_path, 1) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == ["campaign-000001-abcd.png", "source-2-1.png"]


def test_ids_with_files_ignores_other_files(tmp_path):
    save_source_files(tmp_path, 5, [("a.png", b"x")])
    (tmp_path / "campaign-000009-ffff.png").write_bytes(b"card")
    assert campaign_ids_with_files(tmp_path) == {5}
    assert campaign_ids_with_files(tmp_path / "missing") == set()
