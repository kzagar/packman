"""Packager logic for DEB and IPK."""

import time
from pathlib import Path
import tarfile
import io

from .utils import (
    to_unix,
    create_tar_from_buffer,
    create_ar_archive,
    get_deterministic_schedule,
)


class PeriodicTask:
    """Represents a recurring task to be scheduled via cron or systemd."""

    def __init__(self, name, command, schedule=None):
        """Initializes task.

        schedule can be a dict or a string like 'deterministic-hourly'.
        """
        self.name = name
        self.command = command

        if isinstance(schedule, str) and schedule.startswith("deterministic-"):
            sched_type = schedule.split("-")[1]
            s = get_deterministic_schedule(name, sched_type=sched_type)
        else:
            s = schedule or {}

        self.schedule_min = s.get("min", "*")
        self.schedule_hour = s.get("hour", "*")
        self.schedule_day = s.get("day", "*")
        self.schedule_month = s.get("month", "*")
        self.schedule_dow = s.get("dow", "*")

    def get_cron_line(self, include_user=False):
        """Returns a standard crontab line for the task."""
        user_part = "root " if include_user else ""
        return (
            f"{self.schedule_min} {self.schedule_hour} {self.schedule_day} "
            f"{self.schedule_month} {self.schedule_dow} {user_part}{self.command}"
        )

    def get_systemd_timer(self):
        """Generates a systemd .timer file content."""
        # Simple heuristic for common schedules
        if self.schedule_min != "*" and all(
            x == "*"
            for x in [
                self.schedule_hour,
                self.schedule_day,
                self.schedule_month,
                self.schedule_dow,
            ]
        ):
            on_calendar = f"*-*-* *:{self.schedule_min}:00"
        elif all(x != "*" for x in [self.schedule_min, self.schedule_hour]) and all(
            x == "*"
            for x in [self.schedule_day, self.schedule_month, self.schedule_dow]
        ):
            on_calendar = f"*-*-* {self.schedule_hour}:{self.schedule_min}:00"
        else:
            on_calendar = "hourly"  # Fallback

        return f"""[Unit]
Description=Timer for {self.name}

[Timer]
OnCalendar={on_calendar}
Persistent=true

[Install]
WantedBy=timers.target
"""

    def get_systemd_service(self):
        """Generates a systemd .service file content."""
        return f"""[Unit]
Description={self.name} service

[Service]
Type=oneshot
# We use a wrapper or direct command
ExecStart={self.command}

[Install]
WantedBy=multi-user.target
"""


class BasePackager:
    """Base class for package builders."""

    # pylint: disable=too-few-public-methods

    def __init__(self, metadata, payload=None):
        """Initializes the packager."""
        self.metadata = metadata
        self.name = metadata.get("Package")
        self.version = metadata.get("Version")
        self.timestamp = metadata.get("_timestamp", int(time.time()))
        payload_data = payload or {}
        self.data_files = payload_data.get("data_files", {})
        self.conffiles = payload_data.get("conffiles", [])
        self.scripts = payload_data.get("scripts", {})
        self.periodic_tasks = payload_data.get("periodic_tasks", [])
        self.executable_patterns = payload_data.get("executables", [])
        self.sysupgrade = payload_data.get("sysupgrade", [])
        self.pyproject_path = payload_data.get("pyproject_path")

    def _is_rebuild_needed(self, output_path):
        """Checks if a rebuild is needed based on timestamps."""
        if not output_path.exists():
            return True

        output_mtime = output_path.stat().st_mtime

        # Check pyproject.toml
        if self.pyproject_path and self.pyproject_path.exists():
            if self.pyproject_path.stat().st_mtime > output_mtime:
                return True

        # Check data files
        for content in self.data_files.values():
            if isinstance(content, Path) and content.exists():
                if content.stat().st_mtime > output_mtime:
                    return True

        # Check scripts
        for content in self.scripts.values():
            if isinstance(content, Path) and content.exists():
                if content.stat().st_mtime > output_mtime:
                    return True

        return False

    def get_control_files(self, scripts):
        """Generates the common control files."""
        # Clean metadata from internal fields
        clean_metadata = {
            k: v for k, v in self.metadata.items() if not k.startswith("_")
        }
        control_content = "".join(f"{k}: {v}\n" for k, v in clean_metadata.items())
        control_files = {"control": control_content}
        if self.conffiles:
            control_files["conffiles"] = "\n".join(self.conffiles) + "\n"
        for script_name, script_content in scripts.items():
            control_files[script_name] = to_unix(script_content)
        return control_files


