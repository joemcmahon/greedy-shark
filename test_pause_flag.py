from pause_flag import clear_pause_flag, read_pause_flag, write_pause_flag


def test_write_then_read(tmp_path):
    p = str(tmp_path / ".alerts_paused")
    write_pause_flag(p, "azuracast_down", since=100, now=100)
    assert read_pause_flag(p, now=200) == {"reason": "azuracast_down", "since": 100, "expires_at": 1300}


def test_expired_flag_is_not_paused(tmp_path):
    p = str(tmp_path / "f")
    write_pause_flag(p, "azuracast_down", since=0, now=0)
    assert read_pause_flag(p, now=1201) is None


def test_garbage_flag_is_not_paused(tmp_path):
    p = tmp_path / "f"
    p.write_text('{"reason": "azur')
    assert read_pause_flag(str(p), now=0) is None


def test_non_dict_or_bad_expiry_is_not_paused(tmp_path):
    p = tmp_path / "f"
    for content in ('[1, 2]', '{"reason": "x"}', '{"expires_at": "soon"}'):
        p.write_text(content)
        assert read_pause_flag(str(p), now=0) is None


def test_missing_flag_is_not_paused(tmp_path):
    assert read_pause_flag(str(tmp_path / "none"), now=0) is None


def test_clear_removes_flag(tmp_path):
    p = str(tmp_path / "f")
    write_pause_flag(p, "azuracast_down", since=0, now=0)
    clear_pause_flag(p)
    assert read_pause_flag(p, now=0) is None


def test_clear_missing_ok(tmp_path):
    clear_pause_flag(str(tmp_path / "none"))


def test_write_unwritable_does_not_raise(tmp_path):
    write_pause_flag(str(tmp_path / "no" / "dir" / "f"), "azuracast_down", since=0, now=0)


def test_write_leaves_no_temp_files(tmp_path):
    write_pause_flag(str(tmp_path / "f"), "azuracast_down", since=0, now=0)
    assert [x.name for x in tmp_path.iterdir()] == ["f"]


def test_flag_readable_like_other_state_files(tmp_path):
    p = tmp_path / "f"
    write_pause_flag(str(p), "azuracast_down", since=0, now=0)
    assert p.stat().st_mode & 0o777 == 0o644
