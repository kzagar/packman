"""Tests for packman utilities."""

import io
import tarfile
import random
import string
from collections import Counter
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


def test_deterministic_schedule_distribution():
    """Generates 1000 random names and checks the distribution of minutes and hours."""
    total = 1000
    minutes = []
    hours = []
    night_count = 0

    for _ in range(total):
        # Generate a random name
        name = "".join(random.choices(string.ascii_letters + string.digits, k=10))
        s = get_deterministic_schedule(name, sched_type="daily")

        minute = int(s["min"])
        hour = int(s["hour"])

        minutes.append(minute)
        hours.append(hour)

        if hour in [23, 0, 1, 2, 3, 4]:
            night_count += 1

    # 1. Check Minute Distribution (should be roughly uniform 0-59)
    # Expected count for each minute is 1000/60 ~ 16.6
    min_counts = Counter(minutes)
    # With 1000 samples and 60 bins, the probability of missing any bin is extremely low (~2.7e-6)
    assert all(0 <= m < 60 for m in minutes)
    assert (
        len(min_counts) > 50
    )  # Check for variety to avoid rare sampling gaps from random name generation

    # Chi-squared goodness-of-fit test to check uniform distribution
    expected = total / 60
    chi_square = sum((min_counts[m] - expected) ** 2 / expected for m in range(60))
    # For 59 degrees of freedom, the chi-square statistic for a uniform distribution
    # is extremely likely to be between 20 and 110 (p > 0.0001).
    assert 20 < chi_square < 110

    # 2. Check Hour Distribution (80% night preference)
    night_percentage = (night_count / total) * 100
    assert 75 <= night_percentage <= 85

    # 3. Check Determinism
    name = "fixed-name"
    s1 = get_deterministic_schedule(name, sched_type="weekly")
    s2 = get_deterministic_schedule(name, sched_type="weekly")
    assert s1 == s2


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


def test_to_unix_path(tmp_path):
    """Test to_unix with Path object having CRLF line endings."""
    text_file = tmp_path / "script.sh"
    text_file.write_bytes(b"#!/bin/sh\r\necho hello\r\n")
    assert to_unix(text_file) == "#!/bin/sh\necho hello\n"

    # Test binary file remains Path
    bin_file = tmp_path / "binary.bin"
    bin_file.write_bytes(b"\x00\x01\x02\r\n")
    assert to_unix(bin_file) == bin_file


def test_create_tar_from_buffer_crlf_normalization(tmp_path):
    """Test that create_tar_from_buffer normalizes files with CRLF to LF."""
    script_path = tmp_path / "gdrive-sync"
    script_path.write_bytes(b"#!/bin/sh\r\necho running\r\n")

    files = {
        "usr/bin/gdrive-sync": script_path,
        "etc/config.txt": "option1=val\r\noption2=val\r\n",
        "etc/bytes.txt": b"line1\r\nline2\r\n",
    }
    tar_data = create_tar_from_buffer(files)

    with tarfile.open(fileobj=io.BytesIO(tar_data), mode="r:gz") as tar:
        for name in files:
            f = tar.extractfile(name)
            assert b"\r\n" not in f.read()