class DebPackager(BasePackager):
    """Builder for Debian (.deb) packages."""

    def _prepare_tasks(self, scripts, data_files):
        """Adds systemd units for periodic tasks."""
        postinst_parts = []
        prerm_parts = []

        for task in self.periodic_tasks:
            service_name = f"{task.name}.service"
            timer_name = f"{task.name}.timer"

            data_files[f"lib/systemd/system/{service_name}"] = to_unix(
                task.get_systemd_service()
            )
            data_files[f"lib/systemd/system/{timer_name}"] = to_unix(
                task.get_systemd_timer()
            )

            postinst_parts.append("systemctl daemon-reload >/dev/null 2>&1 || true")
            postinst_parts.append(
                f"systemctl enable {timer_name} >/dev/null 2>&1 || true"
            )
            postinst_parts.append(
                f"systemctl start {timer_name} >/dev/null 2>&1 || true"
            )
            prerm_parts.append(
                f"systemctl disable --now {timer_name} >/dev/null 2>&1 || true"
            )

        if postinst_parts:
            orig = scripts.get("postinst", "#!/bin/sh\n")
            scripts["postinst"] = orig + "\n" + "\n".join(postinst_parts) + "\nexit 0\n"
        if prerm_parts:
            orig = scripts.get("prerm", "#!/bin/sh\n")
            scripts["prerm"] = orig + "\n" + "\n".join(prerm_parts) + "\nexit 0\n"

    def build(self, force=False, output_dir=None):
        """Builds the Debian package."""
        basename = f"{self.name}_{self.version}_all.deb"
        output_path = Path(output_dir) / basename if output_dir else Path(basename)

        if not force and not self._is_rebuild_needed(output_path):
            return str(output_path), False

        scripts = self.scripts.copy()
        data_files = self.data_files.copy()
        self._prepare_tasks(scripts, data_files)

        control_files = self.get_control_files(scripts)
        control_tgz = create_tar_from_buffer(
            control_files,
            mtime=self.timestamp,
            executable_patterns=self.executable_patterns,
        )
        data_tgz = create_tar_from_buffer(
            data_files,
            mtime=self.timestamp,
            executable_patterns=self.executable_patterns,
            version=self.version,
        )

        create_ar_archive(
            str(output_path),
            [
                ("debian-binary", b"2.0\n"),
                ("control.tar.gz", control_tgz),
                ("data.tar.gz", data_tgz),
            ],
            mtime=self.timestamp,
        )
        return str(output_path), True


class IpkPackager(BasePackager):
    """Builder for OpenWrt (.ipk) packages."""

    def _prepare_tasks(self, scripts, data_files):
        """Adds uci-defaults for tasks and persistence."""
        uci_lines = ["#!/bin/sh\n"]

        # 1. Persistence (sysupgrade.conf)
        # We auto-include all conffiles that are not in /etc/config/ (which are kept by default)
        # Wait, actually safer to include all conffiles explicitly in sysupgrade.conf
        # to ensure they are always tracked regardless of standard paths.
        persist_files = sorted(list(set(self.sysupgrade + self.conffiles)))
        if persist_files:
            uci_lines.append("# Persist files across sysupgrade")
            uci_lines.append(f"for f in {' '.join(persist_files)}; do")
            uci_lines.append("    if [ -f /etc/sysupgrade.conf ]; then")
            uci_lines.append(
                '        grep -qF "$f" /etc/sysupgrade.conf || echo "$f" >> /etc/sysupgrade.conf'
            )
            uci_lines.append("    fi")
            uci_lines.append("done\n")

        # 2. Periodic Tasks (Cron)
        if self.periodic_tasks:
            uci_lines.append("# Register periodic tasks idempotently")
            for task in self.periodic_tasks:
                cron_line = task.get_cron_line(include_user=False)
                uci_lines.append(f"""
if [ -f /etc/crontabs/root ]; then
    grep -qF "{task.command}" /etc/crontabs/root || echo "{cron_line}" >> /etc/crontabs/root
else
    echo "{cron_line}" >> /etc/crontabs/root
fi
""")
            uci_lines.append("/etc/init.d/cron reload\n")

        # 3. Self-deletion and Exit
        uci_name = f"99-packman-{self.name}"
        uci_path = f"etc/uci-defaults/{uci_name}"
        uci_lines.append(f"# Self-delete upon success\nrm -f /{uci_path}")
        uci_lines.append("exit 0\n")

        data_files[uci_path] = "\n".join(uci_lines)

        # Update postinst to run uci-defaults immediately
        orig_postinst = scripts.get("postinst", "#!/bin/sh\n")
        scripts["postinst"] = (
            orig_postinst
            + f"\nif [ -x /{uci_path} ]; then\n    sh /{uci_path}\nfi\nexit 0\n"
        )

        # prerm logic (only for cron removal)
        prerm_parts = []
        for task in self.periodic_tasks:
            prerm_parts.append(f"""
if [ -f /etc/crontabs/root ]; then
    sed -i '\\|{task.command}|d' /etc/crontabs/root
fi
""")
        if prerm_parts:
            prerm_parts.append("/etc/init.d/cron reload\n")
            orig_prerm = scripts.get("prerm", "#!/bin/sh\n")
            scripts["prerm"] = orig_prerm + "\n" + "\n".join(prerm_parts) + "\nexit 0\n"

    def build(self, force=False, output_dir=None):
        """Builds the OpenWrt package."""
        basename = f"{self.name}_{self.version}_all.ipk"
        output_path = Path(output_dir) / basename if output_dir else Path(basename)

        if not force and not self._is_rebuild_needed(output_path):
            return str(output_path), False

        scripts = self.scripts.copy()
        data_files = self.data_files.copy()
        self._prepare_tasks(scripts, data_files)

        control_files = self.get_control_files(scripts)
        control_tgz = create_tar_from_buffer(
            control_files,
            mtime=self.timestamp,
            executable_patterns=self.executable_patterns,
        )
        data_tgz = create_tar_from_buffer(
            data_files,
            mtime=self.timestamp,
            executable_patterns=self.executable_patterns,
            version=self.version,
        )

        with tarfile.open(str(output_path), "w:gz", format=tarfile.GNU_FORMAT) as ipk:
            for name, content in [
                ("debian-binary", b"2.0\n"),
                ("control.tar.gz", control_tgz),
                ("data.tar.gz", data_tgz),
            ]:
                info = tarfile.TarInfo(name=name)
                info.size = len(content)
                info.mtime = self.timestamp
                ipk.addfile(info, io.BytesIO(content))
        return str(output_path), True
