"""Tests for packman utilities."""

import io
import tarfile
from packman.utils import get_deterministic_schedule, to_unix, create_tar_from_buffer


def test_to_unix():
    """Test line ending conversion."""
    assert to_unix("line1\r\nline2") == "line1\nline2"
    assert to_unix(b"line1\r\nline2") == b"line1\nline2"
    assert to_unix("line1\nline2") == "line1\nline2"


def test_deterministic_schedule_hourly():
    """Test hourly deterministic schedule."""
    s1 = get_deterministic_schedule("test-task", sched_type="hourly")
    s2 = get_deterministic_schedule("test-task", sched_type="hourly")
    # pylint: disable=unexpected-keyword-arg
    assert s1 == s2
    assert 0 <= int(s1["min"]) < 60
    assert "hour" not in s1


def test_deterministic_schedule_daily():
    """Test daily deterministic schedule."""
    s = get_deterministic_schedule("test-task", sched_type="daily")
    assert 0 <= int(s["min"]) < 60
    assert 0 <= int(s["hour"]) < 24


def test_deterministic_schedule_weekly():
    """Test weekly deterministic schedule."""
    s = get_deterministic_schedule("test-task", sched_type="weekly")
    assert 0 <= int(s["min"]) < 60
    assert 0 <= int(s["hour"]) < 24
    assert 0 <= int(s["dow"]) < 7


def test_night_preference():
    """Test that night hours are preferred for daily tasks."""
    night_count = 0
    total = 1000
    for i in range(total):
        s = get_deterministic_schedule(f"task-{i}", sched_type="daily")
        hour = int(s["hour"])
        if hour in [23, 0, 1, 2, 3, 4]:
            night_count += 1

    # 80% weight translates to ~80% of total picks being in the night hours
    percentage = (night_count / total) * 100
    print(f"Night percentage: {percentage}%")
    assert 75 <= percentage <= 85


def test_create_tar_from_buffer_version_stamping():
    """Test that __version__ is replaced in .py files."""
    files = {
        "test.py": '__version__ = "VERSION_NOT_SET"\nprint("hello")',
        "other.txt": '__version__ = "VERSION_NOT_SET"',
    }
    version = "1.2.3"
    tar_data = create_tar_from_buffer(files, version=version)

    with tarfile.open(fileobj=io.BytesIO(tar_data), mode="r:gz") as tar:
        # Check test.py
        f = tar.extractfile("test.py")
        content = f.read().decode("utf-8")
        assert f'__version__ = "{version}"' in content
        assert 'print("hello")' in content

        # Check other.txt (should NOT be replaced)
        f = tar.extractfile("other.txt")
        content = f.read().decode("utf-8")
        assert '__version__ = "VERSION_NOT_SET"' in content


def test_create_tar_from_buffer_version_stamping_single_quotes():
    """Test that __version__ with single quotes is also replaced."""
    files = {
        "test.py": "__version__ = '0.0.0'",
    }
    version = "2.0.0"
    tar_data = create_tar_from_buffer(files, version=version)

    with tarfile.open(fileobj=io.BytesIO(tar_data), mode="r:gz") as tar:
        f = tar.extractfile("test.py")
        content = f.read().decode("utf-8")
        assert f'__version__ = "{version}"' in content
