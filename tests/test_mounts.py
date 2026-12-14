from pathlib import Path

import pytest

from voice_note_intake import mounts as mounts_module
from voice_note_intake.mounts import archive_available, is_nfs_mount


def test_nfs_mount_requires_exact_mountpoint_and_nfs_type(tmp_path: Path):
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        "36 25 0:32 / /mnt/voice-recordings rw,relatime - nfs4 host:/voice rw\n"
        "37 25 8:1 / /mnt/plain rw,relatime - ext4 /dev/sda1 rw\n"
    )
    assert is_nfs_mount(Path("/mnt/voice-recordings"), mountinfo) is True
    assert is_nfs_mount(Path("/mnt/voice-recordings/subdir"), mountinfo) is False
    assert is_nfs_mount(Path("/mnt/plain"), mountinfo) is False


@pytest.mark.parametrize("require_nfs", [False, True])
def test_archive_available_rejects_symlinked_root(tmp_path: Path, monkeypatch, require_nfs: bool):
    actual = tmp_path / "actual"
    actual.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(actual, target_is_directory=True)
    monkeypatch.setattr(mounts_module, "is_nfs_mount", lambda _path: True)

    available, details = archive_available(linked, require_nfs)

    assert available is False
    assert details["usable"] is False