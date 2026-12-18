from pathlib import Path

from app.runtime_paths import pick_writable_dir


def test_pick_writable_dir_skips_a_path_that_cannot_be_created(tmp_path):
    chosen = pick_writable_dir(("/proc/boirsu-not-writable", tmp_path))
    assert Path(chosen) == tmp_path
    assert (tmp_path / ".write-probe").exists() is False
