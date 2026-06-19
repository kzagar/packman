"""Deployment logic for packman."""

import os
import subprocess
import tomllib
from pathlib import Path


class Deployer:
    """Handles deployment of packages to remote hosts."""

    # pylint: disable=too-few-public-methods,too-many-locals,too-many-branches

    def __init__(self, config_path):
        """Initializes deployer with packman.toml config."""
        self.config_path = Path(config_path)
        if not self.config_path.exists():
            raise FileNotFoundError(f"Config file not found: {config_path}")

        with open(self.config_path, "rb") as f:
            self.config = tomllib.load(f)

        self.hosts = self.config.get("hosts", {})
        self.packages_cfg = self.config.get("package", {})

    def _run_cmd(self, cmd, host_id):
        """Runs a command on a remote host."""
        host = self.hosts.get(host_id)
        if not host:
            return 1, "", f"Unknown host ID: {host_id}"

        is_windows = os.name == "nt"
        user = host.get("user")
        addr = host.get("addr")
        port = host.get("port")
        putty_id = host.get("putty_id")

        if is_windows:
            base_cmd = ["plink", "-batch"]
            if putty_id:
                base_cmd.append(putty_id)
            else:
                if port:
                    base_cmd.extend(["-P", str(port)])
                target = f"{user}@{addr}" if user else addr
                base_cmd.append(target)
            full_cmd = base_cmd + [cmd]
        else:
            base_cmd = ["ssh", "-o", "BatchMode=yes"]
            if port:
                base_cmd.extend(["-p", str(port)])
            target = f"{user}@{addr}" if user else addr
            base_cmd.append(target)
            full_cmd = base_cmd + [cmd]

        # pylint: disable=subprocess-run-check
        result = subprocess.run(
            full_cmd, capture_output=True, text=True, check=False, shell=False
        )
        return result.returncode, result.stdout, result.stderr

    def _transfer_file(self, local_path, remote_path, host_id):
        """Transfers a file to a remote host."""
        host = self.hosts.get(host_id)
        is_windows = os.name == "nt"
        user = host.get("user")
        addr = host.get("addr")
        port = host.get("port")
        putty_id = host.get("putty_id")
        host_type = host.get("type", "").lower()
        scp_args = list(host.get("scp_args", []))

        if is_windows:
            if host_type in ["ipk", "opk", "apk"] and "-scp" not in scp_args:
                scp_args.append("-scp")

            base_cmd = ["pscp", "-batch"]
            base_cmd.extend(scp_args)
            if putty_id:
                target = f"{putty_id}:{remote_path}"
            else:
                if port:
                    base_cmd.extend(["-P", str(port)])
                target = (
                    f"{user}@{addr}:{remote_path}" if user else f"{addr}:{remote_path}"
                )
            full_cmd = base_cmd + [str(local_path), target]
        else:
            base_cmd = ["scp", "-o", "BatchMode=yes"]
            if host_type in ["ipk", "opk", "apk"]:
                base_cmd.append("-O")
            if port:
                base_cmd.extend(["-P", str(port)])
            target = f"{user}@{addr}:{remote_path}" if user else f"{addr}:{remote_path}"
            full_cmd = base_cmd + [str(local_path), target]

        result = subprocess.run(
            full_cmd, capture_output=True, text=True, check=False, shell=False
        )
        return result.returncode, result.stdout, result.stderr

    def deploy(self, built_packages, reinstall=False):
        # pylint: disable=too-many-statements
        """Deploys built packages to configured hosts.

        built_packages: dict of {name: (path, type)}
        reinstall: if True, force reinstallation
        """
        for pkg_key, (pkg_path, pkg_type) in built_packages.items():
            if pkg_key in self.packages_cfg:
                pkg_name = pkg_key
            else:
                parts = pkg_key.rsplit("_", 1)
                if len(parts) > 1 and parts[0] in self.packages_cfg:
                    pkg_name = parts[0]
                else:
                    pkg_name = pkg_key

            pkg_cfg = self.packages_cfg.get(pkg_name)
            if not pkg_cfg:
                continue

            host_ids = pkg_cfg.get("hosts", [])
            post_script = pkg_cfg.get("script")

            for host_id in host_ids:
                host = self.hosts.get(host_id)
                if not host:
                    print(f"Error: host {host_id} not found in config.")
                    continue

                print(f"Deploying {pkg_name} to {host_id}...")

                # Transfer package
                remote_name = f"/tmp/{Path(pkg_path).name}"
                code, out, err = self._transfer_file(pkg_path, remote_name, host_id)
                if code != 0:
                    print("[FAILURE] Transfer failed:")
                    print(err)
                    continue

                # Install
                host_type = host.get("type", "").lower()
                install_cmd = None
                if not host_type or host_type == pkg_type:
                    if pkg_type == "deb":
                        force_flag = " --force-all" if reinstall else ""
                        install_cmd = f"dpkg -i{force_flag} {remote_name}"
                    elif pkg_type == "apk":
                        if reinstall:
                            self._run_cmd(f"apk del {pkg_name}", host_id)
                        install_cmd = f"apk add --allow-untrusted {remote_name}"
                    else:
                        force_flag = " --force-reinstall" if reinstall else ""
                        install_cmd = f"opkg install{force_flag} {remote_name}"

                if install_cmd:
                    code, out, err = self._run_cmd(install_cmd, host_id)
                    if code != 0:
                        print("[FAILURE] Installation failed:")
                        print(err)
                        print(out)
                        continue

                # Post-install script
                if post_script:
                    code, out, err = self._run_cmd(post_script, host_id)
                    if code == 0:
                        print(f"  [SUCCESS] {pkg_name} installed and script executed.")
                    else:
                        print(f"  [FAILURE] Post-install script failed (exit {code}):")
                        print(err)
                        print(out)
                else:
                    print(f"  [SUCCESS] {pkg_name} installed.")

                # Cleanup
                self._run_cmd(f"rm {remote_name}", host_id)
