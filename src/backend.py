# Centrio Installer
# Copyright (C) 2026 Oreon HQ
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# centrio_installer/backend.py

import subprocess
import shlex
import os
import re
import glob
import signal
from utils import get_os_release_info, get_host_architecture
import errno
import time
import shutil


def _run_command(command_list, description, progress_callback=None, timeout=None, pipe_input=None):
    """Runs a command, using sudo if not already root, captures output, handles errors.
    
    Checks os.geteuid() to determine if running as root.
    """
    
    is_root = os.geteuid() == 0
    final_command_list = []
    execution_method = ""

    if is_root:
        final_command_list = command_list
        execution_method = "directly as root"
        print(f"Executing Backend Step ({execution_method}): {description} -> {' '.join(shlex.quote(c) for c in final_command_list)}")
        if progress_callback:
            progress_callback(description)
    else:
        # The installer has no terminal in which to answer a password prompt.
        # ``-n`` makes a missing live-image sudoers rule fail immediately and
        # lets us return a useful, deterministic error instead of hanging.
        final_command_list = ["sudo", "-n"] + command_list
        execution_method = "via sudo"
        cmd_str = ' '.join(shlex.quote(c) for c in final_command_list)
        print(f"Executing Backend Step ({execution_method}): {description} -> {cmd_str}")
        if progress_callback:
            progress_callback(description)

    stderr_output = ""
    stdout_output = ""
    try:
        # Run the command (either directly or with sudo)
        process = subprocess.Popen(
            final_command_list,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.PIPE if pipe_input is not None else None,
            text=True,
            start_new_session=True,
        )
        
        stdout_output, stderr_output = process.communicate(input=pipe_input, timeout=timeout)
        
        print(f"  Command {description} stdout:\n{stdout_output.strip()}")
        if stderr_output:
             # Filter sudo noise when running via sudo
             filtered_stderr = stderr_output
             if execution_method == "via sudo":
                  filtered_stderr = "\n".join(line for line in stderr_output.splitlines() if "using backend" not in line)
             
             if filtered_stderr.strip():
                 print(f"  Command {description} stderr:\n{filtered_stderr.strip()}")

        if process.returncode != 0:
            err_join = (stderr_output or "").lower()
            if command_list and command_list[0] == "umount" and "not mounted" in err_join:
                print(f"SUCCESS: {description} skipped, already unmounted ({execution_method}).")
                return True, "", stdout_output.strip()
            error_detail = stderr_output.strip() or f"Exited with code {process.returncode}"
            error_msg = f"{description} failed ({execution_method}): {error_detail}"
            if execution_method == "via sudo":
                err_lower = error_detail.lower()
                is_sudo_auth = (
                    "sudo:" in err_lower or "no tty" in err_lower or "not in the sudoers" in err_lower or
                    "authentication failure" in err_lower or "password is required" in err_lower
                )
                if is_sudo_auth:
                    error_msg = (
                        f"Privilege escalation failed for {description}. "
                        "The live image did not grant this account noninteractive sudo. "
                        "Install packaging/centrio-live-sudoers on the live ISO."
                    )
                elif process.returncode == 127:
                    error_msg = f"Command not found for {description}: {command_list[0]}"
            
            print(f"ERROR: {error_msg}")
            
            # --- Add dmesg logging on error --- 
            print("--- Attempting to get last kernel messages (dmesg) ---")
            try:
                 # Run dmesg directly, not via _run_command to avoid loops/pkexec issues
                 dmesg_cmd = ["dmesg", "-T"] 
                 dmesg_process = subprocess.run(dmesg_cmd, capture_output=True, text=True, check=False, timeout=5)
                 if dmesg_process.stdout:
                      # Use tail command for potentially large output (more reliable than split/slice)
                      tail_process = subprocess.Popen(["tail", "-n", "50"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                      dmesg_tail_stdout, _ = tail_process.communicate(input=dmesg_process.stdout)
                      print(f"Last 50 lines of dmesg:\n{dmesg_tail_stdout.strip()}")
                 else:
                      print("Could not capture dmesg output.")
                 if dmesg_process.stderr:
                      print(f"dmesg stderr: {dmesg_process.stderr.strip()}")
            except FileNotFoundError:
                 print("dmesg or tail command not found.")
            except Exception as dmesg_e:
                 print(f"Failed to run or capture dmesg: {dmesg_e}")
            print("-----------------------------------------------------")
            # --- End dmesg logging --- 
            
            return False, error_msg, stdout_output.strip() 
            
        print(f"SUCCESS: {description} completed ({execution_method}).")
        return True, "", stdout_output.strip()

    except FileNotFoundError:
        cmd_not_found = final_command_list[0]
        err = f"Command not found: {cmd_not_found}. Ensure it's installed and in the PATH."
        if execution_method == "via sudo" and cmd_not_found == "sudo":
            err = "Command not found: sudo. Cannot run privileged commands."
        print(f"ERROR: {err}")
        return False, err, None 
    except subprocess.TimeoutExpired:
        err = f"Timeout expired after {timeout}s for {description} ({execution_method})."
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
        try:
            process.wait(timeout=3)
        except Exception as kill_e:
            print(f"Warning: Error trying to kill timed out process: {kill_e}")
        return False, err, stdout_output.strip() 
    except Exception as e:
        err_detail = stderr_output.strip() or str(e)
        err = f"Unexpected error during {description} ({execution_method}): {err_detail}"
        print(f"ERROR: {err}")
        return False, err, stdout_output.strip()


_LVM_WRAP_SH = r"""
vg="$1"
shift
enc="${vg//-/--}"
mkdir -p "/dev/$vg"
shopt -s nullglob
(
  while true; do
    hit=0
    for p in /dev/mapper/"$enc"-*; do
      [ -e "$p" ] || continue
      hit=1
      n="${p##*/}"
      n="${n#${enc}-}"
      ln -sfn "$p" "/dev/$vg/$n" 2>/dev/null
      ln -sfn "$p" "/dev/$vg/${n//--/-}" 2>/dev/null
    done
    if [ "$hit" = 1 ]; then
      sleep 0.05
    fi
  done
) &
lpid=$!
trap 'kill -9 $lpid 2>/dev/null; wait $lpid 2>/dev/null' EXIT
"$@"
st=$?
kill -9 $lpid 2>/dev/null
wait $lpid 2>/dev/null
exit $st
"""


def kill_lvm_dev_linkers():
    mypid = os.getpid()
    needle = b"lvmdevlink"
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == mypid:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        if needle not in raw:
            continue
        print(f"Killing leftover lvmdevlink pid {pid}")
        _sudo_run(["kill", "-9", str(pid)], run_timeout=5)


def run_lvm_cmd(command_list, vg_name, description, progress_callback=None, timeout=None):
    kill_lvm_dev_linkers()
    cmd = list(command_list)
    if vg_name:
        cmd = ["bash", "-c", _LVM_WRAP_SH, "lvmdevlink", vg_name] + cmd
    try:
        return _run_command(cmd, description, progress_callback, timeout)
    finally:
        kill_lvm_dev_linkers()


def create_btrfs_subvolumes(root_device, progress_callback=None):
    """Create a single root subvolume on a BTRFS device for snapper rollback.
    /home is a directory on root (no second mount) so systemd never creates
    dev-sda3[home].device, which would hang boot.
    """
    import tempfile
    tmp = tempfile.mkdtemp(prefix="centrio_btrfs_")
    try:
        ok, err, _ = _run_command(["mount", root_device, tmp], "Mount BTRFS for subvolume creation", progress_callback, timeout=30)
        if not ok:
            return False, err or "Failed to mount BTRFS device"
        ok, err, _ = _run_command(["btrfs", "subvolume", "create", os.path.join(tmp, "root")], "Create BTRFS subvolume root", progress_callback, timeout=30)
        if not ok:
            _run_command(["umount", tmp], "Unmount BTRFS", progress_callback, timeout=15)
            return False, err or "Failed to create subvolume root"
        # Get subvolid of root for set-default (kernel uses default when root mounted without subvol=)
        root_path = os.path.join(tmp, "root")
        ok_show, _, stdout_show = _run_command(["btrfs", "subvolume", "show", root_path], "Get root subvolid", progress_callback, timeout=15)
        subvolid = None
        if ok_show and stdout_show:
            for line in stdout_show.strip().splitlines():
                if "ubvol" in line.lower() and "ID" in line:
                    parts = line.split(":")
                    if len(parts) >= 2:
                        subvolid = parts[-1].strip()
                        break
        if not subvolid:
            ok_list, _, stdout_list = _run_command(["btrfs", "subvolume", "list", tmp], "List BTRFS subvolumes (fallback)", progress_callback, timeout=15)
            if ok_list and stdout_list:
                for line in stdout_list.strip().splitlines():
                    if " path root" in line or line.rstrip().endswith(" root"):
                        parts = line.split()
                        for i, p in enumerate(parts):
                            if p == "ID" and i + 1 < len(parts):
                                subvolid = parts[i + 1]
                                break
                        if subvolid:
                            break
        if subvolid:
            ok, err, _ = _run_command(["btrfs", "subvolume", "set-default", subvolid, tmp], "Set default subvolume to root", progress_callback, timeout=15)
            if not ok:
                _run_command(["umount", tmp], "Unmount BTRFS", progress_callback, timeout=15)
                return False, err or "btrfs subvolume set-default failed (required for GRUB to find /boot)"
        else:
            _run_command(["umount", tmp], "Unmount BTRFS", progress_callback, timeout=15)
            return False, "Could not determine root subvolid for set-default"
        _run_command(["umount", tmp], "Unmount BTRFS", progress_callback, timeout=15)
        return True, ""
    finally:
        if os.path.ismount(tmp):
            _run_command(["umount", tmp], "Unmount BTRFS (cleanup)", progress_callback, timeout=15)
        try:
            os.rmdir(tmp)
        except OSError:
            pass


_SLEEP_UNITS = [
    "sleep.target",
    "suspend.target",
    "hibernate.target",
    "hybrid-sleep.target",
    "suspend-then-hibernate.target",
]
_SLEEP_INHIBIT = {"proc": None, "masked": False}


def start_install_wakelock():
    if not _SLEEP_INHIBIT["masked"]:
        ok, _, _ = _run_command(
            ["systemctl", "mask", "--runtime"] + _SLEEP_UNITS,
            "Keep machine awake (mask sleep)",
            timeout=15,
        )
        _SLEEP_INHIBIT["masked"] = bool(ok)
    if _SLEEP_INHIBIT["proc"] is None:
        inhibit = shutil.which("systemd-inhibit")
        if inhibit:
            try:
                _SLEEP_INHIBIT["proc"] = subprocess.Popen(
                    [
                        inhibit,
                        "--what=idle:sleep:handle-lid-switch:handle-suspend-key:handle-hibernate-key",
                        "--who=Centrio",
                        "--why=Installing operating system",
                        "--mode=block",
                        "sleep",
                        "infinity",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except Exception as e:
                print(f"systemd-inhibit failed: {e}")
    for cmd in (["xset", "s", "off"], ["xset", "-dpms"]):
        try:
            subprocess.run(cmd, check=False, capture_output=True, timeout=5)
        except Exception:
            pass


def stop_install_wakelock():
    p = _SLEEP_INHIBIT.get("proc")
    if p is not None:
        try:
            p.terminate()
            try:
                p.wait(timeout=3)
            except Exception:
                p.kill()
        except Exception:
            pass
        _SLEEP_INHIBIT["proc"] = None
    if _SLEEP_INHIBIT.get("masked"):
        _run_command(
            ["systemctl", "unmask", "--runtime"] + _SLEEP_UNITS,
            "Restore sleep targets",
            timeout=15,
        )
        _SLEEP_INHIBIT["masked"] = False


def ensure_directory(path, progress_callback=None):
    """Create directory, using sudo if not root. Use for paths under target_root etc."""
    if os.geteuid() == 0:
        try:
            os.makedirs(path, exist_ok=True)
            return True
        except OSError:
            return False
    ok, _, _ = _run_command(["mkdir", "-p", path], f"Create directory {path}", progress_callback)
    return ok


def write_file_as_root(path, content, progress_callback=None):
    """Write content to path with elevated privileges. Use for target_root files when not root."""
    if os.geteuid() == 0:
        try:
            d = os.path.dirname(path)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(path, "w") as f:
                f.write(content)
            return True
        except OSError as e:
            if progress_callback:
                progress_callback(f"Write failed: {e}", 0)
            return False
    import tempfile
    fd, tmp = tempfile.mkstemp(suffix=".centrio", text=True)
    try:
        os.write(fd, content.encode("utf-8"))
        os.close(fd)
        d = os.path.dirname(path)
        if d:
            ok, _, _ = _run_command(["mkdir", "-p", d], f"Create directory {d}", progress_callback)
            if not ok:
                return False
        ok, _, _ = _run_command(["cp", tmp, path], f"Write file {path}", progress_callback)
        return ok
    except Exception:
        return False
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


CHROOT_UMOUNT_TIMEOUT = 20

_KILL_CHROOT_SCRIPT = r'''
r="$1"
sig="$2"
for p in /proc/[0-9]*; do
    l=$(readlink "$p/root" 2>/dev/null) || continue
    case "$l" in
        "$r"|"$r"/*) kill "-$sig" "${p#/proc/}" 2>/dev/null && echo "${p#/proc/}" ;;
    esac
done
exit 0
'''


def _kill_chroot_processes(target_root):
    root_real = os.path.realpath(target_root)
    if root_real == "/":
        return
    gpgconf = os.path.join(root_real, "usr/bin/gpgconf")
    if os.path.exists(gpgconf):
        _run_command(["chroot", root_real, "gpgconf", "--kill", "all"], "Stop gpg agents in target", None, timeout=15)
    for sig in ("TERM", "KILL"):
        ok, _, out = _run_command(["sh", "-c", _KILL_CHROOT_SCRIPT, "sh", root_real, sig], f"Stop leftover processes in target ({sig})", None, timeout=15)
        pids = (out or "").split() if ok else []
        if not pids:
            break
        print(f"  Sent SIG{sig} to leftover processes in {root_real}: {' '.join(pids)}")
        time.sleep(1)


def _unmount_with_fallback(mount_target, timeout=CHROOT_UMOUNT_TIMEOUT):
    ok, err, _ = _run_command(["umount", "-R", mount_target], f"Unmount {mount_target}", None, timeout=timeout)
    if ok:
        return True
    if "not mounted" in (err or "").lower():
        return True
    print(f"WARNING: Unmount of {mount_target} failed ({err}). Using lazy unmount.")
    ok, err, _ = _run_command(["umount", "-R", "-l", mount_target], f"Lazy unmount {mount_target}", None, timeout=timeout)
    if ok:
        print(f"WARNING: Lazy unmount used for {mount_target}")
    else:
        print(f"WARNING: Lazy unmount of {mount_target} failed: {err}")
    return ok


def _teardown_chroot(target_root, mounted_paths):
    print("Cleaning up chroot environment...")
    try:
        _kill_chroot_processes(target_root)
    except Exception as e:
        print(f"Warning: Could not stop leftover chroot processes: {e}")
    for mount_target, mount_name in reversed(mounted_paths):
        if mount_name == "boot_efi":
            print(f"  Preserving EFI mount for bootloader installation: {mount_target}")
            continue
        try:
            _unmount_with_fallback(mount_target)
        except Exception as e:
            print(f"Warning: Error unmounting {mount_target}: {e}")


# --- New _run_in_chroot function ---
def _run_in_chroot(target_root, command_list, description, progress_callback=None, timeout=None, pipe_input=None, env_unset=None):
    """Runs a command inside the target root using chroot, managing bind mounts.
    
    Requires manual mounting/unmounting of /proc, /sys, /dev, /dev/pts, and /etc/resolv.conf.
    Assumes the caller (_run_command) handles root privileges.
    env_unset: optional list of env var names to unset (e.g. ["DBUS_SESSION_BUS_ADDRESS","DBUS_SYSTEM_BUS_ADDRESS"])
    to avoid D-Bus ServiceUnknown errors when running CLI tools in chroot.
    """
    host_dbus_socket = "/run/dbus/system_bus_socket"
    target_dbus_socket = os.path.join(target_root, host_dbus_socket.lstrip('/'))
    
    mount_points = {
        "proc": os.path.join(target_root, "proc"),
        "sys": os.path.join(target_root, "sys"),
        "dev": os.path.join(target_root, "dev"),
        "dev/pts": os.path.join(target_root, "dev/pts"),
        "resolv.conf": os.path.join(target_root, "etc/resolv.conf"),
        "dbus": target_dbus_socket # Add dbus socket target
    }
    mounted_paths = []  # Changed to list to maintain order and store (target, name) tuples
    
    # Add efivars path if host supports EFI
    host_efi_vars_path = "/sys/firmware/efi/efivars"
    if os.path.exists(host_efi_vars_path):
        mount_points["efivars"] = os.path.join(target_root, host_efi_vars_path.lstrip('/'))
        
    # Add /boot path if it exists within target_root
    target_boot_path = os.path.join(target_root, "boot")
    if os.path.exists(target_boot_path):
        mount_points["boot"] = target_boot_path # Target is the same as source for bind mount
        
    # Add /boot/efi path if it exists and is mounted
    target_boot_efi_path = os.path.join(target_root, "boot/efi")
    if os.path.exists(target_boot_efi_path):
        # Check if it's mounted by looking for any mount activity
        try:
            # Use findmnt to check if this is a mount point
            findmnt_cmd = ["findmnt", target_boot_efi_path]
            findmnt_result = subprocess.run(findmnt_cmd, capture_output=True, text=True, check=False, timeout=5)
            if findmnt_result.returncode == 0:
                mount_points["boot_efi"] = target_boot_efi_path
                print(f"  Will bind-mount /boot/efi into chroot: {target_boot_efi_path}")
            else:
                print(f"  /boot/efi exists but is not mounted: {target_boot_efi_path}")
        except Exception as e:
            print(f"  Warning: Could not check /boot/efi mount status: {e}")
            if os.path.exists(target_boot_efi_path):
                mount_points["boot_efi"] = target_boot_efi_path
                print(f"  Including /boot/efi in chroot anyway: {target_boot_efi_path}")
    else:
        print(f"  /boot/efi directory does not exist: {target_boot_efi_path}")
    
    try:
        # --- Mount API filesystems, resolv.conf, and D-Bus socket --- 
        print(f"Setting up chroot environment in {target_root}...")
        
        # Prepare target directories/files first
        resolv_conf_target = mount_points["resolv.conf"]
        resolv_conf_dir = os.path.dirname(resolv_conf_target)
        
        # Ensure target /etc directory exists (still needed for potential D-Bus dir below)
        if not os.path.exists(resolv_conf_dir):
             print(f"  Creating directory {resolv_conf_dir}...")
             if not ensure_directory(resolv_conf_dir, progress_callback):
                 raise RuntimeError(f"Failed to create target directory {resolv_conf_dir}") from None
                 
        # Ensure target /etc/resolv.conf exists for bind mount (chroot needs host DNS for DNF/Flatpak)
        if not os.path.lexists(resolv_conf_target):
            print(f"  Created placeholder {resolv_conf_target} for bind mount")
            if not write_file_as_root(resolv_conf_target, "", progress_callback):
                raise RuntimeError(f"Failed to create target file {resolv_conf_target}") from None
                 
        if os.path.exists(host_dbus_socket):
             dbus_target_dir = os.path.dirname(mount_points["dbus"])
             if not ensure_directory(dbus_target_dir, progress_callback):
                 raise RuntimeError(f"Failed to prepare target D-Bus directory {dbus_target_dir}") from None
        else:
             print(f"Warning: Host D-Bus socket {host_dbus_socket} not found. Services inside chroot might fail.")

        # Refactored structure: (name, source, target, fstype, options_list)
        # resolv.conf: bind host's DNS config so chroot (Flatpak, dnf in chroot) can reach network
        # /tmp: bind host's /tmp so DNF/librepo can create temp files (avoids "mkstemp ... No such file or directory")
        # /dev must be a bind mount of the host tree so tools like grub2-probe can
        # see the real block-device nodes inside the chroot.
        host_resolv = "/etc/resolv.conf"
        target_tmp = os.path.join(target_root, "tmp")
        mount_commands = [
            ("proc",    "proc",                mount_points["proc"],        "proc",    ["nodev","noexec","nosuid"]), 
            ("sysfs",   "sys",                 mount_points["sys"],         "sysfs",   ["nodev","noexec","nosuid"]), 
            ("dev",     "/dev",                mount_points["dev"],         None,      ["--bind"]),
            ("devpts",  "/dev/pts",            mount_points["dev/pts"],     None,      ["--bind"]),
            ("resolv",  host_resolv,           mount_points["resolv.conf"],  None,     ["--bind"]),
            ("tmp",     "/tmp",                target_tmp,                  None,     ["--bind"]),
            ("bind",    host_dbus_socket,      mount_points["dbus"],        None,      ["--bind"]),
            # Conditionally add efivars mount
            ("efivars", "efivarfs",            mount_points.get("efivars"), "efivarfs",["nosuid","noexec","nodev"]), # Source is the fstype
        ]

        if "grub2-mkconfig" in command_list and os.path.isdir("/run/udev/data"):
            mount_commands.append(("udev", "/run/udev/data", os.path.join(target_root, "run/udev/data"), None, ["bind", "ro"]))

        for name, source, target, fstype, options_list in mount_commands:
            # Skip resolv.conf if host has none
            if name == "resolv" and not os.path.exists(host_resolv):
                print(f"  Skipping resolv.conf bind (source {host_resolv} not found).")
                continue
            # Skip D-Bus mount if source doesn't exist
            if name == "bind" and source == host_dbus_socket and not os.path.exists(host_dbus_socket):
                 print(f"  Skipping D-Bus socket mount (source {host_dbus_socket} not found).")
                 continue
                 
            # Skip efivars mount if target wasn't added (host doesn't have it)
            if name == "efivars" and not target:
                 print(f"  Skipping efivars mount (host path {host_efi_vars_path} not found).")
                 continue
                 
            try:
                # Ensure target exists: dir for most, file for resolv/dbus bind mounts
                if name == "resolv":
                    pass  # resolv target file already ensured above
                elif name == "bind" and source == host_dbus_socket:
                     ensure_directory(os.path.dirname(target), progress_callback)
                     if not os.path.exists(target):
                         write_file_as_root(target, "", progress_callback)
                else:
                    ensure_directory(target, progress_callback)
                          
                # Construct mount command correctly
                mount_cmd = ["mount"]
                
                # --- Special Handling for resolv.conf bind mount ---
                # If target file exists, remove it first, as mount --bind might require it.
                # if name == "bind" and source == "/etc/resolv.conf":
                #     if os.path.exists(target):
                #         print(f"  Target file {target} exists. Removing before bind mount.")
                #         try:
                #             os.remove(target)
                #         except OSError as rm_e:
                #             print(f"  Warning: Failed to remove existing {target}: {rm_e}")
                #             # Continue anyway, maybe mount will still work or overwrite?
                # --------------------------------------------------
                
                if fstype:
                    mount_cmd.extend(["-t", fstype])
                
                # Handle options - differentiate between --bind and -o list
                if "--bind" in options_list:
                    mount_cmd.append("--bind")
                elif options_list: # Only add -o if there are other options
                    mount_cmd.extend(["-o", ",".join(options_list)])
                    
                mount_cmd.extend([source, target])
                
                print(f"  Mounting {source} -> {target} ({name}) with command: {' '.join(shlex.quote(c) for c in mount_cmd)}")
                ok, err, _ = _run_command(mount_cmd, f"Mount {name}", progress_callback, timeout=15)
                if not ok:
                    raise RuntimeError(err or f"Failed to mount {source} to {target}")
                mounted_paths.append((target, name))
                if name == "dev":
                    _run_command(["mount", "--make-rslave", target], "Isolate dev mount", None, timeout=15)
            except FileNotFoundError:
                 raise RuntimeError("Mount command failed: 'mount' executable not found.")
            except RuntimeError:
                 raise
            except subprocess.CalledProcessError as e:
                # Check if already mounted (exit code 32 often means this)
                if e.returncode == 32 and ("already mounted" in e.stderr or "mount point does not exist" in e.stderr or "Not a directory" in e.stderr): # Added check for dbus socket
                    print(f"    Warning: Mount for {target} possibly already exists or target invalid? {e.stderr.strip()}")
                    mounted_paths.append((target, name)) 
                else:
                    raise RuntimeError(f"Failed to mount {source} to {target}: {e.stderr.strip()}") from e
            except Exception as e:
                 raise RuntimeError(f"Unexpected error mounting {source}: {e}") from e

        # --- Execute command in chroot --- 
        chroot_cmd = ["chroot", target_root] + command_list
        if env_unset:
            # Wrap with env -u VAR to avoid D-Bus ServiceUnknown (snapper, etc.)
            chroot_cmd = ["env"] + [x for v in env_unset for x in ("-u", v)] + chroot_cmd
        # Use _run_command to handle execution (it checks root/pkexec itself)
        success, err, stdout = _run_command(chroot_cmd, description, progress_callback, timeout, pipe_input)
        return success, err, stdout
        
    finally:
        _teardown_chroot(target_root, mounted_paths)

# --- Configuration Functions ---

def configure_system_in_container(target_root, config_data, progress_callback=None):
    """Configures timezone, locale, keyboard, hostname on the target root.

    For Plasma installs, timezone, /etc/locale.conf, and console keymap are not
    written here. Fedora KDE and Anaconda hide those spokes so Plasma Setup can
    own language, keyboard, and time on first boot without fighting a pre-seeded
    system state copied from the live image.
    """
    all_success = True
    errors = []

    skip_locale_stack_for_plasma_oobe = _target_has_plasma_session(target_root)
    if skip_locale_stack_for_plasma_oobe:
        print(
            "Target has Plasma: not writing timezone, /etc/locale.conf, or "
            "/etc/vconsole.conf (left for Plasma Setup OOBE, same idea as fedora-kde Anaconda profile)."
        )

    # --- Timezone ---
    if not skip_locale_stack_for_plasma_oobe:
        tz = config_data.get('timedate', {}).get('timezone')
        if tz:
            print(f"Configuring Timezone to {tz}...")
            tz_file_path = os.path.join(target_root, "etc/timezone")
            localtime_path = os.path.join(target_root, "etc/localtime")
            zoneinfo_path = os.path.join(target_root, f"usr/share/zoneinfo/{tz}")

            try:
                print(f"  Writing timezone name to {tz_file_path}...")
                if not write_file_as_root(tz_file_path, f"{tz}\n", progress_callback):
                    raise OSError(f"Failed to write {tz_file_path}")

                if os.path.exists(zoneinfo_path):
                    print(f"  Linking {localtime_path} -> {zoneinfo_path}...")
                    if os.path.lexists(localtime_path):
                        _run_command(["rm", "-f", localtime_path], "Remove existing localtime", progress_callback)
                    ok, _, _ = _run_command(
                        ["ln", "-sf", f"/usr/share/zoneinfo/{tz}", localtime_path],
                        "Create localtime symlink",
                        progress_callback,
                    )
                    if not ok:
                        raise OSError("Failed to create localtime symlink")
                else:
                    print(f"  Warning: Zoneinfo file not found at {zoneinfo_path}. Cannot link /etc/localtime.")

            except Exception as e:
                err_msg = f"Failed to configure timezone {tz}: {e}"
                print(f"  ERROR: {err_msg}")
                errors.append(err_msg)
                all_success = False
        else:
            print("Skipping timezone configuration (not provided).")

    # --- Locale ---
    if not skip_locale_stack_for_plasma_oobe:
        locale = config_data.get('language', {}).get('locale')
        if locale:
            print(f"Configuring Locale to {locale}...")
            locale_conf_path = os.path.join(target_root, "etc/locale.conf")
            try:
                print(f"  Writing locale to {locale_conf_path}...")
                if not write_file_as_root(locale_conf_path, f"LANG={locale}\n", progress_callback):
                    raise OSError(f"Failed to write {locale_conf_path}")
            except Exception as e:
                err_msg = f"Failed to configure locale {locale}: {e}"
                print(f"  ERROR: {err_msg}")
                errors.append(err_msg)
                all_success = False
        else:
            print("Skipping locale configuration (not provided).")

    # --- Keymap ---
    if not skip_locale_stack_for_plasma_oobe:
        keymap = config_data.get('keyboard', {}).get('layout')
        if keymap:
            print(f"Configuring Keymap to {keymap}...")
            vconsole_conf_path = os.path.join(target_root, "etc/vconsole.conf")
            try:
                print(f"  Writing keymap to {vconsole_conf_path}...")
                if not write_file_as_root(vconsole_conf_path, f"KEYMAP={keymap}\n", progress_callback):
                    raise OSError(f"Failed to write {vconsole_conf_path}")
            except Exception as e:
                err_msg = f"Failed to configure keymap {keymap}: {e}"
                print(f"  ERROR: {err_msg}")
                errors.append(err_msg)
                all_success = False
        else:
            print("Skipping keymap configuration (not provided).")

    # --- Hostname ---
    # Use "oreon" as default so installed system does not inherit live env hostname
    hostname = config_data.get('network', {}).get('hostname') or "oreon"
    print(f"Configuring Hostname to {hostname}...")
    hostname_path = os.path.join(target_root, "etc/hostname")
    try:
        print(f"  Writing hostname to {hostname_path}...")
        if not write_file_as_root(hostname_path, f"{hostname}\n", progress_callback):
            raise OSError(f"Failed to write {hostname_path}")
    except Exception as e:
        err_msg = f"Failed to configure hostname {hostname}: {e}"
        print(f"  ERROR: {err_msg}")
        errors.append(err_msg)
        all_success = False

    final_error_str = "\n".join(errors)
    return all_success, final_error_str


SERVER_ROOT_SSH_CONF = "etc/ssh/sshd_config.d/50-centrio-root-login.conf"


def configure_server_accounts(target_root, accounts, progress_callback=None):
    accounts = accounts or {}
    user = accounts.get("user") or None
    root = accounts.get("root") or None
    if not user and not root:
        return False, "A server install needs a user account, a root password, or both."
    if progress_callback:
        progress_callback("Creating accounts...", None)
    entries = []
    if user:
        username = user.get("username") or ""
        if not username or not user.get("password_hash"):
            return False, "User account details are incomplete."
        useradd_cmd = ["useradd", "-m", "-s", "/bin/bash", "-U"]
        if user.get("real_name"):
            useradd_cmd.extend(["-c", user["real_name"]])
        if user.get("is_admin"):
            useradd_cmd.extend(["-G", "wheel"])
        useradd_cmd.append(username)
        ok, err, _ = _run_in_chroot(target_root, useradd_cmd, f"Create user {username}", progress_callback, timeout=60)
        if not ok:
            return False, f"Could not create user {username}: {err}"
        entries.append(f"{username}:{user['password_hash']}")
    if root:
        if not root.get("password_hash"):
            return False, "Root password is missing."
        entries.append(f"root:{root['password_hash']}")
    ok, err, _ = _run_command(
        ["chpasswd", "-e", "-R", target_root],
        "Set account passwords",
        progress_callback,
        timeout=30,
        pipe_input="\n".join(entries) + "\n",
    )
    if not ok:
        return False, "Could not set account passwords."
    if not root:
        _run_command(["usermod", "-R", target_root, "-L", "root"], "Lock root account", progress_callback, timeout=30)
    conf_path = os.path.join(target_root, SERVER_ROOT_SSH_CONF)
    if accounts.get("root_ssh_password_login"):
        if not write_file_as_root(conf_path, "PermitRootLogin yes\n", progress_callback):
            return False, "Could not enable root SSH login."
        if os.path.exists(os.path.join(target_root, "usr/lib/systemd/system/sshd.service")):
            _run_command(["systemctl", "--root", target_root, "enable", "sshd.service"], "Enable sshd", progress_callback, timeout=30)
    for svc in ("gnome-initial-setup.service", "display-manager.service", "gdm.service"):
        if os.path.lexists(os.path.join(target_root, "etc/systemd/system", svc)) or os.path.exists(os.path.join(target_root, "usr/lib/systemd/system", svc)):
            _run_command(["systemctl", "--root", target_root, "disable", svc], f"Disable {svc}", progress_callback, timeout=30)
    write_file_as_root(os.path.join(target_root, "var/lib/gnome-initial-setup-done"), "", progress_callback)
    ok, err, _ = _run_command(
        ["systemctl", "--root", target_root, "set-default", "multi-user.target"],
        "Boot to multi-user target",
        progress_callback,
        timeout=30,
    )
    if not ok:
        return False, f"Could not set the default boot target: {err}"
    print("Server accounts configured.")
    return True, ""


# Live users to remove from installed system (live environment accounts)

LUKS_MAPPER_NAME = "luks-oreon"
LUKS_CIPHER = "aes-xts-plain64"
LUKS_KEY_SIZE = "512"
LUKS_PBKDF = "argon2id"


def setup_luks_volume(device, mapper_name, passphrase, progress_callback=None):
    if not device or not os.path.exists(device):
        return False, f"Device not found for encryption: {device or '(none)'}"
    if not passphrase:
        return False, "Encryption passphrase is missing."
    mapper_name = mapper_name or LUKS_MAPPER_NAME
    mapper_path = f"/dev/mapper/{mapper_name}"
    if os.path.exists(mapper_path):
        _run_command(["cryptsetup", "close", mapper_name], f"Close existing {mapper_name}", progress_callback, timeout=30)
    ok_which, _, _ = _run_command(["cryptsetup", "--version"], "Check cryptsetup", progress_callback, timeout=15)
    if not ok_which:
        return False, "cryptsetup is not available on this live system."
    fmt_cmd = [
        "cryptsetup", "luksFormat",
        "--type", "luks2",
        "--cipher", LUKS_CIPHER,
        "--key-size", LUKS_KEY_SIZE,
        "--hash", "sha256",
        "--pbkdf", LUKS_PBKDF,
        "--batch-mode",
        "--key-file=-",
        device,
    ]
    ok, err, _ = _run_command(
        fmt_cmd,
        f"Encrypt {device}",
        progress_callback,
        timeout=600,
        pipe_input=passphrase,
    )
    if not ok:
        return False, err or f"Could not encrypt {device}"
    ok, err, _ = _run_command(
        ["cryptsetup", "open", "--key-file=-", device, mapper_name],
        f"Open encrypted {device}",
        progress_callback,
        timeout=120,
        pipe_input=passphrase,
    )
    if not ok:
        return False, err or f"Could not open encrypted {device}"
    if not os.path.exists(mapper_path):
        return False, f"Mapped device missing after unlock: {mapper_path}"
    print(f"Opened LUKS volume {device} as {mapper_path}")
    return True, ""


def luks_uuid_of(device, progress_callback=None):
    ok, err, out = _run_command(
        ["cryptsetup", "luksUUID", device],
        f"Read LUKS UUID of {device}",
        progress_callback,
        timeout=30,
    )
    if ok and out:
        return out.strip().splitlines()[0].strip()
    ok2, _, out2 = _run_command(
        ["blkid", "-o", "value", "-s", "UUID", device],
        f"Read blkid UUID of {device}",
        progress_callback,
        timeout=15,
    )
    if ok2 and out2:
        return out2.strip().splitlines()[0].strip()
    return ""


def write_crypttab_entry(target_root, mapper_name, luks_uuid, progress_callback=None):
    if not luks_uuid:
        return False, "Missing LUKS UUID for crypttab"
    mapper_name = mapper_name or LUKS_MAPPER_NAME
    crypttab_path = os.path.join(target_root, "etc/crypttab")
    line = f"{mapper_name} UUID={luks_uuid} none discard\n"
    existing = ""
    ok_cat, _, cat_out = _run_command(["cat", crypttab_path], "Read crypttab", progress_callback, timeout=5)
    if ok_cat and cat_out:
        existing = cat_out
        lines = []
        for raw in existing.splitlines():
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                lines.append(raw)
                continue
            name = stripped.split()[0]
            if name == mapper_name:
                continue
            lines.append(raw)
        existing = "\n".join(lines)
        if existing and not existing.endswith("\n"):
            existing += "\n"
    content = existing + line
    if not write_file_as_root(crypttab_path, content, progress_callback):
        return False, "Failed to write /etc/crypttab"
    print(f"Wrote crypttab entry for {mapper_name} (UUID={luks_uuid})")
    return True, ""


def ensure_crypt_dracut(target_root, progress_callback=None):
    conf = os.path.join(target_root, "etc/dracut.conf.d/90-centrio-crypt.conf")
    body = 'add_dracutmodules+=" crypt dm plymouth "\nomit_dracutmodules-=" plymouth "\ninstall_items+=" /etc/crypttab "\n'
    if not write_file_as_root(conf, body, progress_callback):
        return False, "Failed to write dracut crypt configuration"
    return True, ""

LIVE_USERNAMES = ["liveuser", "live", "fedora", "gnome"]


def _target_has_gnome_shell(target_root):
    return os.path.isfile(os.path.join(target_root, "usr/bin/gnome-shell"))


def _target_has_plasma_session(target_root):
    return (
        os.path.isfile(os.path.join(target_root, "usr/bin/startplasma-wayland"))
        or os.path.isfile(os.path.join(target_root, "usr/bin/startplasma-x11"))
    )


def _target_display_manager_basename(target_root):
    """Basename of the unit display-manager.service points at (e.g. plasmalogin.service)."""
    link_path = os.path.join(target_root, "etc/systemd/system/display-manager.service")
    try:
        if os.path.islink(link_path):
            return os.path.basename(os.readlink(link_path))
    except OSError:
        pass
    return None


def _target_plasma_oobe_display_manager_kind(target_root, progress_callback=None):
    """Return 'plasmalogin' or 'sddm' for plasma-setup autologin, or None if neither applies.

    Upstream plasma-setup-bootutil only uses plasmalogin.conf.d when systemd
    GetUnitFileState(plasmalogin.service) equals the string 'enabled'. When the
    DM is selected via display-manager.service while the unit file state is
    static or indirect, bootutil writes SDDM autologin instead even though
    Plasma Login Manager is what starts, so OOBE never autologins.
    """
    base = _target_display_manager_basename(target_root) or ""
    low = base.lower()
    if "plasmalogin" in low or "plasma-login" in low:
        return "plasmalogin"
    if "sddm" in low:
        return "sddm"
    if "gdm" in low or "lightdm" in low:
        return None

    ok_p, _, out_p = _run_command(
        ["systemctl", "--root", target_root, "is-enabled", "plasmalogin.service"],
        "is-enabled plasmalogin.service (install root)",
        progress_callback,
        timeout=20,
    )
    if ok_p and (out_p or "").strip() == "enabled":
        return "plasmalogin"

    ok_s, _, out_s = _run_command(
        ["systemctl", "--root", target_root, "is-enabled", "sddm.service"],
        "is-enabled sddm.service (install root)",
        progress_callback,
        timeout=20,
    )
    if ok_s and (out_s or "").strip() == "enabled":
        return "sddm"

    for wants_name in ("graphical.target.wants", "multi-user.target.wants"):
        wants = os.path.join(target_root, "etc/systemd/system", wants_name)
        if os.path.lexists(os.path.join(wants, "plasmalogin.service")):
            return "plasmalogin"
        if os.path.lexists(os.path.join(wants, "sddm.service")):
            return "sddm"

    if os.path.isfile(
        os.path.join(target_root, "usr/lib/systemd/system/plasmalogin.service")
    ) or os.path.isfile(os.path.join(target_root, "lib/systemd/system/plasmalogin.service")):
        return "plasmalogin"
    if os.path.isfile(
        os.path.join(target_root, "usr/lib/systemd/system/sddm.service")
    ) or os.path.isfile(os.path.join(target_root, "lib/systemd/system/sddm.service")):
        return "sddm"
    return None


_PLASMA_SETUP_AUTOLOGIN_SNIPPET = (
    "[Autologin]\n"
    "User=plasma-setup\n"
    "Session=plasma\n"
)


def _remove_autologin_sections_from_ini_text(text):
    """
    Remove any [Autologin] sections from an INI-like file.

    Keeps all other sections intact. If [Autologin] is the last section,
    it will be removed through end-of-file.
    """
    lines = text.splitlines(keepends=True)
    out = []
    in_autologin = False

    for line in lines:
        stripped = line.strip()
        if not in_autologin:
            if stripped.lower() == "[autologin]":
                in_autologin = True
                continue
            out.append(line)
            continue

        # We are currently skipping the [Autologin] section until the next section header.
        # Section headers look like [Something]
        if stripped.startswith("[") and stripped.endswith("]") and stripped.lower() != "[autologin]":
            in_autologin = False
            out.append(line)
        else:
            continue

    return "".join(out)


def purge_plasmalogin_autologin_configs(target_root, progress_callback=None):
    """Remove stale Plasma Login autologin config copied from the live ISO."""
    conf_main = os.path.join(target_root, "etc/plasmalogin.conf")
    conf_d = os.path.join(target_root, "etc/plasmalogin.conf.d")

    def _process_file(path):
        if not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                original = f.read()
            updated = _remove_autologin_sections_from_ini_text(original)
            if updated == original:
                return
            if not updated.strip():
                _run_command(
                    ["rm", "-f", path],
                    f"Remove empty plasmalogin config {path}",
                    progress_callback,
                    timeout=10,
                )
                return
            write_file_as_root(path, updated, progress_callback)
        except Exception as e:
            print(f"Warning: Failed to purge plasmalogin autologin from {path}: {e}")

    _process_file(conf_main)

    try:
        if os.path.isdir(conf_d):
            for name in os.listdir(conf_d):
                if not name.endswith(".conf"):
                    continue
                _process_file(os.path.join(conf_d, name))
    except Exception as e:
        print(f"Warning: Failed to purge plasmalogin.conf.d: {e}")


def write_plasma_setup_display_manager_autologin(target_root, progress_callback=None):
    """Write the same autologin drop-in as KDE plasma-setup-bootutil for the real default DM."""
    # If the live ISO left behind a plasmalogin autologin for a live user,
    # it can mess with the first-boot flow. Remove that junk first.
    purge_plasmalogin_autologin_configs(target_root, progress_callback=progress_callback)

    dm_kind = _target_plasma_oobe_display_manager_kind(target_root, progress_callback)
    if dm_kind is None:
        print(
            "  Skipping plasma-setup DM autologin drop-in "
            "(no plasmalogin or SDDM default detected)."
        )
        return True, ""

    sddm_path = os.path.join(target_root, "etc/sddm.conf.d/99-plasma-setup.conf")
    pl_path = os.path.join(target_root, "etc/plasmalogin.conf.d/99-plasma-setup.conf")
    if dm_kind == "plasmalogin":
        inst_path, stale_path = pl_path, sddm_path
    else:
        inst_path, stale_path = sddm_path, pl_path

    if not write_file_as_root(inst_path, _PLASMA_SETUP_AUTOLOGIN_SNIPPET, progress_callback):
        return False, f"Could not write plasma-setup autologin at {inst_path}"

    print(f"  Wrote plasma-setup autologin for {dm_kind} at {inst_path}")

    _run_command(
        ["rm", "-f", stale_path],
        f"Remove stale plasma-setup autologin {stale_path}",
        progress_callback,
        timeout=10,
    )
    return True, ""


def remove_live_users_and_configure_oobe(target_root, install_user_created=False, install_username=None, progress_callback=None, btrfs_subvolumes=False):
    """Remove live-environment users from the target and configure first-boot behavior.

    - Removes users in LIVE_USERNAMES (e.g. liveuser) so the system does not boot to them.
    - On GNOME installs only: if install_user_created, write gnome-initial-setup-done so GDM
      skips duplicate account setup (installer already collected user).
    - On KDE Plasma installs: do not write those markers so Plasma Welcome and first-session
      onboarding can still run after first login.
    """
    if progress_callback:
        progress_callback("Removing live users and configuring first boot...", None)
    print("Removing live users from target system...")
    passwd_path = os.path.join(target_root, "etc/passwd")
    if not os.path.exists(passwd_path):
        print("  No /etc/passwd in target, skipping live user removal.")
        return True, ""
    existing = set()
    try:
        with open(passwd_path, "r") as f:
            for line in f:
                name = line.split(":")[0].strip()
                if name:
                    existing.add(name)
    except Exception as e:
        print(f"Warning: Could not read {passwd_path}: {e}")
        return True, ""

    for username in LIVE_USERNAMES:
        if username not in existing:
            continue
        print(f"  Removing live user: {username}")
        ok, err, _ = _run_in_chroot(
            target_root,
            ["userdel", "-r", "-f", username],
            f"Remove live user {username}",
            progress_callback=progress_callback,
            timeout=30,
        )
        if not ok:
            print(f"Warning: userdel -r -f {username} failed: {err}")
        # Remove AccountService data so GDM does not list this user
        acct_file = os.path.join(target_root, "var/lib/AccountsService/users", username)
        try:
            if os.path.exists(acct_file):
                os.remove(acct_file)
                print(f"  Removed AccountService data for {username}")
        except Exception as e:
            print(f"Warning: Could not remove {acct_file}: {e}")

    if install_user_created and install_username and _target_has_gnome_shell(target_root) and not _target_has_plasma_session(target_root):
        user_home = os.path.join(target_root, "home", install_username)
        marker_dir = os.path.join(user_home, ".config")
        marker_file = os.path.join(marker_dir, "gnome-initial-setup-done")
        try:
            os.makedirs(marker_dir, exist_ok=True)
            with open(marker_file, "w") as f:
                f.write("")
            print(f"  Created GNOME OOBE-done marker for {install_username}")
        except Exception as e:
            print(f"Warning: Could not create OOBE marker: {e}")
        var_lib = os.path.join(target_root, "var/lib")
        gis_done = os.path.join(var_lib, "gnome-initial-setup-done")
        try:
            os.makedirs(var_lib, exist_ok=True)
            with open(gis_done, "w") as f:
                f.write("")
            print("  Created system-wide GNOME OOBE-done marker")
        except Exception as e:
            print(f"Warning: Could not create {gis_done}: {e}")
    elif install_user_created and install_username and _target_has_plasma_session(target_root):
        print("  Plasma session detected, skipping GNOME OOBE markers (Plasma Setup handles first boot)")

    print("Live user removal and OOBE configuration complete.")
    return True, ""


def configure_plasma_setup_oobe(target_root, progress_callback=None):
    """Enable KDE first-boot OOBE service robustly.

    Different Plasma snapshots/images may ship either:
    - plasma-setup.service
    - kde-initial-system-setup.service
    """
    candidate_units = ["plasma-setup.service", "kde-initial-system-setup.service"]
    unit_name = None
    for cand in candidate_units:
        cand_paths = [
            os.path.join(target_root, "usr/lib/systemd/system", cand),
            os.path.join(target_root, "lib/systemd/system", cand),
        ]
        if any(os.path.isfile(p) for p in cand_paths):
            unit_name = cand
            break
    if not unit_name:
        return (
            False,
            "No Plasma OOBE systemd unit found (plasma-setup.service or kde-initial-system-setup.service). "
            "Add plasma-setup to the image.",
        )

    done_markers = [
        os.path.join(target_root, "etc/plasma-setup-done"),
        os.path.join(target_root, "etc/kde-initial-system-setup-done"),
    ]

    if progress_callback:
        progress_callback("Configuring Plasma Setup (first boot OOBE)...", None)

    for marker in done_markers:
        _run_command(
            ["rm", "-f", marker],
            f"Remove OOBE done marker {marker}",
            progress_callback,
            timeout=10,
        )
        try:
            if os.path.exists(marker):
                os.remove(marker)
        except Exception:
            pass
        if os.path.exists(marker):
            return False, f"Could not remove OOBE done marker {marker}"

    # Plasma session and login stack treat this empty file as "initial setup" mode.
    init_mode_path = os.path.join(target_root, "var/lib/plasma-setup-init-mode")
    if not write_file_as_root(init_mode_path, "", progress_callback):
        return False, f"Could not create {init_mode_path}"
    print(f"  Created plasma-setup init mode marker {init_mode_path}")

    # Unmask if image masked the service.
    masked_path = os.path.join(target_root, "etc/systemd/system", unit_name)
    try:
        if os.path.islink(masked_path) and os.readlink(masked_path) == "/dev/null":
            _run_command(["rm", "-f", masked_path], f"Unmask {unit_name}", progress_callback, timeout=10)
    except Exception:
        pass

    ok, err, _ = _run_command(
        ["systemctl", "--root", target_root, "enable", unit_name],
        f"Enable {unit_name} for first-boot OOBE",
        progress_callback,
        timeout=60,
    )
    if not ok:
        return False, err or f"systemctl enable {unit_name} failed"

    # Upstream kde-initial-system-setup.service uses:
    #   Before=display-manager.service
    #   WantedBy=multi-user.target
    # It must be pulled in by multi-user.target so it runs before SDDM.
    wants_dir = os.path.join(target_root, "etc/systemd/system/multi-user.target.wants")
    ensure_directory(wants_dir, progress_callback)
    link_path = os.path.join(wants_dir, unit_name)
    if not os.path.exists(link_path):
        unit_source = f"/usr/lib/systemd/system/{unit_name}"
        _run_command(
            ["ln", "-s", unit_source, link_path],
            f"Create graphical.target wants symlink for {unit_name}",
            progress_callback,
            timeout=10,
        )

    print(f"  {unit_name} enabled for Plasma Setup OOBE on first boot.")

    autologin_ok, autologin_err = write_plasma_setup_display_manager_autologin(
        target_root, progress_callback
    )
    if not autologin_ok:
        return False, autologin_err or "plasma-setup display manager autologin failed"

    return True, ""


# --- Package Installation ---

def setup_repositories(target_root, repositories, progress_callback=None):
    """Setup additional repositories in the target system."""
    if not repositories:
        print("No additional repositories to setup.")
        return True, ""
    
    print(f"Setting up {len(repositories)} additional repositories...")
    errors = []
    
    for repo in repositories:
        repo_id = repo.get("id", "unknown")
        repo_name = repo.get("name", repo_id)
        repo_url = repo.get("url", "")
        
        if not repo_url:
            err_msg = f"Repository {repo_id} has no URL configured"
            print(f"Warning: {err_msg}")
            errors.append(err_msg)
            continue
        
        print(f"Setting up repository: {repo_name} ({repo_id})")
        if progress_callback:
            progress_callback(f"Setting up repository: {repo_name}...", None)
        
        # Handle different repository types
        if repo_id == "flathub":
            # Flathub is handled by Flatpak setup, skip here
            continue
        elif repo_url.endswith(".repo"):
            # DNF repository file
            repo_cmd = ["dnf", "config-manager", "--add-repo", repo_url, f"--installroot={target_root}"]
        elif repo_url.endswith(".rpm"):
            # RPM package containing repository configuration
            repo_cmd = ["dnf", "install", "-y", repo_url, f"--installroot={target_root}"]
        else:
            # Generic repository URL - create repo file manually
            repo_file_path = os.path.join(target_root, f"etc/yum.repos.d/{repo_id}.repo")
            try:
                os.makedirs(os.path.dirname(repo_file_path), exist_ok=True)
                with open(repo_file_path, 'w') as f:
                    f.write(f"""[{repo_id}]
name={repo_name}
baseurl={repo_url}
enabled=1
gpgcheck=0
""")
                print(f"Created repository file: {repo_file_path}")
                continue
            except Exception as e:
                err_msg = f"Failed to create repository file for {repo_id}: {e}"
                print(f"ERROR: {err_msg}")
                errors.append(err_msg)
                continue
        
        # Execute repository setup command
        success, err, _ = _run_command(repo_cmd, f"Setup repository {repo_name}", progress_callback, timeout=120)
        if not success:
            err_msg = f"Failed to setup repository {repo_name}: {err}"
            print(f"ERROR: {err_msg}")
            errors.append(err_msg)
        else:
            print(f"Successfully setup repository: {repo_name}")
    
    final_error = "\n".join(errors) if errors else ""
    return len(errors) == 0, final_error

def install_packages_enhanced(target_root, package_config, progress_callback=None):
    """Enhanced package installation with custom repositories and package selection.
    
    package_config should contain:
    - packages: list of package names to install
    - repositories: list of additional repositories to setup
    - flatpak_enabled: whether to install and setup Flatpak
    - flatpak_packages: list of flatpak package IDs to install
    - minimal_install: whether to perform minimal installation
    """
    
    print("Starting enhanced package installation...")
    
    # Get configuration
    packages = package_config.get("packages", [])
    repositories = package_config.get("repositories", [])
    flatpak_enabled = package_config.get("flatpak_enabled", True)
    flatpak_packages = package_config.get("flatpak_packages", [])
    minimal_install = package_config.get("minimal_install", False)
    keep_cache = package_config.get("keep_cache", True)
    offline_install = package_config.get("offline_install", False)
    
    print(f"Packages to install: {len(packages)}")
    print(f"Additional repositories: {len(repositories)}")
    print(f"Flatpak enabled: {flatpak_enabled}")
    print(f"Flatpak packages to install: {len(flatpak_packages)}")
    print(f"Minimal installation: {minimal_install}")
    
    # --- Setup Additional Repositories First ---
    if repositories:
        if offline_install:
            print("Skipping additional repository setup (offline install).")
        else:
            if progress_callback:
                progress_callback("Setting up additional repositories...", 0.1)
            success, err = setup_repositories(target_root, repositories, progress_callback)
            if not success:
                print(f"Warning: Some repositories failed to setup: {err}")
                # Continue anyway, as base installation might still work
    
    # --- Install Packages ---
    if progress_callback:
        progress_callback("Installing packages...", 0.2)
    
    arch = get_host_architecture()
    if minimal_install:
        pkgs = ["@core", "kernel", arch["grub_efi_pkg"]]
        if arch["has_bios"]:
            pkgs.append("grub2-pc")
        packages = pkgs
        print("Minimal installation: using core packages only")
    elif not packages:
        packages = [
            "@core", "kernel",
            arch["grub_efi_pkg"], arch["grub_efi_modules_pkg"], "efibootmgr",
            "grub2-common", "grub2-tools",
            arch["shim_pkg"], "shim", "efitools",
            "linux-firmware",
            "bash-completion", "dnf-utils"
        ]
        if arch["has_bios"]:
            packages.insert(packages.index(arch["grub_efi_modules_pkg"]) + 1, "grub2-pc")
        print("Using default package list")
    
    success, err = _install_packages_dnf_impl(
        target_root, packages, progress_callback, keep_cache, cacheonly=offline_install
    )
    if not success:
        return False, err
    
    # --- Setup Flatpak if enabled ---
    if flatpak_enabled:
        if progress_callback:
            progress_callback("Setting up Flatpak...", 0.85)
        
        success, err = setup_flatpak(target_root, progress_callback, offline_install=offline_install)
        if not success:
            print(f"Warning: Flatpak setup failed: {err}")
            # Don't fail the entire installation for Flatpak issues
        
        # --- Install Flatpak packages ---
        if flatpak_packages:
            if progress_callback:
                progress_callback("Installing Flatpak applications...", 0.9)
            
            success, err = install_flatpak_packages(target_root, flatpak_packages, progress_callback)
            if not success:
                print(f"Warning: Some Flatpak packages failed to install: {err}")
                # Don't fail the entire installation for Flatpak package issues
    
    if progress_callback:
        progress_callback("Package installation complete.", 1.0)
    
    print("Enhanced package installation completed successfully.")
    return True, ""

missing_install_packages = []


def _note_missing_packages(names):
    for name in names:
        if name and name not in missing_install_packages:
            missing_install_packages.append(name)


def _missing_from_dnf_output(text, requested):
    found = []
    for line in (text or "").splitlines():
        m = re.search(r"(?:No match for argument|Unable to find a match(?:es)?(?: for argument)?):\s*(\S+)", line)
        if not m:
            continue
        name = m.group(1).strip().strip(' \'".,')
        if name not in requested and ("@" + name) in requested:
            name = "@" + name
        if name not in found:
            found.append(name)
    return found


def _install_packages_dnf_impl(target_root, packages, progress_callback=None, keep_cache=True, cacheonly=False):
    """Implementation of DNF package installation with progress tracking.

    cacheonly: pass True when installing without network (dnf -C), using local cache only.
    """
    
    # --- Filter out problematic packages --- 
    filtered_packages = []
    for pkg in packages:
        # Filter out almalinux-* packages that conflict with oreon-*
        if pkg.startswith("almalinux-"):
            print(f"Filtering out conflicting package: {pkg}")
            continue
        if pkg == "centrio-installer":
            print("Filtering out centrio-installer (installer must not be installed on target)")
            continue
        filtered_packages.append(pkg)
    
    packages = filtered_packages
    print(f"Installing {len(packages)} packages after filtering")
    
    # --- Get Release Version --- 
    os_info = get_os_release_info()
    releasever = os_info.get("VERSION_ID")
    if not releasever:
        raise RuntimeError("Could not detect OS VERSION_ID for DNF. Set releasever or fix /etc/os-release.")
    print(f"Using release version: {releasever}")
    
    # WINE and NVIDIA rely on post-install scriptlets for desktop integration
    enable_scriptlets = any(
        p == "wine" or p.startswith("wine-")
        or p.startswith("nvidia-") or p.startswith("kmod-nvidia")
        for p in packages
    )

    # Build DNF command with package exclusions and speed optimizations
    dnf_cmd = ["dnf"]
    if cacheonly:
        dnf_cmd.extend(["-C", "--noplugins"])
    dnf_cmd.extend([
        "install",
        "-y",
        "--skip-unavailable",
        "--nogpgcheck",
        f"--installroot={target_root}",
        f"--releasever={releasever}",
        f"--setopt=install_weak_deps=False",
        "--setopt=max_parallel_downloads=10",
        "--setopt=fastestmirror=False" if cacheonly else "--setopt=fastestmirror=True",
        "--exclude=redhat-flatpak-repo", 
        "--exclude=almalinux-*",
        "--exclude=steam",
        "--exclude=lutris",
        "--exclude=libreoffice*",
        "--exclude=oreon-*",
        "--exclude=centrio-installer",
        "--setopt=installonly_limit=3",
        "--setopt=keepcache=1" if keep_cache else "--setopt=keepcache=0",
    ])
    if not enable_scriptlets:
        dnf_cmd.append("--setopt=tsflags=noscripts")  # Skip problematic scriptlets
    else:
        print("Wine/NVIDIA detected in package set: running DNF with scriptlets enabled.")
    
    if not keep_cache:
        dnf_cmd.append("--setopt=keepcache=0")
    
    dnf_cmd.extend(packages)

    # DNF requires root; use sudo when not already root (same as _run_command)
    if os.geteuid() != 0:
        dnf_cmd = ["sudo"] + dnf_cmd
    print(f"Executing DNF installation: {' '.join(shlex.quote(c) for c in dnf_cmd[:10])}... ({len(packages)} packages)")
    if progress_callback:
        progress_callback("Starting DNF package installation...", 0.0)
        
    # --- Execute DNF and Stream Output --- 
    process = None
    stderr_output = ""
    stdout_lines = []
    try:
        process = subprocess.Popen(
            dnf_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1
        )

        # Progress tracking patterns
        download_progress_re = re.compile(r"^Downloading Packages:.*?\[\s*(\d+)%\]")
        install_progress_re = re.compile(r"^(Installing|Updating|Upgrading|Cleanup|Verifying)\s*:.*?\s+(\d+)/(\d+)\s*$")
        total_packages_re = re.compile(r"Total download size:.*Installed size:.* Package count: (\d+)")

        total_packages = 0
        packages_processed = 0
        current_phase = "Initializing"
        last_fraction = 0.0
        
        # Read stdout line by line
        if process.stdout is not None:
            for line in iter(process.stdout.readline, ''):
                line_strip = line.strip()
                stdout_lines.append(line_strip)
                if not line_strip:
                    continue
                
                # Phase detection
                if "Downloading Packages" in line_strip:
                    current_phase = "Downloading"
                elif "Running transaction check" in line_strip:
                    current_phase = "Checking Transaction"
                elif "Running transaction test" in line_strip:
                    current_phase = "Testing Transaction"
                elif "Running transaction" in line_strip:
                    current_phase = "Running Transaction"
                elif line_strip.startswith("Installing") or line_strip.startswith("Updating"):
                    current_phase = "Installing"
                elif line_strip.startswith("Running scriptlet"):
                    current_phase = "Running Scriptlets"
                elif line_strip.startswith("Verifying"):
                    current_phase = "Verifying"
                elif line_strip.startswith("Installed:"):
                    current_phase = "Finalizing Installation"
                elif line_strip.startswith("Complete!"):
                    current_phase = "Complete"

                # Progress parsing
                fraction = last_fraction
                message = f"DNF: {current_phase}..."
                
                # Total package count
                match_total = total_packages_re.search(line_strip)
                if match_total:
                    total_packages = int(match_total.group(1))
                    print(f"Detected total package count: {total_packages}")

                # Download progress
                match_dl = download_progress_re.search(line_strip)
                if match_dl:
                    download_percent = int(match_dl.group(1))
                    fraction = 0.0 + (download_percent / 100.0) * 0.30
                    message = f"DNF: Downloading ({download_percent}%)..."
                     
                # Installation progress
                match_install = install_progress_re.search(line_strip)
                if match_install:
                    current_phase = match_install.group(1)
                    packages_processed = int(match_install.group(2))
                    total_packages_from_line = int(match_install.group(3))
                    
                    if total_packages_from_line > total_packages:
                        total_packages = total_packages_from_line
                    
                    if total_packages > 0:
                        phase_progress = packages_processed / total_packages
                        if current_phase in ["Installing", "Updating", "Upgrading"]:
                            fraction = 0.30 + phase_progress * 0.60
                        elif current_phase == "Verifying":
                            fraction = 0.90 + phase_progress * 0.05
                        elif current_phase == "Cleanup":
                            fraction = 0.95 + phase_progress * 0.05
                        message = f"DNF: {current_phase} ({packages_processed}/{total_packages})..."
                    else:
                        message = f"DNF: {current_phase} (package {packages_processed})..."
                        fraction = 0.30

                # Clamp fraction
                fraction = max(0.0, min(fraction, 0.99))
                last_fraction = fraction
                
                if progress_callback:
                    progress_callback(message, fraction)

                # Check if process exited
                if process.poll() is not None:
                    print("DNF process completed while reading output.")
                    break
        else:
            raise RuntimeError("process.stdout is None; cannot read DNF output")
                
        # Wait for process completion
        process.stdout.close()
        return_code = process.wait(timeout=60)
        
        # Read stderr
        if process.stderr:
            stderr_output = process.stderr.read()
            process.stderr.close()
        
        dnf_output = "\n".join(stdout_lines) + "\n" + (stderr_output or "")
        _note_missing_packages(_missing_from_dnf_output(dnf_output, packages))

        if return_code != 0:
            stderr_text = stderr_output.strip() if stderr_output else ""
            
            # Check for specific error types
            if "no match for group package" in stderr_text.lower():
                error_msg = f"DNF installation failed: Group package not found. This may be due to missing repositories or package groups. Error: {stderr_text}"
            elif "prein scriptlet" in stderr_text.lower():
                error_msg = f"DNF installation failed: PREIN scriptlet error. This may be due to package conflicts. Error: {stderr_text}"
            elif "conflicts" in stderr_text.lower():
                error_msg = f"DNF installation failed: Package conflicts detected. Error: {stderr_text}"
            else:
                error_msg = f"DNF installation failed (rc={return_code}). Stderr:\n{stderr_text}"
            
            print(f"ERROR: {error_msg}")
            if progress_callback:
                progress_callback(error_msg, last_fraction)
            return False, error_msg
        else:
            print("SUCCESS: DNF package installation completed.")
            if progress_callback:
                progress_callback("DNF package installation completed successfully.", 0.8)
            return True, ""
            
    except FileNotFoundError:
        err = "Command not found: dnf. Cannot install packages."
        print(f"ERROR: {err}")
        if progress_callback:
            progress_callback(err, 0.0)
        return False, err
    except subprocess.TimeoutExpired:
        err = "Timeout expired during DNF execution."
        print(f"ERROR: {err}")
        if process:
            process.kill()
        if progress_callback:
            progress_callback(err, last_fraction)
        return False, err
    except Exception as e:
        err = f"Unexpected error during DNF execution: {e}\nStderr: {stderr_output}"
        print(f"ERROR: {err}")
        if process:
            process.kill()
        if progress_callback:
            progress_callback(err, last_fraction)
        return False, err
    finally:
        if process:
            if process.stdout and not process.stdout.closed:
                process.stdout.close()
            if process.stderr and not process.stderr.closed:
                process.stderr.close()

def setup_flatpak(target_root, progress_callback=None, offline_install=False):
    """Setup Flatpak and add Flathub repository in the target system."""
    print("Setting up Flatpak...")
    
    if progress_callback:
        progress_callback("Installing Flatpak...", 0.0)
    
    # Install Flatpak packages (should already be installed by package selection)
    flatpak_packages = ["flatpak", "xdg-desktop-portal", "xdg-desktop-portal-gtk"]
    
    # Ensure Flatpak is installed
    for package in flatpak_packages:
        check_cmd = ["rpm", "-q", package, f"--root={target_root}"]
        result = subprocess.run(check_cmd, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            print(f"Package {package} not found, installing...")
            install_cmd = ["dnf", "install", "-y", package, f"--installroot={target_root}"]
            if offline_install:
                install_cmd = ["dnf", "-C", "--noplugins", "install", "-y", package, f"--installroot={target_root}"]
            success, err, _ = _run_command(install_cmd, f"Install {package}", progress_callback, timeout=300)
            if not success:
                return False, f"Failed to install {package}: {err}"
    
    if offline_install:
        print("Offline install: Flatpak RPMs only, skipping Flathub.")
        print("Flatpak setup completed successfully.")
        return True, ""

    if progress_callback:
        progress_callback("Adding Flathub repository...", 0.5)
    
    # Add Flathub repository
    flathub_cmd = [
        "flatpak", "remote-add", "--if-not-exists", "flathub", 
        "https://dl.flathub.org/repo/flathub.flatpakrepo"
    ]
    
    success, err, _ = _run_in_chroot(target_root, flathub_cmd, "Add Flathub repository", progress_callback, timeout=60)
    if not success:
        return False, f"Failed to add Flathub repository: {err}"
    # Refresh Flatpak metadata so GNOME Software sees Flathub apps without re-login
    try:
        _run_in_chroot(target_root, ["flatpak", "update", "--system", "-y"], "Refresh Flatpak metadata", progress_callback, timeout=120)
    except Exception:
        pass

    # Enable Flatpak user installations
    if progress_callback:
        progress_callback("Configuring Flatpak...", 0.8)
    
    # Create systemd user service directory
    systemd_user_dir = os.path.join(target_root, "etc/systemd/user/default.target.wants")
    try:
        os.makedirs(systemd_user_dir, exist_ok=True)
    except Exception as e:
        print(f"Warning: Failed to create systemd user directory: {e}")
    
    print("Flatpak setup completed successfully.")
    return True, ""

def install_flatpak_packages(target_root, flatpak_packages, progress_callback=None):
    """Install Flatpak packages in the target system."""
    if not flatpak_packages:
        print("No Flatpak packages to install.")
        return True, ""
    
    print(f"Installing {len(flatpak_packages)} Flatpak packages...")
    errors = []
    
    for i, package in enumerate(flatpak_packages):
        if progress_callback:
            progress = i / len(flatpak_packages)
            progress_callback(f"Installing Flatpak package: {package}...", progress)
        
        print(f"Installing Flatpak package: {package}")
        
        # Install flatpak package system-wide
        install_cmd = [
            "flatpak", "install", "-y", "--system", "flathub", package
        ]
        
        success, err, out = _run_in_chroot(target_root, install_cmd, f"Install Flatpak {package}", progress_callback, timeout=300)
        if not success:
            detail = f"{err or ''}\n{out or ''}".lower()
            if any(t in detail for t in ("can't find ref", "no remote refs found", "nothing matches", "not found")):
                _note_missing_packages([package])
            err_msg = f"Failed to install Flatpak package {package}: {err}"
            print(f"ERROR: {err_msg}")
            errors.append(err_msg)
        else:
            print(f"Successfully installed Flatpak package: {package}")
    
    final_error = "\n".join(errors) if errors else ""
    success = len(errors) == 0
    
    if success:
        print("All Flatpak packages installed successfully.")
    else:
        print(f"Flatpak installation completed with {len(errors)} errors.")
    
    return success, final_error

# Keep the original function for backward compatibility
def install_packages_dnf(target_root, progress_callback=None):
    """Legacy function - installs base packages using DNF --installroot."""
    
    arch = get_host_architecture()
    base_pkgs = ["@core", "kernel", arch["grub_efi_pkg"], arch["grub_efi_modules_pkg"], "efibootmgr",
                 "grub2-common", "grub2-tools", arch["shim_pkg"], "shim", "efitools", "linux-firmware",
                 "bash-completion", "dnf-utils"]
    if arch["has_bios"]:
        base_pkgs.insert(base_pkgs.index(arch["grub_efi_modules_pkg"]) + 1, "grub2-pc")
    package_config = {
        "packages": base_pkgs,
        "repositories": [],
        "flatpak_enabled": False,
        "minimal_install": False,
        "keep_cache": False
    }
    
    return install_packages_enhanced(target_root, package_config, progress_callback)

# --- Bootloader Installation ---
# Installation logic is in install_logic.py

def install_bootloader_in_container(target_root, primary_disk, efi_partition_device, progress_callback=None, boot_partition_device=None, offline_install=False, dual_boot=False, preserve_efi=False):
    """Installs GRUB2 for UEFI or legacy BIOS. Delegates to install_logic.
    When boot_partition_device is set (separate /boot), GRUB uses that partition for config/kernel."""
    from install_logic import install_bootloader
    return install_bootloader(
        target_root, primary_disk, efi_partition_device, progress_callback, boot_partition_device,
        offline_install=offline_install,
        dual_boot=dual_boot,
        preserve_efi=preserve_efi,
    )


def regenerate_grub_cfg_in_chroot(target_root, progress_callback=None):
    """Run grub2-mkconfig in chroot so grub-btrfs snapshot entries are in the menu. Call after bootloader install when BTRFS+snapper is used."""
    _DBUS_UNSET = ["DBUS_SESSION_BUS_ADDRESS", "DBUS_SYSTEM_BUS_ADDRESS"]
    ok, err, _ = _run_in_chroot(
        target_root,
        ["grub2-mkconfig", "-o", "/boot/grub2/grub.cfg"],
        "Regenerate GRUB config (grub-btrfs snapshot entries)",
        progress_callback,
        timeout=60,
        env_unset=_DBUS_UNSET,
    )
    return ok, err or "grub2-mkconfig failed"



def cleanup_efi_mount(target_root):
    """Clean up the EFI mount after bootloader installation is complete."""
    efi_mount_point = os.path.join(target_root, "boot/efi")
    
    if os.path.ismount(efi_mount_point):
        print(f"Cleaning up EFI mount: {efi_mount_point}")
        try:
            subprocess.run(["sync"], check=False, timeout=5)
            umount_cmd = ["umount", efi_mount_point]
            result = subprocess.run(umount_cmd, capture_output=True, text=True, check=True, timeout=30)
            print(f"Successfully unmounted EFI partition: {efi_mount_point}")
        except subprocess.CalledProcessError as e:
            print(f"Warning: Failed to unmount EFI partition {efi_mount_point}: {e.stderr.strip()}")
            try:
                lazy_umount_cmd = ["umount", "-l", efi_mount_point]
                subprocess.run(lazy_umount_cmd, capture_output=True, text=True, check=True, timeout=15)
                print(f"Lazy unmount successful for EFI partition: {efi_mount_point}")
            except Exception as lazy_e:
                print(f"Warning: Lazy unmount also failed for EFI partition: {lazy_e}")
        except Exception as e:
            print(f"Warning: Error during EFI mount cleanup: {e}")
    else:
        print(f"EFI partition not mounted, no cleanup needed: {efi_mount_point}")

# --- Service Management Helpers --- 
def _manage_service(action, service_name):
    """Helper to start or stop a systemd service."""
    if action not in ["start", "stop"]:
        return False, f"Invalid service action: {action}"
    
    cmd = ["systemctl", action, service_name]
    # Use _run_command, assumes root check handled there
    success, err, _ = _run_command(cmd, f"{action.capitalize()} service {service_name}")
    if not success:
         print(f"Warning: Failed to {action} service {service_name}: {err}")
         # Don't make this fatal? Might prevent cleanup.
         # return False, err 
    return success, err

def _stop_service(service_name):
    print(f"Attempting to stop service: {service_name}...")
    return _manage_service("stop", service_name)

def _start_service(service_name):
    print(f"Attempting to start service: {service_name}...")
    return _manage_service("start", service_name)


def _purge_installer_desktop_artifacts(root="/", progress_callback=None):
    """Remove installer launcher leftovers under root (target or live).

    livesys-scripts can rename liveinst.desktop to anaconda.desktop, and copies
    often land under Desktop/ and /etc/skel so they would resurface for new users.
    """
    root = root or "/"
    is_host = root in ("/", "")
    names = (
        "liveinst.desktop",
        "anaconda.desktop",
        "org.fedoraproject.AnacondaInstaller.desktop",
    )
    app_dirs = [
        "usr/share/applications",
        "usr/local/share/applications",
        "etc/xdg/autostart",
        "usr/share/applications/kde",
        "usr/share/applications/kde4",
    ]
    desktop_dirs = [
        "etc/skel/Desktop",
        "etc/skel/.local/share/applications",
    ]
    for username in LIVE_USERNAMES:
        desktop_dirs.append(f"home/{username}/Desktop")
        desktop_dirs.append(f"home/{username}/.local/share/applications")

    removed = []

    def _abs(rel):
        if is_host:
            return "/" + rel.lstrip("/")
        return os.path.join(root, rel)

    for subdir in app_dirs + desktop_dirs:
        for name in names:
            path = _abs(os.path.join(subdir, name))
            ok, err, _ = _run_command(
                ["rm", "-f", path],
                f"Remove installer desktop {path}",
                progress_callback,
                timeout=5,
            )
            if ok:
                removed.append(path)
            elif err and "No such file" not in err and "cannot remove" not in (err or "").lower():
                print(f"Warning: Could not remove {path}: {err}")

    # Catch renamed/copied launchers that still point at Centrio / liveinst
    scan_roots = [_abs(d) for d in app_dirs + desktop_dirs]
    for scan in scan_roots:
        ok_ls, _, ls_out = _run_command(
            ["ls", "-1A", scan],
            f"List installer scan dir {scan}",
            progress_callback,
            timeout=5,
        )
        if not ok_ls or not ls_out:
            continue
        for entry in [n.strip() for n in ls_out.splitlines() if n.strip()]:
            if not entry.endswith(".desktop"):
                continue
            path = os.path.join(scan, entry)
            ok_c, _, text = _run_command(
                ["cat", path],
                f"Read desktop file {path}",
                progress_callback,
                timeout=5,
            )
            if not ok_c or not text:
                continue
            low = text.lower()
            if (
                "liveinst" in low
                or "/usr/share/centrio" in low
                or "centrio/main.py" in low
                or "name=install oreon" in low
            ):
                ok, err, _ = _run_command(
                    ["rm", "-f", path],
                    f"Remove leftover installer launcher {path}",
                    progress_callback,
                    timeout=5,
                )
                if ok:
                    removed.append(path)

    centrio_app = _abs("usr/share/centrio")
    ok_dir, _, _ = _run_command(
        ["test", "-d", centrio_app],
        f"Check {centrio_app}",
        progress_callback,
        timeout=5,
    )
    if ok_dir:
        ok, err, _ = _run_command(
            ["rm", "-rf", centrio_app],
            f"Remove {centrio_app}",
            progress_callback,
            timeout=30,
        )
        if ok:
            removed.append(centrio_app)
        else:
            print(f"Warning: Could not remove {centrio_app}: {err}")

    for p in removed:
        print(f"Purged installer artifact: {p}")
    return removed


def remove_centrio_installer(offline_install=False):
    """Remove the centrio-installer package and installer desktop files from the live system after successful install."""
    _purge_installer_desktop_artifacts("/", progress_callback=None)
    try:
        if offline_install:
            ok_q, _, _ = _run_command(
                ["rpm", "-q", "centrio-installer"],
                "Query centrio-installer on live system",
                timeout=10,
            )
            if not ok_q:
                print("centrio-installer not installed on live system (nothing to remove)")
                return
            success, err, _ = _run_command(
                ["rpm", "-e", "centrio-installer"],
                "Remove centrio-installer via rpm (offline)",
                timeout=120,
            )
            if not success:
                success, err, _ = _run_command(
                    ["rpm", "-e", "--nodeps", "centrio-installer"],
                    "Remove centrio-installer via rpm --nodeps (offline)",
                    timeout=120,
                )
            if success:
                print("Centrio-installer removed from live system (rpm).")
            else:
                print(f"Could not remove centrio-installer (non-fatal): {err}")
            _purge_installer_desktop_artifacts("/", progress_callback=None)
            return
        success, err, _ = _run_command(
            ["dnf", "remove", "-y", "centrio-installer"],
            "Remove centrio-installer from live system",
            timeout=60
        )
        if success:
            print("Centrio-installer removed from live system.")
        else:
            print(f"Could not remove centrio-installer (non-fatal): {err}")
        _purge_installer_desktop_artifacts("/", progress_callback=None)
    except Exception as e:
        print(f"Could not remove centrio-installer (non-fatal): {e}")


def remove_centrio_installer_from_target(target_root, progress_callback=None, offline_install=False):
    """Remove centrio-installer and all Install Oreon / liveinst launchers from the installed system."""
    if not target_root:
        return
    # Drop the package first so RPM owns fewer leftover paths
    try:
        r = subprocess.run(
            ["rpm", "-q", "centrio-installer", f"--root={target_root}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if r.returncode == 0:
            if offline_install:
                ok, err, _ = _run_command(
                    ["rpm", "-e", "--nodeps", "centrio-installer", f"--root={target_root}"],
                    "Remove centrio-installer from target (rpm)",
                    progress_callback,
                    timeout=120,
                )
            else:
                ok, err, _ = _run_in_chroot(
                    target_root,
                    ["dnf", "remove", "-y", "centrio-installer"],
                    "Remove centrio-installer from target",
                    progress_callback,
                    timeout=180,
                )
                if not ok:
                    ok, err, _ = _run_command(
                        ["rpm", "-e", "--nodeps", "centrio-installer", f"--root={target_root}"],
                        "Remove centrio-installer from target (rpm fallback)",
                        progress_callback,
                        timeout=120,
                    )
            if ok:
                print("Removed centrio-installer package from target")
            else:
                print(f"Warning: Could not remove centrio-installer from target: {err}")
    except Exception as e:
        print(f"Warning: Could not remove centrio-installer from target: {e}")

    _purge_installer_desktop_artifacts(target_root, progress_callback=progress_callback)

def swapoff_on_disk(disk_device, progress_callback=None):
    """Disable swap that is backed by disk_device or its partitions.

    Live environments often turn on swap on a partition of the install target.
    That use does not show up in findmnt, but wipefs fails with EBUSY until swap
    is released. DM-backed swap on LVs for this disk is included.
    """
    if not disk_device or not os.path.exists(disk_device):
        return True, ""

    print(f"Checking for active swap on {disk_device}...")
    if progress_callback:
        progress_callback(f"Releasing swap on {disk_device}...", None)

    on_disk_paths_norm = set()
    try:
        tree_cmd = ["lsblk", "-n", "-o", "PATH", "--paths", disk_device]
        tr = subprocess.run(tree_cmd, capture_output=True, text=True, check=False, timeout=10)
        if tr.returncode == 0:
            for line in tr.stdout.splitlines():
                p = line.strip()
                if not p:
                    continue
                try:
                    on_disk_paths_norm.add(os.path.realpath(p))
                except OSError:
                    on_disk_paths_norm.add(p)
        try:
            on_disk_paths_norm.add(os.path.realpath(disk_device))
        except OSError:
            on_disk_paths_norm.add(disk_device)
    except Exception as e:
        print(f"  Warning: lsblk for swap scan failed ({e}), using disk path only.")
        try:
            on_disk_paths_norm.add(os.path.realpath(disk_device))
        except OSError:
            on_disk_paths_norm.add(disk_device)

    swap_names = []
    try:
        sp = subprocess.run(
            ["swapon", "--show=NAME", "--noheadings"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if sp.returncode == 0 and sp.stdout.strip():
            swap_names = [ln.strip() for ln in sp.stdout.splitlines() if ln.strip()]
        else:
            with open("/proc/swaps", encoding="utf-8") as f:
                lines = f.readlines()
            for i, ln in enumerate(lines):
                if i == 0 and ln.lower().startswith("filename"):
                    continue
                parts = ln.split()
                if parts:
                    swap_names.append(parts[0])
    except FileNotFoundError:
        return True, ""
    except Exception as e:
        print(f"  Warning: could not list active swap: {e}")
        return True, ""

    def _backing_paths_norm(dev):
        try:
            pr = subprocess.run(
                ["lsblk", "-s", "-n", "-o", "PATH", "--paths", dev],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            if pr.returncode != 0:
                return set()
            out = set()
            for line in pr.stdout.splitlines():
                p = line.strip()
                if not p:
                    continue
                try:
                    out.add(os.path.realpath(p))
                except OSError:
                    out.add(p)
            return out
        except Exception:
            return set()

    errors = []
    seen = set()
    for sw in swap_names:
        if not sw or sw in seen:
            continue
        seen.add(sw)
        if "/zram" in sw:
            continue
        try:
            sw_norm = os.path.realpath(sw)
        except OSError:
            sw_norm = sw

        on_this_disk = sw_norm in on_disk_paths_norm
        if not on_this_disk:
            backs = _backing_paths_norm(sw)
            if backs & on_disk_paths_norm:
                on_this_disk = True

        if not on_this_disk:
            continue

        ok, err, _ = _run_command(["swapoff", sw], f"swapoff {sw}", progress_callback, timeout=120)
        if ok:
            print(f"  swapoff {sw} ok")
            time.sleep(0.5)
        else:
            msg = f"swapoff failed for {sw}: {err}"
            print(f"  ERROR: {msg}")
            errors.append(msg)

    return (len(errors) == 0, "\n".join(errors))


def _disk_member_devices(disk_device, progress_callback=None):
    devices = {disk_device}
    ok, _, out = _run_command(
        ["lsblk", "-n", "-o", "PATH", "--raw", disk_device],
        f"List partitions on {disk_device}",
        progress_callback,
        timeout=15,
    )
    if ok:
        for line in (out or "").splitlines():
            path = line.strip()
            if path and path != disk_device:
                devices.add(path)
    return devices


_LVM_DEVICES_CFG = [
    "--config",
    "devices { use_devicesfile = 0 } "
    "global { event_activation = 0 use_lvmlockd = 0 }",
]
_LVM_PROBE = [
    "--nolocking",
    "--readonly",
    "--config",
    "devices { use_devicesfile = 0 } "
    "global { event_activation = 0 use_lvmlockd = 0 }",
]
_LVM_TEARDOWN = [
    "--config",
    "devices { use_devicesfile = 0 } "
    "global { event_activation=0 wait_for_locks=0 use_lvmlockd=0 } "
    "activation { udev_sync = 0 auto_activation_volume_list = [] }",
]
_LVM_NOAUTO = [
    "--config",
    "global { event_activation=0 use_lvmlockd=0 } "
    "activation { auto_activation_volume_list = [] } "
    "devices { use_devicesfile = 0 }",
]


def _sudo_run(args, run_timeout=30):
    cmd = list(args)
    if os.geteuid() != 0:
        cmd = ["sudo", "-n"] + cmd
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=run_timeout,
            start_new_session=True,
        )
    except subprocess.TimeoutExpired:
        return None


_LVM_STRAY = (
    "lvcreate",
    "lvremove",
    "lvchange",
    "vgcreate",
    "vgremove",
    "vgchange",
    "pvcreate",
    "pvremove",
    "dmsetup",
)


def _clear_vg_lock(vg_name):
    if not vg_name:
        return
    for path in glob.glob(f"/run/lock/lvm/V_{vg_name}") + glob.glob(
        f"/run/lock/lvm/V_{vg_name}:*"
    ):
        _sudo_run(["fuser", "-k", path], run_timeout=5)


def _kill_stray_lvm_for_vg(vg_name):
    if not vg_name:
        return
    needle = vg_name.encode("utf-8", "replace")
    mypid = os.getpid()
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == mypid:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        if needle not in raw and b"lvmdevlink" not in raw:
            continue
        parts = raw.split(b"\0")
        if not parts or not parts[0]:
            continue
        base = os.path.basename(parts[0].decode("utf-8", "replace"))
        if base not in _LVM_STRAY and b"lvmdevlink" not in raw:
            continue
        print(f"Killing leftover {base} pid {pid} for VG {vg_name}")
        _sudo_run(["kill", "-9", str(pid)], run_timeout=5)
    _clear_vg_lock(vg_name)


def _vgs_on_disk(disk_device, progress_callback=None):
    vgs = set()
    devices = [
        d
        for d in sorted(_disk_member_devices(disk_device, progress_callback))
        if d and d != disk_device
    ]
    if not devices:
        return vgs
    if progress_callback:
        progress_callback(f"Find VGs on {disk_device}...", None)
    proc = _sudo_run(
        ["pvs", "--noheadings", "-o", "pv_name,vg_name"] + _LVM_PROBE + devices
    )
    if not proc or proc.returncode != 0:
        err = (proc.stderr if proc else "pvs probe failed") or ""
        print(f"Warning: pvs probe failed for {disk_device}: {err.strip()}")
        return vgs
    want = set(devices)
    for line in (proc.stdout or "").splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        pv_name, vg_name = fields[0], fields[1]
        if vg_name and (pv_name in want or os.path.realpath(pv_name) in want):
            vgs.add(vg_name)
    return vgs


def _pvs_on_devices(devices, progress_callback=None):
    found = []
    devices = [d for d in sorted(devices or []) if d]
    if not devices:
        return found
    if progress_callback:
        progress_callback("List PVs on target devices...", None)
    proc = _sudo_run(
        ["pvs", "--noheadings", "-o", "pv_name"] + _LVM_PROBE + devices
    )
    if not proc or proc.returncode != 0:
        return found
    want = set(devices)
    for line in (proc.stdout or "").splitlines():
        pv_name = line.split()[0] if line.split() else ""
        if pv_name and (pv_name in want or os.path.realpath(pv_name) in want):
            found.append(pv_name)
    return found


def _remove_vg_dm_stack(vg_name, progress_callback=None):
    if not vg_name:
        return True, ""
    if progress_callback:
        progress_callback(f"Removing leftover LVM VG {vg_name}...", None)

    _kill_stray_lvm_for_vg(vg_name)
    _sudo_run(["vgchange", "-an"] + _LVM_TEARDOWN + [vg_name])
    _sudo_run(["lvremove", "-ff", "-y"] + _LVM_TEARDOWN + [vg_name])
    _sudo_run(["vgremove", "-ff", "-y"] + _LVM_TEARDOWN + [vg_name])

    proc = _sudo_run(["dmsetup", "ls"])
    maps_out = proc.stdout if proc else ""
    leaf = str(vg_name).replace("-", "--")
    prefix = leaf + "-"
    names = [
        (line.split() or [""])[0]
        for line in (maps_out or "").splitlines()
        if (line.split() or [""])[0] == leaf
        or (line.split() or [""])[0].startswith(prefix)
    ]

    def _remove_priority(name):
        if "-tpool" in name:
            return 1
        if any(token in name for token in ("_tdata", "_tmeta", "-tdata", "-tmeta")):
            return 2
        if "pmspare" in name:
            return 3
        return 0

    for name in sorted(names, key=lambda n: (_remove_priority(n), -len(n), n)):
        mapper = f"/dev/mapper/{name}"
        _umount_one_device(mapper, progress_callback)
        _sudo_run(["fuser", "-k", mapper], run_timeout=5)
        _sudo_run(["dmsetup", "remove", "--force", name], run_timeout=10)
    return True, ""


def scrub_vg_dm_stacks(vg_names, progress_callback=None):
    for vg_name in sorted(set(vg_names or [])):
        if not vg_name:
            continue
        _remove_vg_dm_stack(vg_name, progress_callback)
    return True, ""


def teardown_lvm_on_disk(disk_device, progress_callback=None):
    """Deactivate every VG with a PV on disk_device."""
    if not disk_device:
        return True, "", []
    if progress_callback:
        progress_callback(f"Tearing down LVM on {disk_device}...", None)
    vgs = _vgs_on_disk(disk_device, progress_callback)
    errors = []
    for vg_name in sorted(vgs):
        ok, err = _remove_vg_dm_stack(vg_name, progress_callback)
        if not ok:
            errors.append(err or f"could not deactivate {vg_name}")
    for device in _pvs_on_devices(
        [
            d
            for d in _disk_member_devices(disk_device, progress_callback)
            if d != disk_device
        ],
        progress_callback,
    ):
        _run_command(
            ["pvremove", "-ff", "-y"] + _LVM_NOAUTO + [device],
            f"pvremove {device}",
            progress_callback,
            timeout=30,
        )
        try:
            subprocess.run(
                ["lvmdevices", "--deldev", device],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        except Exception:
            pass
    if errors:
        return False, "\n".join(errors), sorted(vgs)
    return True, "", sorted(vgs)


# --- LVM Deactivation Helper --- 
def _deactivate_lvm_on_disk(disk_device, progress_callback=None):
    """Attempts to find and deactivate LVM VGs associated with a disk and its partitions."""
    ok, err, _vgs = teardown_lvm_on_disk(disk_device, progress_callback)
    if not ok:
        print(f"LVM teardown on {disk_device} failed: {err}")
    return ok, err

# --- Device Mapper Removal Helper --- 
def _remove_dm_mappings(disk_device, progress_callback=None):
    return teardown_lvm_on_disk(disk_device, progress_callback)[:2]


def _disk_member_paths(disk_device):
    paths = set()
    if not disk_device:
        return paths
    try:
        paths.add(os.path.realpath(disk_device))
    except OSError:
        paths.add(disk_device)
    try:
        r = subprocess.run(
            ["lsblk", "-n", "-o", "PATH", "--paths", disk_device],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if r.returncode == 0:
            for line in (r.stdout or "").splitlines():
                p = (line or "").strip()
                if not p:
                    continue
                try:
                    paths.add(os.path.realpath(p))
                except OSError:
                    paths.add(p)
    except Exception:
        pass
    return paths


def _source_on_disk(source, disk_paths):
    if not source or not disk_paths:
        return False
    src = str(source).strip()
    if not src:
        return False
    # findmnt can report "UUID=..." or "/dev/sda3[/root]"
    if src.startswith("UUID=") or src.startswith("PARTUUID=") or src.startswith("LABEL="):
        try:
            r = subprocess.run(
                ["findfs", src],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
            if r.returncode == 0 and (r.stdout or "").strip():
                src = r.stdout.strip()
        except Exception:
            return False
    if "[" in src:
        src = src.split("[", 1)[0]
    try:
        src_r = os.path.realpath(src)
    except OSError:
        src_r = src
    if src_r in disk_paths:
        return True
    # LVM/DM: walk parents via lsblk -s
    try:
        r = subprocess.run(
            ["lsblk", "-s", "-n", "-o", "PATH", "--paths", src_r],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if r.returncode == 0:
            for line in (r.stdout or "").splitlines():
                p = (line or "").strip()
                if not p:
                    continue
                try:
                    if os.path.realpath(p) in disk_paths:
                        return True
                except OSError:
                    if p in disk_paths:
                        return True
    except Exception:
        pass
    return False


def live_root_on_disk(disk_device):
    disk_paths = _disk_member_paths(disk_device)
    try:
        r = subprocess.run(
            ["findmnt", "-n", "-o", "SOURCE", "/"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if r.returncode == 0 and (r.stdout or "").strip():
            return _source_on_disk(r.stdout.strip(), disk_paths)
    except Exception:
        pass
    return False


def umount_mounts_on_disk(disk_device, progress_callback=None):
    """Unmount every filesystem whose source sits on disk_device."""
    if not disk_device:
        return True, ""
    if progress_callback:
        progress_callback(f"Unmounting filesystems on {disk_device}...", None)
    disk_paths = _disk_member_paths(disk_device)
    mounts = []
    try:
        with open("/proc/self/mounts", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 2:
                    continue
                src, tgt = parts[0], parts[1]
                if tgt in ("/", "/proc", "/sys", "/dev", "/run", "/dev/pts", "/dev/shm"):
                    continue
                if _source_on_disk(src, disk_paths):
                    mounts.append((src, tgt))
    except Exception as e:
        return False, f"Could not read mounts: {e}"

    # deepest mounts first
    mounts.sort(key=lambda x: x[1].count("/"), reverse=True)
    errors = []
    for src, tgt in mounts:
        print(f"  Unmounting {tgt} (from {src})")
        ok, err, _ = _run_command(["umount", tgt], f"Unmount {tgt}", progress_callback, timeout=30)
        if ok:
            continue
        ok2, err2, _ = _run_command(
            ["umount", "-l", tgt], f"Lazy unmount {tgt}", progress_callback, timeout=30
        )
        if not ok2:
            errors.append(f"{tgt}: {err2 or err}")
    return (len(errors) == 0), "\n".join(errors)


def reread_partition_table(disk_device, progress_callback=None):
    if not disk_device:
        return True, ""
    if progress_callback:
        progress_callback(f"Rereading partition table on {disk_device}...", None)
    last_err = ""
    for cmd in (
        ["partprobe", disk_device],
        ["blockdev", "--rereadpt", disk_device],
        ["partx", "-u", disk_device],
    ):
        ok, err, _ = _run_command(
            cmd, f"Reread PT ({cmd[0]})", progress_callback, timeout=30
        )
        if ok:
            try:
                subprocess.run(["udevadm", "settle"], check=False, timeout=15)
            except Exception:
                pass
            return True, ""
        last_err = err or last_err
    return False, last_err or "partition table reread failed"


def forget_kernel_partitions(disk_device, progress_callback=None):
    if not disk_device:
        return True, ""
    proc = _sudo_run(["partx", "-d", disk_device], run_timeout=15)
    if proc and proc.returncode != 0:
        print(f"Warning: partx -d {disk_device}: {(proc.stderr or proc.stdout or '').strip()}")
    try:
        subprocess.run(["udevadm", "settle"], check=False, timeout=15)
    except Exception:
        pass
    return True, ""


def disk_is_portable(disk_device):
    name = os.path.basename(os.path.realpath(disk_device or ""))
    if not name:
        return False
    for rel, want in (("removable", "1"), ("device/type", "SD")):
        try:
            with open(f"/sys/block/{name}/{rel}", encoding="utf-8") as fh:
                if fh.read().strip() == want:
                    return True
        except OSError:
            pass
    try:
        r = subprocess.run(
            ["lsblk", "-dn", "-o", "HOTPLUG,TRAN", disk_device],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except Exception:
        return False
    tags = (r.stdout or "").split()
    return "usb" in tags[1:]


def partition_nodes_ready(disk_device, expect_count):
    if not disk_device or not expect_count:
        return False
    prefix = "p" if ("nvme" in disk_device or "mmcblk" in disk_device) else ""
    for i in range(1, int(expect_count) + 1):
        if not os.path.exists(f"{disk_device}{prefix}{i}"):
            return False
    return True


def ensure_partitions_visible(disk_device, expect_count, progress_callback=None, release=True):
    if partition_nodes_ready(disk_device, expect_count):
        return True, ""
    if release:
        release_disk_for_install(disk_device, progress_callback)
    ok, err = reread_partition_table(disk_device, progress_callback)
    if partition_nodes_ready(disk_device, expect_count):
        return True, ""
    return False, err or f"kernel still does not see {expect_count} partitions on {disk_device}"


def table_written_kernel_busy(err_text):
    t = (err_text or "").lower()
    return "unable to inform the kernel" in t or (
        "have been written" in t and "in use" in t
    )


def _dm_leaf_name(name):
    return str(name).replace("-", "--")


def lvm_mapper_path(vg_name, lv_name):
    return f"/dev/mapper/{_dm_leaf_name(vg_name)}-{_dm_leaf_name(lv_name)}"


def purge_stale_vg_dm(vg_name, progress_callback=None):
    if not vg_name:
        return True, ""
    return _remove_vg_dm_stack(vg_name, progress_callback)


def _umount_one_device(device, progress_callback=None):
    if not device:
        return
    targets = []
    try:
        r = subprocess.run(
            ["findmnt", "-nr", "-o", "TARGET", "-S", device],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if r.returncode == 0:
            targets.extend(t.strip() for t in (r.stdout or "").splitlines() if t.strip())
    except Exception:
        pass
    try:
        real = os.path.realpath(device)
    except OSError:
        real = device
    try:
        with open("/proc/self/mounts", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 2:
                    continue
                src, tgt = parts[0], parts[1]
                try:
                    src_r = os.path.realpath(src)
                except OSError:
                    src_r = src
                if src == device or src_r == real:
                    if tgt not in targets:
                        targets.append(tgt)
    except OSError:
        pass
    targets.sort(key=lambda t: t.count("/"), reverse=True)
    for tgt in targets:
        ok, err, _ = _run_command(
            ["umount", tgt], f"Unmount {tgt}", progress_callback, timeout=30
        )
        if ok:
            continue
        _run_command(
            ["umount", "-l", tgt], f"Lazy unmount {tgt}", progress_callback, timeout=30
        )


def _sys_block_name(device):
    if not device:
        return ""
    if device.startswith("dm-") or (
        not device.startswith("/") and os.path.isdir(f"/sys/class/block/{device}")
    ):
        return device
    try:
        real = os.path.realpath(device)
    except OSError:
        real = device
    return os.path.basename(real)


def _dm_sysfs_name(sys_name):
    path = f"/sys/class/block/{sys_name}/dm/name"
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _holder_dm_names(device):
    names = []
    seen = set()

    def walk(sys_name):
        if not sys_name or sys_name in seen:
            return
        seen.add(sys_name)
        hdir = f"/sys/class/block/{sys_name}/holders"
        try:
            holders = os.listdir(hdir)
        except OSError:
            holders = []
        for h in sorted(holders):
            walk(h)
        dm_name = _dm_sysfs_name(sys_name)
        if dm_name:
            names.append(dm_name)

    walk(_sys_block_name(device))
    return names


def _clear_block_holders(device, progress_callback=None):
    if not device:
        return
    if progress_callback:
        progress_callback(f"Dropping holders of {device}...", None)
    for _ in range(12):
        names = _holder_dm_names(device)
        if not names:
            break
        for name in names:
            mapper = f"/dev/mapper/{name}"
            _umount_one_device(mapper, progress_callback)
            _sudo_run(["fuser", "-k", mapper], run_timeout=5)
            _sudo_run(["dmsetup", "remove", "--force", name], run_timeout=10)
        time.sleep(0.2)
    _sudo_run(["pvremove", "-ff", "-y"] + _LVM_NOAUTO + [device], run_timeout=20)
    _sudo_run(["wipefs", "-af", device], run_timeout=20)
    _sudo_run(["lvmdevices", "--deldev", device], run_timeout=20)
    _sudo_run(["pvscan", "--cache"], run_timeout=20)


def release_block_device(device, progress_callback=None):
    if not device:
        return True, ""
    if progress_callback:
        progress_callback(f"Releasing {device}...", None)
    swapoff_on_disk(device, progress_callback)
    _umount_one_device(device, progress_callback)
    _sudo_run(["fuser", "-km", device], run_timeout=10)
    kill_lvm_dev_linkers()
    _clear_block_holders(device, progress_callback)
    _sudo_run(["lvmdevices", "--deldev", device], run_timeout=30)
    return True, ""


def lvm_lv_exists(vg_name, lv_name):
    if not vg_name or not lv_name:
        return False
    if os.path.exists(f"/dev/{vg_name}/{lv_name}") or os.path.exists(
        lvm_mapper_path(vg_name, lv_name)
    ):
        return True
    proc = _sudo_run(
        [
            "lvs",
            "--noheadings",
            "-o",
            "lv_name",
            "--nolocking",
            "--readonly",
        ]
        + _LVM_DEVICES_CFG
        + [f"{vg_name}/{lv_name}"],
        run_timeout=15,
    )
    if not proc or proc.returncode != 0:
        return False
    return lv_name in (proc.stdout or "")


def ensure_lvm_thin_pool_ready(vg_name, pool_name, progress_callback=None, timeout=30):
    if not vg_name or not pool_name:
        return False, "missing vg/pool name"
    full = f"{vg_name}/{pool_name}"
    tpool_name = f"{_dm_leaf_name(vg_name)}-{_dm_leaf_name(pool_name)}-tpool"
    if progress_callback:
        progress_callback(f"Waiting for thin pool {full}...", None)

    def _diag():
        bits = []
        for cmd in (
            ["lvs", "-a", "-o", "+devices,lv_attr,lv_active,pool_lv,segtype"]
            + _LVM_DEVICES_CFG
            + [vg_name],
            ["dmsetup", "ls"],
            ["ls", "-la", "/dev/mapper"],
        ):
            ok, err, out = _run_command(
                cmd, f"diag {' '.join(cmd[:2])}", progress_callback, timeout=15
            )
            body = (out or "").strip()
            if err and not ok:
                body = (body + "\n" + err).strip()
            bits.append(f"$ {' '.join(cmd)}\n{body}")
        return "\n".join(bits)

    def _pool_active(out):
        return "active" in (out or "").lower()

    def _tpool_visible():
        if os.path.exists(f"/dev/mapper/{tpool_name}"):
            return True
        ok_dm, _, dm_out = _run_command(
            ["dmsetup", "info", "-c", "--noheadings", "-o", "name", tpool_name],
            f"dmsetup info {tpool_name}",
            progress_callback,
            timeout=15,
        )
        return bool(ok_dm and tpool_name in (dm_out or ""))

    deadline = time.time() + max(8, int(timeout))
    last_err = ""
    activated_once = False
    while time.time() < deadline:
        ok, err, out = _run_command(
            ["lvs", "--noheadings", "-o", "lv_name,segtype,lv_active"]
            + _LVM_DEVICES_CFG
            + [full],
            f"Check thin pool {full}",
            progress_callback,
            timeout=20,
        )
        if not ok:
            last_err = err or "lvs failed"
            time.sleep(0.2)
            continue

        fields = (out or "").split()
        segtype = fields[1].lower() if len(fields) > 1 else ""
        active_txt = " ".join(fields[2:]) if len(fields) > 2 else ""
        if segtype and segtype != "thin-pool":
            last_err = f"{full} segtype={segtype!r}, want thin-pool"
            time.sleep(0.2)
            continue

        if _pool_active(active_txt) or _tpool_visible():
            return True, ""

        if not activated_once:
            ok_act, err_act, _ = _run_command(
                ["lvchange", "-ay", "--monitor", "n"] + _LVM_DEVICES_CFG + [full],
                f"Activate thin pool {full}",
                progress_callback,
                timeout=45,
            )
            activated_once = True
            if not ok_act:
                err_l = (err_act or "").lower()
                if "used by another device" in err_l:
                    if _tpool_visible():
                        return True, ""
                    ok2, _, out2 = _run_command(
                        ["lvs", "--noheadings", "-o", "lv_active"]
                        + _LVM_DEVICES_CFG
                        + [full],
                        f"Re-check active {full}",
                        progress_callback,
                        timeout=15,
                    )
                    if ok2 and _pool_active(out2):
                        return True, ""
                last_err = err_act or "lvchange failed"
            try:
                subprocess.run(
                    ["udevadm", "settle", "--timeout=5"],
                    check=False,
                    timeout=8,
                )
            except Exception:
                pass
            continue

        last_err = f"thin pool {full} not active yet"
        time.sleep(0.2)

    detail = _diag()
    print(f"ensure_lvm_thin_pool_ready failed for {full}\n{detail}")
    return False, f"thin pool {full} not ready: {last_err}\n{detail}"


def ensure_lvm_lv_ready(vg_name, lv_name, progress_callback=None, timeout=45):
    if not vg_name or not lv_name:
        return False, "missing vg/lv name"
    mapper = lvm_mapper_path(vg_name, lv_name)
    full = f"{vg_name}/{lv_name}"
    if progress_callback:
        progress_callback(f"Activating {full}...", None)

    ok, err, out = _run_command(
        ["lvs", "--noheadings", "-o", "lv_name,lv_active"] + _LVM_DEVICES_CFG + [full],
        f"Check LV {full}",
        progress_callback,
        timeout=30,
    )
    if not ok:
        return False, f"LV {full} was not created: {err}"

    if os.path.exists(mapper) and "active" in (out or "").lower():
        return True, ""

    ok, err, _ = _run_command(
        ["lvchange", "-ay", "--monitor", "n"] + _LVM_DEVICES_CFG + [full],
        f"Activate LV {full}",
        progress_callback,
        timeout=60,
    )
    if not ok:
        if "used by another device" in (err or "").lower() and os.path.exists(mapper):
            return True, ""
        return False, f"Failed to activate {full}: {err}"

    try:
        subprocess.run(["udevadm", "settle", "--timeout=5"], check=False, timeout=8)
    except Exception:
        pass

    deadline = time.time() + max(5, int(timeout))
    while time.time() < deadline:
        if os.path.exists(mapper):
            return True, ""
        ok_dm, _, _ = _run_command(
            ["dmsetup", "info", mapper],
            f"dmsetup info {mapper}",
            progress_callback,
            timeout=10,
        )
        if ok_dm and os.path.exists(mapper):
            return True, ""
        try:
            subprocess.run(["udevadm", "settle", "--timeout=3"], check=False, timeout=5)
        except Exception:
            pass
        time.sleep(0.15)

    bits = []
    for cmd in (
        ["lvs", "-a", "-o", "+devices,lv_attr,lv_active,pool_lv"]
        + _LVM_DEVICES_CFG
        + [vg_name],
        ["dmsetup", "ls"],
        ["ls", "-la", "/dev/mapper"],
    ):
        ok, err, out = _run_command(
            cmd, f"diag {' '.join(cmd[:2])}", progress_callback, timeout=15
        )
        body = (out or "").strip()
        if err and not ok:
            body = (body + "\n" + err).strip()
        bits.append(f"$ {' '.join(cmd)}\n{body}")
    detail = "\n".join(bits)
    print(f"ensure_lvm_lv_ready failed for {full}\n{detail}")
    return False, f"{full} activated but {mapper} never appeared\n{detail}"


def remove_oreon_root_protection(target_root, progress_callback=None):
    pkg = "oreon-root-protection"
    if progress_callback:
        progress_callback(f"Removing {pkg} (non-ext4 root)...", None)
    ok_q, _, _ = _run_command(
        ["rpm", "-q", "--root", target_root, pkg],
        f"Check {pkg}",
        progress_callback,
        timeout=30,
    )
    if not ok_q:
        return True, ""
    ok, err, _ = _run_command(
        ["dnf", "-y", f"--installroot={target_root}", "remove", pkg],
        f"Remove {pkg}",
        progress_callback,
        timeout=300,
    )
    if ok:
        return True, ""
    ok2, err2, _ = _run_command(
        ["rpm", "-e", "--root", target_root, pkg],
        f"rpm -e {pkg}",
        progress_callback,
        timeout=120,
    )
    if ok2:
        return True, ""
    return False, err2 or err or f"failed to remove {pkg}"


def release_disk_for_install(disk_device, progress_callback=None):
    if not disk_device:
        return True, ""
    if live_root_on_disk(disk_device):
        return False, (
            f"Refusing to wipe {disk_device}: the running system root is on this disk."
        )
    if progress_callback:
        progress_callback(f"Releasing {disk_device}...", None)

    kill_lvm_dev_linkers()
    umount_mounts_on_disk(disk_device, progress_callback)
    swapoff_on_disk(disk_device, progress_callback)
    ok, err, teardown_vgs = teardown_lvm_on_disk(disk_device, progress_callback)
    if not ok:
        print(f"Warning: LVM teardown on {disk_device} incomplete: {err}")
    _remove_dm_mappings(disk_device, progress_callback)
    umount_mounts_on_disk(disk_device, progress_callback)

    try:
        members = sorted(_disk_member_paths(disk_device))
        if members:
            subprocess.run(
                ["fuser", "-km"] + members,
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
    except Exception:
        pass

    try:
        subprocess.run(["udevadm", "settle"], check=False, timeout=15)
    except Exception:
        pass
    time.sleep(0.3)
    return True, "", teardown_vgs


# Enhanced GRUB package verification with distribution-specific handling
def verify_grub_packages(target_root, offline_install=False):
    # Detect distribution type and set appropriate package names
    os_info = get_os_release_info(target_root=target_root)
    distro_id = os_info.get("ID", "unknown").lower()
    distro_like = os_info.get("ID_LIKE", "").lower()
    
    print(f"Detected distribution: {distro_id}, like: {distro_like}")
    
    arch = get_host_architecture()
    efi_pkgs = [arch["grub_efi_pkg"], arch["grub_efi_modules_pkg"], "grub2-common", "grub2-tools"]
    if arch["arch"] == "x86_64":
        efi_pkgs.extend(["grub2-tools-efi", "grub2-tools-minimal"])
    if arch["has_bios"]:
        efi_pkgs.insert(2, "grub2-pc")
    # Set package names based on distribution
    if "fedora" in distro_id or "fedora" in distro_like or "oreon" in distro_id or "oreon" in distro_like:
        required_grub_packages = efi_pkgs
    elif "centos" in distro_id or "rhel" in distro_like or "rocky" in distro_like or "almalinux" in distro_like:
        required_grub_packages = efi_pkgs
    elif "ubuntu" in distro_id or "debian" in distro_like:
        if arch["arch"] == "aarch64":
            required_grub_packages = ["grub-efi-arm64", "grub-efi-arm64-bin", "grub-common", "grub2-common"]
        else:
            required_grub_packages = ["grub-efi-amd64", "grub-efi-amd64-bin", "grub-common", "grub2-common", "grub-pc-bin"]
    elif "arch" in distro_id or "archlinux" in distro_like:
        required_grub_packages = [
            "grub",
            "efibootmgr"
        ]
    else:
        return False, f"Unsupported distribution for GRUB: {distro_id}. Supported: Fedora, Oreon, RHEL/CentOS/Rocky/AlmaLinux, Debian/Ubuntu, Arch.", None

    print(f"Checking for GRUB packages: {required_grub_packages}")
    
    missing_packages = []
    for pkg in required_grub_packages:
        check_cmd = ["rpm", "-q", pkg, f"--root={target_root}"]
        try:
            result = subprocess.run(check_cmd, capture_output=True, text=True, check=False, timeout=10)
            if result.returncode != 0:
                # Also check with dpkg for Debian-based systems
                if "ubuntu" in distro_id or "debian" in distro_like:
                    check_cmd = ["dpkg", "-l", pkg, f"--root={target_root}"]
                    result = subprocess.run(check_cmd, capture_output=True, text=True, check=False, timeout=10)
                    if result.returncode != 0:
                        missing_packages.append(pkg)
                else:
                    missing_packages.append(pkg)
            else:
                print(f"Verified package installed: {pkg}")
        except Exception as e:
            print(f"Warning: Could not verify package {pkg}: {e}")
    
    if missing_packages:
        print(f"Missing GRUB packages: {missing_packages}")
        
        # Try to install missing packages (dnf runs inside chroot; no --installroot)
        try:
            print("Attempting to install missing GRUB packages...")
            if "ubuntu" in distro_id or "debian" in distro_like:
                if offline_install:
                    return (
                        False,
                        "Required GRUB packages are missing on the target and apt cannot run offline. "
                        "Use an image that includes GRUB or enable network for this install.",
                        None,
                    )
                install_cmd = ["apt-get", "install", "-y"] + missing_packages
            else:
                # Get releasever from target so repo URLs (e.g. EPEL) resolve. Use major version for RHEL-family.
                releasever = (os_info.get("VERSION_ID") or os_info.get("VERSION") or "").strip()
                if releasever and "." in releasever:
                    releasever = releasever.split(".")[0]
                if not releasever:
                    return False, "Could not detect VERSION_ID for DNF (needed for --releasever). Check target /etc/os-release.", None
                if offline_install:
                    install_cmd = [
                        "dnf", "-C", "--noplugins", "install", "-y",
                        f"--releasever={releasever}",
                    ] + missing_packages
                else:
                    install_cmd = [
                        "dnf", "install", "-y",
                        f"--releasever={releasever}",
                    ] + missing_packages
            
            success, err, stdout = _run_in_chroot(target_root, install_cmd, "Install missing GRUB packages", timeout=300)
            if success:
                print("Successfully installed missing GRUB packages")
            else:
                return False, f"Missing required GRUB packages: {', '.join(missing_packages)}. Error: {err}", None
                
        except Exception as e:
            return False, f"Missing required GRUB packages: {', '.join(missing_packages)}. Could not install: {e}", None
    
    # If we reach here, all packages are verified or successfully installed
    print("All required GRUB packages are verified/installed")
    return True, "", None

# --- Live Environment Copy Functions ---

def _clear_target_root(target_root, progress_callback=None):
    """Clear contents of target root before copy. Avoids merging with leftover content
    (manual partitioning, prior failed install) and prevents .img files at root."""
    try:
        if os.geteuid() != 0:
            ok, _, stdout = _run_command(["ls", "-1", "-A", target_root], "List target root", progress_callback)
            names = [n.strip() for n in (stdout or "").splitlines() if n.strip()]
            ok2, _, mnt_out = _run_command(
                ["findmnt", "-n", "-r", "-o", "TARGET", f"--target={target_root}"],
                "List mounts under target", progress_callback
            )
            mount_points = set(mp.strip() for mp in (mnt_out or "").splitlines() if mp.strip()) if ok2 else set()
        else:
            names = os.listdir(target_root)
            mount_points = None
        for name in names:
            path = os.path.join(target_root, name)
            if mount_points is not None:
                is_mount = path in mount_points
            else:
                is_mount = os.path.ismount(path)
            if is_mount:
                continue
            try:
                if os.geteuid() == 0:
                    if os.path.isdir(path) and not os.path.islink(path):
                        shutil.rmtree(path)
                    else:
                        os.remove(path)
                else:
                    ok, err, _ = _run_command(["rm", "-rf", path], f"Clear {path}", progress_callback)
                    if not ok:
                        print(f"Warning: Could not remove {path}: {err}")
            except OSError as e:
                print(f"Warning: Could not remove {path}: {e}")
        print("Cleared target root before copy")
    except OSError as e:
        print(f"Warning: Could not list/clear target root: {e}")


def _cleanup_installed_root_junk(target_root):
    """Remove leftover junk from installed root: .img files, LiveOS, live user homes."""
    junk_names = [
        "erofs-root.img", "squashfs-root.img", "squash-root.img", "rootfs.img",
        "LiveOS",
    ]
    for name in junk_names:
        path = os.path.join(target_root, name.lstrip("/"))
        try:
            if os.path.lexists(path):
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
                print(f"Removed junk: {path}")
        except OSError as e:
            print(f"Warning: Could not remove {path}: {e}")
    # Remove any other *.img at root
    try:
        for name in os.listdir(target_root):
            if name.endswith(".img"):
                path = os.path.join(target_root, name)
                if not os.path.ismount(path):
                    try:
                        os.remove(path)
                        print(f"Removed root junk: {path}")
                    except OSError as e:
                        print(f"Warning: Could not remove {path}: {e}")
    except OSError:
        pass
    # Remove leftover live user home dirs (userdel -r may fail or leave dirs)
    home_root = os.path.join(target_root, "home")
    if os.path.isdir(home_root):
        for username in LIVE_USERNAMES:
            user_home = os.path.join(home_root, username)
            if os.path.isdir(user_home) and not os.path.islink(user_home):
                try:
                    shutil.rmtree(user_home)
                    print(f"Removed leftover live user home: {user_home}")
                except OSError as e:
                    print(f"Warning: Could not remove {user_home}: {e}")


def copy_live_environment(target_root, progress_callback=None):
    """Copies the entire live environment to the target disk.
    
    This is much faster than installing packages and ensures the target system
    has exactly the same software as the live environment.
    """
    
    print("Starting live environment copy...")
    
    if progress_callback:
        progress_callback("Preparing to copy live environment...", 0.0)

    # Validate target_root is mounted and writable before proceeding
    try:
        if not os.path.exists(target_root):
            ensure_directory(target_root, progress_callback)
        # Best-effort: ensure it's a mount point
        if not os.path.ismount(target_root):
            print(f"WARNING: {target_root} is not a mount point. Proceeding may copy into live FS.")
        # Write test (use privileged helpers when not root)
        test_path = os.path.join(target_root, ".copy_write_test")
        if not write_file_as_root(test_path, "ok", progress_callback):
            raise OSError("Could not write to target root")
        ok, _, _ = _run_command(["rm", "-f", test_path], "Remove write test file", progress_callback)
        if not ok:
            print(f"Warning: Could not remove write test file {test_path}")
    except Exception as e:
        err = f"Target root not writable at {target_root}: {e}"
        print(f"ERROR: {err}")
        if progress_callback:
            progress_callback(err, 0.0)
        return False, err
    
    # Clear target root before copy to avoid merging with leftovers (e.g. from manual
    # partitioning or a previous failed install). Prevents .img files at root.
    _clear_target_root(target_root, progress_callback)

    # Define directories to copy (exclude system-specific and volatile/mount directories)
    # Note: Excluding /mnt and /media prevents copying mounted volumes and avoids
    # recursively copying the target root (e.g., /mnt/sysimage) into itself.
    copy_directories = [
        "/bin",
        "/boot",
        "/etc",
        "/home",
        "/lib",
        "/lib64",
        "/opt",
        "/root",
        "/sbin",
        "/srv",
        "/usr",
        "/var",
    ]
    
    # Directories to exclude from copying (system-specific)
    exclude_directories = [
        "/dev",
        "/proc", 
        "/run",
        "/sys",
        "/tmp"
    ]
    
    # Live image files to never copy (squashfs/erofs/rootfs.img etc.)
    # Do NOT use "*.img" - it would exclude initramfs-*.img from /boot
    exclude_patterns = [
        "squashfs*.img",
        "erofs*.img",
        "squash-root.img",
        "rootfs.img",
        "LiveOS",
    ]
    
    # Files to exclude
    exclude_files = [
        "/etc/fstab",  # Will be regenerated
        "/etc/mtab",   # Will be regenerated
        "/etc/resolv.conf",  # Will be copied separately
        "/etc/hosts",  # Will be regenerated
        "/etc/hostname",  # Will be set by configuration
        "/etc/plasma-setup-done",  # Must not suppress first-boot Plasma OOBE
        "/etc/kde-initial-system-setup-done",  # Alternate OOBE marker
        "/etc/plasmalogin.conf",  # Live ISO may contain stale autologin config
        "/etc/machine-id",  # Will be regenerated
        "/etc/adjtime",  # Will be regenerated
        "/var/lib/dbus/machine-id",  # Will be regenerated
        "/var/lib/systemd/random-seed",  # Will be regenerated
        "/var/log/*",  # Clear logs
        "/var/cache/*",  # Clear cache
        "/var/tmp/*",  # Clear temp
        "/tmp/*"  # Clear temp
    ]
    
    if progress_callback:
        progress_callback("Copying live environment to target disk...", 0.1)
    
    # Use cp with progress tracking
    total_dirs = len(copy_directories)
    completed_dirs = 0
    progress_fraction = 0.1

    for directory in copy_directories:
        source = directory
        destination = os.path.join(target_root, directory.lstrip('/'))
        
        # If the source is a symlink (e.g., /bin -> /usr/bin), try to replicate the symlink.
        # If symlink creation is not permitted by the filesystem, copy contents instead.
        try:
            if os.path.islink(source):
                try:
                    link_target = os.readlink(source)
                    ensure_directory(os.path.dirname(destination), progress_callback)
                    # If destination exists, remove it first (use privileged op when not root)
                    if os.path.lexists(destination):
                        if os.geteuid() == 0:
                            try:
                                if os.path.isdir(destination) and not os.path.islink(destination):
                                    shutil.rmtree(destination)
                                else:
                                    os.remove(destination)
                            except Exception:
                                pass
                        else:
                            _run_command(["rm", "-rf", destination], f"Remove {destination} for symlink", progress_callback)
                    if os.geteuid() == 0:
                        os.symlink(link_target, destination)
                    else:
                        ok, _, _ = _run_command(["ln", "-s", link_target, destination], f"Create symlink {directory}", progress_callback)
                        if not ok:
                            raise OSError("ln -s failed")
                    completed_dirs += 1
                    progress_fraction = 0.1 + (completed_dirs / total_dirs) * 0.8
                    if progress_callback:
                        progress_callback(f"Linked {directory} -> {link_target} ({completed_dirs}/{total_dirs})", progress_fraction)
                    print(f"Created symlink {destination} -> {link_target}")
                    continue
                except OSError as e:
                    # Most commonly, the target filesystem may not permit symlinks.
                    print(f"Warning: Could not create symlink for {directory}: {e}. Copying contents instead.")
        except Exception as e:
            print(f"Warning: Symlink handling failed for {directory}: {e}. Copying contents instead.")
        
        # Create destination directory if it doesn't exist
        ensure_directory(destination, progress_callback)
        
        print(f"Copying {source} to {destination}...")
        
        try:
            # Use find to copy all files and directories from source to destination
            # This avoids the "copy into itself" issue
            # Use rsync when available for robust copying with symlink handling and filesystem boundary constraints.
            # Keep xattrs/ACLs so SELinux labels survive the copy.
            # Explicitly exclude /boot/efi from the /boot payload copy: ESP is vfat and
            # does not support security.selinux xattrs, and bootloader install populates ESP separately.
            rsync_path = shutil.which("rsync")
            if not rsync_path:
                return False, "rsync is required for live environment copy. Install rsync."
            rsync_cmd = [
                rsync_path,
                "-aHAXS",
                "--one-file-system",
                "--inplace",       # Write in-place, avoid temp files
                "-W",              # Whole-file transfer (skip delta calc for local)
                "--omit-dir-times", # Skip mtime on dirs (minor speedup)
                "--no-compress",   # Explicit: no compression for local copy
                "--delete",        # Remove files in dest not in source (washes leftovers)
            ]
            for pat in exclude_patterns:
                rsync_cmd.extend(["--exclude", pat])
            # Apply file/path exclusions relative to the directory being copied.
            for file_pat in exclude_files:
                if file_pat == directory:
                    rsync_cmd.extend(["--exclude", "."])
                elif file_pat.startswith(directory.rstrip("/") + "/"):
                    rel_pat = file_pat[len(directory.rstrip("/")) + 1:]
                    if rel_pat:
                        rsync_cmd.extend(["--exclude", rel_pat])
            if directory == "/boot":
                rsync_cmd.extend(["--exclude", "efi/***", "--exclude", "efi/"])
            rsync_cmd.extend([f"{source}/", destination])
            ok, err, _ = _run_command(rsync_cmd, f"Copy {directory}", progress_callback, timeout=1800)
            if not ok:
                raise subprocess.CalledProcessError(1, rsync_cmd, err or "")
            
            completed_dirs += 1
            progress_fraction = 0.1 + (completed_dirs / total_dirs) * 0.8
            
            if progress_callback:
                progress_callback(f"Copied {directory} ({completed_dirs}/{total_dirs})", progress_fraction)
            
            print(f"Successfully copied {directory}")
            
        except subprocess.CalledProcessError as e:
            error_msg = f"Failed to copy {directory}: {(e.stderr or e.stdout or str(e)).strip()}"
            print(f"ERROR: {error_msg}")
            if progress_callback:
                progress_callback(error_msg, progress_fraction)
            return False, error_msg
        except subprocess.TimeoutExpired:
            error_msg = f"Timeout copying {directory} (30 minutes)"
            print(f"ERROR: {error_msg}")
            if progress_callback:
                progress_callback(error_msg, progress_fraction)
            return False, error_msg
    
    print("SUCCESS: Live environment copy completed.")
    if progress_callback:
        progress_callback("Live environment copy completed successfully.", 0.9)
    return True, ""

def setup_live_environment_post_copy(target_root, progress_callback=None, server_install=False, btrfs_subvolumes=False, offline_install=False, lvm_root=None, separate_boot=False, portable=False, luks_uuid=None, luks_name=None):
    """Sets up the copied live environment for booting from the target disk.
    
    This function handles the post-copy setup tasks like:
    - Regenerating system-specific files
    - Setting up bootloader
    - Configuring network
    - Setting up users
    - When server_install: remove KDE Plasma desktop and boot to multi-user.target
    - lvm_root: e.g. "oreon/root" when / is an LVM thin LV (keeps rd.lvm.lv= in BLS)
    - separate_boot: True when /boot is its own partition (fix BLS linux/initrd paths)
    """
    
    print("Setting up live environment for target disk...")
    
    if progress_callback:
        progress_callback("Setting up target system...", 0.9)
    
    # --- Regenerate system-specific files ---
    print("Regenerating system-specific files...")
    
    # Create new machine-id during install so first boot does not need to write to /etc
    # (kernel often mounts root read-only initially; systemd then fails with "Missing /etc/machine-id and /etc is mounted read-only")
    machine_id_path = os.path.join(target_root, "etc/machine-id")
    dbus_machine_id_path = os.path.join(target_root, "var/lib/dbus/machine-id")

    def _write_machine_id_fallback():
        import secrets
        new_id = secrets.token_hex(16) + "\n"
        ensure_directory(os.path.dirname(machine_id_path), progress_callback)
        write_file_as_root(machine_id_path, new_id, progress_callback)
        ensure_directory(os.path.dirname(dbus_machine_id_path), progress_callback)
        write_file_as_root(dbus_machine_id_path, new_id, progress_callback)
        print("Created new machine-id (fallback)")

    try:
        ok, _, _ = _run_command(
            ["systemd-machine-id-setup", f"--root={target_root}"],
            "Create machine-id", progress_callback, timeout=30
        )
        if ok:
            print("Created new machine-id via systemd-machine-id-setup")
        else:
            _write_machine_id_fallback()
    except FileNotFoundError:
        _write_machine_id_fallback()
    except Exception as e:
        print(f"Warning: Could not create machine-id: {e}")
        try:
            _write_machine_id_fallback()
        except Exception as e2:
            print(f"Warning: Fallback machine-id also failed: {e2}")
    
    # SELinux strict handling (Anaconda-like):
    # 1) Full offline relabel of target root must succeed.
    # 2) Persist SELINUX=enforcing.
    try:
        file_contexts = os.path.join(target_root, "etc/selinux/targeted/contexts/files/file_contexts")
        if not os.path.exists(file_contexts):
            file_contexts = os.path.join(target_root, "etc/selinux/contexts/files/file_contexts")
        if not os.path.exists(file_contexts):
            return False, "SELinux file_contexts not found in target root"
        ok, err, _ = _run_command(
            ["setfiles", "-F", "-r", target_root, file_contexts, target_root],
            "SELinux full relabel (setfiles)", progress_callback, timeout=3600
        )
        if not ok:
            return False, err or "SELinux full relabel failed"
        print("SELinux full relabel completed")
    except Exception as e:
        return False, f"SELinux full relabel failed: {e}"

    # SELinux config handling
    selinux_config = os.path.join(target_root, "etc/selinux/config")
    ok_cat, _, content = _run_command(["cat", selinux_config], "Read SELinux config", progress_callback, timeout=5)
    if ok_cat:
        content = content or ""
    else:
        content = ""
    content = re.sub(r"^SELINUX=.*", "SELINUX=enforcing", content, flags=re.MULTILINE)
    if "SELINUX=" not in content:
        content = "SELINUX=enforcing\n" + content
    if write_file_as_root(selinux_config, content, progress_callback):
        print("Set SELINUX=enforcing in /etc/selinux/config")

    # Cleanup legacy runtime SELinux transition artifacts from older installer behavior.
    legacy_paths = [
        os.path.join(target_root, "etc/centrio-selinux-firstboot"),
        os.path.join(target_root, "etc/systemd/system/centrio-selinux-firstboot.service"),
        os.path.join(target_root, "etc/systemd/system/multi-user.target.wants/centrio-selinux-firstboot.service"),
        os.path.join(target_root, "etc/centrio-selinux-enforce-now"),
        os.path.join(target_root, "etc/systemd/system/centrio-selinux-enforce-now.service"),
        os.path.join(target_root, "etc/systemd/system/centrio-selinux-enforce-now.timer"),
        os.path.join(target_root, "etc/systemd/system/timers.target.wants/centrio-selinux-enforce-now.timer"),
        os.path.join(target_root, "etc/systemd/system/graphical.target.wants/centrio-selinux-enforce-now.service"),
    ]
    for p in legacy_paths:
        try:
            if os.path.lexists(p):
                os.remove(p)
                print(f"Removed legacy SELinux transition artifact: {p}")
        except Exception as e:
            print(f"Warning: Could not remove legacy SELinux transition artifact {p}: {e}")

    # Clear systemd random seed
    random_seed_path = os.path.join(target_root, "var/lib/systemd/random-seed")
    try:
        if os.path.exists(random_seed_path):
            os.remove(random_seed_path)
        print("Removed old random seed (will be regenerated on first boot)")
    except Exception as e:
        print(f"Warning: Could not remove random seed: {e}")
    
    # Clear logs
    log_dirs = [
        os.path.join(target_root, "var/log"),
        os.path.join(target_root, "var/cache"),
        os.path.join(target_root, "var/tmp"),
        os.path.join(target_root, "tmp")
    ]
    
    for log_dir in log_dirs:
        try:
            if os.path.exists(log_dir):
                # Remove contents but keep directory
                for item in os.listdir(log_dir):
                    item_path = os.path.join(log_dir, item)
                    try:
                        if os.path.isfile(item_path):
                            os.remove(item_path)
                        elif os.path.isdir(item_path):
                            shutil.rmtree(item_path)
                    except Exception as e:
                        print(f"Warning: Could not remove {item_path}: {e}")
                print(f"Cleared {log_dir}")
        except Exception as e:
            print(f"Warning: Could not clear {log_dir}: {e}")
    
    # --- Remove livesys-scripts (live-install popups like "Welcome to Oreon") ---
    try:
        r = subprocess.run(
            ["rpm", "-q", "livesys-scripts", f"--root={target_root}"],
            capture_output=True, text=True, check=False, timeout=10
        )
        if r.returncode == 0:
            subprocess.run(
                ["rpm", "-e", "--nodeps", "livesys-scripts", f"--root={target_root}"],
                capture_output=True, text=True, timeout=30
            )
            print("Removed livesys-scripts package")
    except Exception as e:
        print(f"Warning: Could not remove livesys-scripts: {e}")

    # Drop Install Oreon / liveinst launchers and the installer package from the TARGET.
    # Live copy brings them over; livesys also copies/renames desktop files into Desktop/skel.
    remove_centrio_installer_from_target(
        target_root,
        progress_callback=progress_callback,
        offline_install=offline_install,
    )

    # --- Plymouth: ensure dracut includes plymouth so initramfs shows splash ---
    plymouth_conf = os.path.join(target_root, "etc/dracut.conf.d/01-plymouth.conf")
    if write_file_as_root(plymouth_conf, '# Force Plymouth into initramfs (Centrio installer)\nadd_dracutmodules+=" plymouth "\n', progress_callback):
        print("Added dracut drop-in for Plymouth module")

    if luks_uuid:
        ok_ct, err_ct = write_crypttab_entry(target_root, luks_name or LUKS_MAPPER_NAME, luks_uuid, progress_callback)
        if not ok_ct:
            return False, err_ct or "Failed to write crypttab"
        ok_dr, err_dr = ensure_crypt_dracut(target_root, progress_callback)
        if not ok_dr:
            return False, err_dr or "Failed to configure encrypted boot"

    # --- Plymouth: set default theme and rebuild initramfs for installed system ---
    # On aarch64, skip -R (initramfs rebuild) here; we run dracut --no-hostonly later to avoid host-only initramfs.
    _arch = get_host_architecture()
    plymouth_rebuild = ["plymouth-set-default-theme", "-R"] if _arch["arch"] != "aarch64" else ["plymouth-set-default-theme"]
    for theme in ["bgrt", "spinner", "spin-gdm", "details"]:
        try:
            ok, _, _ = _run_in_chroot(target_root, plymouth_rebuild + [theme], "Set Plymouth theme", progress_callback, timeout=120)
            if ok:
                print(f"Set Plymouth theme to {theme}")
                break
        except Exception as e:
            print(f"Warning: Plymouth theme {theme}: {e}")

    # --- Ensure /etc/default/grub exists with full content for Plymouth boot splash ---
    grub_default = os.path.join(target_root, "etc/default/grub")
    grub_default_dir = os.path.dirname(grub_default)
    lvm_cmdline = f"rd.lvm.lv={lvm_root}" if lvm_root else None
    luks_cmdline = f"rd.luks.uuid={luks_uuid}" if luks_uuid else None
    try:
        content = ""
        ok_cat, _, cat_out = _run_command(["cat", grub_default], "Read etc/default/grub", progress_callback, timeout=5)
        if ok_cat and cat_out:
            content = cat_out
        # If file is missing or empty/minimal, write full template (live env may have empty grub)
        if not content.strip() or len(content) < 80:
            cmdline = "crashkernel=auto rhgb quiet splash rd.plymouth=1"
            if lvm_cmdline:
                cmdline = f"{cmdline} {lvm_cmdline}"
            if luks_cmdline:
                cmdline = f"{cmdline} {luks_cmdline}"
            grub_template = '''GRUB_TIMEOUT=5
GRUB_DISTRIBUTOR="$(sed 's, release .*$,,g' /etc/system-release)"
GRUB_DEFAULT=saved
GRUB_DISABLE_SUBMENU=true
GRUB_TERMINAL_OUTPUT="console"
GRUB_CMDLINE_LINUX="%s"
GRUB_CMDLINE_LINUX_DEFAULT="quiet splash"
GRUB_DISABLE_RECOVERY="true"
GRUB_ENABLE_BLSCFG=true
''' % cmdline
            if write_file_as_root(grub_default, grub_template, progress_callback):
                print("Created /etc/default/grub with full template (was empty or missing)")
        else:
            # Patch existing content to ensure quiet splash (+ LVM activation when needed)
            modified = False
            match = re.search(r'^GRUB_CMDLINE_LINUX=(["\'])([^\'"]*)\1', content, re.MULTILINE)
            if match:
                quote_char, args = match.group(1), match.group(2)
                args_list = [p for p in args.split() if p and p != "nomodeset"]
                # Drop stale live LVM refs then add ours if needed
                args_list = [p for p in args_list if not p.startswith(("rd.lvm.lv=", "resume=", "rd.luks.uuid="))]
                for param in ["rhgb", "quiet", "splash", "rd.plymouth=1"]:
                    if param not in args_list:
                        args_list.append(param)
                if lvm_cmdline and lvm_cmdline not in args_list:
                    args_list.append(lvm_cmdline)
                if luks_cmdline and luks_cmdline not in args_list:
                    args_list.append(luks_cmdline)
                new_line = "GRUB_CMDLINE_LINUX=%s%s%s\n" % (quote_char, " ".join(args_list), quote_char)
                content = content[:match.start()] + new_line + content[match.end():]
                modified = True
            match_default = re.search(r'^GRUB_CMDLINE_LINUX_DEFAULT=(["\'])([^\'"]*)\1', content, re.MULTILINE)
            if match_default:
                quote_char, args = match_default.group(1), match_default.group(2)
                args_list = [p for p in args.split() if p and p != "nomodeset"]
                for param in ["quiet", "splash"]:
                    if param not in args_list:
                        args_list.append(param)
                new_line = "GRUB_CMDLINE_LINUX_DEFAULT=%s%s%s\n" % (quote_char, " ".join(args_list), quote_char)
                content = content[:match_default.start()] + new_line + content[match_default.end():]
                modified = True
            elif "GRUB_CMDLINE_LINUX_DEFAULT=" not in content:
                content = content.rstrip() + '\nGRUB_CMDLINE_LINUX_DEFAULT="quiet splash"\n'
                modified = True
            if modified:
                if write_file_as_root(grub_default, content, progress_callback):
                    print("Ensured quiet splash in /etc/default/grub")
    except Exception as e:
        print(f"Warning: Could not write /etc/default/grub: {e}")

    # --- Fix BLS boot entries for the installed root (UUID + optional rd.lvm.lv) ---
    bls_dir = os.path.join(target_root, "boot", "loader", "entries")
    ok_dir, _, _ = _run_command(["test", "-d", bls_dir], "Check BLS dir", progress_callback, timeout=5)
    if ok_dir:
        try:
            r = subprocess.run(
                ["findmnt", "-n", "-o", "UUID", "--target", target_root],
                capture_output=True, text=True, check=False, timeout=10
            )
            target_root_uuid = r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None
            if target_root_uuid:
                ok_ls, _, ls_out = _run_command(["ls", "-1", bls_dir], "List BLS entries", progress_callback, timeout=5)
                if ok_ls and ls_out:
                    rd_lvm_re = re.compile(r'\brd\.lvm\.lv=[^\s]+\s*')
                    root_uuid_re = re.compile(r'\broot=(?:UUID=[^\s]+|/dev/[^\s]+|live:[^\s]+)\s*')
                    resume_re = re.compile(r'\bresume=(?:UUID=[^\s]+|/dev/[^\s]+)\s*')
                    rootflags_subvol_re = re.compile(r'\brootflags=[^\s]*subvol=[^\s]+\s*|\brootflags=[^\s]+\s*')
                    live_arg_prefixes = (
                        "rd.live.",
                        "live.",
                        "boot=live",
                        "boot=casper",
                        "root=live:",
                        "iso-scan/filename=",
                        "rd.writable.fsimg=",
                        "rd.live.overlay=",
                    )

                    def _strip_live_kernel_args(opts):
                        kept = []
                        for tok in opts.split():
                            if any(tok.startswith(p) for p in live_arg_prefixes):
                                continue
                            if tok in ("liveimg", "overlay", "rd.live.image"):
                                continue
                            kept.append(tok)
                        out = []
                        seen = set()
                        for tok in kept:
                            if tok in seen:
                                continue
                            seen.add(tok)
                            out.append(tok)
                        return " ".join(out).strip()
                    for name in [n.strip() for n in ls_out.splitlines() if n.strip()]:
                        if not name.endswith(".conf"):
                            continue
                        path = os.path.join(bls_dir, name)
                        ok_cat, _, content = _run_command(["cat", path], f"Read BLS {name}", progress_callback, timeout=5)
                        if not ok_cat or not content:
                            continue
                        try:
                            new_lines = []
                            for line in content.splitlines():
                                if (btrfs_subvolumes or separate_boot) and (
                                    line.startswith("linux ") or line.startswith("initrd ")
                                ):
                                    # Separate /boot: GRUB/BLS paths are relative to /boot partition
                                    idx = 6 if line.startswith("linux ") else 7
                                    rest = line[idx:].lstrip()
                                    if rest.startswith("/boot/"):
                                        line = line[:idx] + "/" + rest[6:]
                                if line.startswith("options "):
                                    opts = line[8:]
                                    opts = rd_lvm_re.sub("", opts)
                                    opts = root_uuid_re.sub("", opts)
                                    opts = resume_re.sub("", opts)
                                    opts = rootflags_subvol_re.sub("", opts)
                                    if btrfs_subvolumes:
                                        opts = opts.strip()
                                        if "rootflags=" not in opts:
                                            opts = (opts + " rootflags=subvol=root").strip()
                                    opts = _strip_live_kernel_args(opts)
                                    opts = opts.strip()
                                    add = ["root=UUID=" + target_root_uuid, "rhgb", "quiet", "splash", "rd.plymouth=1"]
                                    if lvm_root:
                                        add.append(f"rd.lvm.lv={lvm_root}")
                                    if luks_uuid:
                                        add.append(f"rd.luks.uuid={luks_uuid}")
                                    opts = re.sub(r'\brd\.luks\.uuid=[^\s]+\s*', '', opts)
                                    for p in add:
                                        if p not in opts.split():
                                            opts = (opts + " " + p).strip()
                                    line = "options " + opts
                                new_lines.append(line)
                            new_content = "\n".join(new_lines) + "\n"
                            if write_file_as_root(path, new_content, progress_callback):
                                msg = f"Fixed BLS entry {name} (root=UUID"
                                if lvm_root:
                                    msg += f", rd.lvm.lv={lvm_root}"
                                msg += ")"
                                print(msg)
                        except Exception as e:
                            print(f"Warning: Could not patch BLS entry {path}: {e}")
        except Exception as e:
            print(f"Warning: Could not fix BLS boot entries: {e}")

    # --- Regenerate initramfs for all architectures (required for SELinux+boot correctness) ---
    if progress_callback:
        progress_callback("Regenerating initramfs...", None)
    arch = get_host_architecture()
    if portable:
        portable_conf = 'hostonly="no"\nhostonly_cmdline="no"\nadd_drivers+=" usb_storage uas sd_mod xhci_pci ehci_pci "\n'
        if lvm_root:
            portable_conf += 'add_dracutmodules+=" dm lvm "\n'
        if luks_uuid:
            portable_conf += 'add_dracutmodules+=" crypt dm plymouth "\n'
        if btrfs_subvolumes:
            portable_conf += 'add_dracutmodules+=" btrfs "\n'
        if not write_file_as_root(os.path.join(target_root, "etc/dracut.conf.d/90-portable.conf"), portable_conf, progress_callback):
            return False, "Failed to write portable dracut configuration"
    if arch["arch"] == "aarch64" or portable:
        dracut_cmd = ["dracut", "--regenerate-all", "--force", "--no-hostonly", "-v"]
    else:
        dracut_cmd = ["dracut", "--regenerate-all", "--force", "-v"]
    try:
        ok, err, _ = _run_in_chroot(
            target_root,
            dracut_cmd,
            "Regenerate initramfs",
            progress_callback,
            timeout=600
        )
        if ok:
            print("Regenerated initramfs.")
        else:
            print(f"ERROR: initramfs regeneration failed: {err}")
            return False, f"initramfs regeneration failed (required for boot): {err}"
    except Exception as e:
        print(f"ERROR: initramfs regeneration failed: {e}")
        return False, f"initramfs regeneration failed (required for boot): {e}"

    # --- Server install: remove KDE Plasma / graphical desktop ---
    if server_install:
        try:
            # Batched removes: comps IDs differ between Fedora-style and EL spins; unknown groups fail the whole transaction.
            plasma_batches = [
                ["@kde-desktop-environment"],
                ["@kde-desktop"],
                ["plasma-desktop", "plasma-workspace", "kwin"],
                ["sddm", "plasmalogin"],
                ["plasma-setup", "plasma-systemsettings"],
                ["kinfocenter", "powerdevil", "bluedevil", "plasma-nm"],
                ["plasma-discover"],
                ["kde-gtk-config", "breeze-gtk", "xdg-desktop-portal-kde", "kde-cli-tools"],
            ]
            for batch in plasma_batches:
                if not batch:
                    continue
                if offline_install:
                    dnf_rm = ["dnf", "-C", "--noplugins", "remove", "-y"] + batch
                else:
                    dnf_rm = ["dnf", "remove", "-y", "--noplugins"] + batch
                ok_batch, err_batch, _ = _run_in_chroot(
                    target_root,
                    dnf_rm,
                    f"Remove Plasma/server batch ({batch[0]})",
                    progress_callback,
                    timeout=900,
                )
                if ok_batch:
                    print(f"Removed Plasma/server batch ({batch[0]})")
                else:
                    print(f"Warning: Plasma remove batch ({batch[0]}) skipped or failed: {err_batch}")

            for svc in (
                "display-manager.service",
                "sddm.service",
                "plasmalogin.service",
                "gdm.service",
            ):
                _run_command(
                    ["systemctl", "--root", target_root, "disable", svc],
                    f"Disable {svc} for server profile",
                    progress_callback,
                    timeout=30,
                )
            _run_command(
                ["systemctl", "--root", target_root, "set-default", "multi-user.target"],
                "Default target multi-user (server profile)",
                progress_callback,
                timeout=30,
            )
            print("Server profile: Plasma batches processed, graphical login disabled, default target multi-user.")
        except Exception as e:
            print(f"Warning: Server profile Plasma removal or systemd preset failed: {e}")

    # --- Remove live-specific GNOME/Software config overrides ---
    live_dconf_dirs = [
        os.path.join(target_root, "etc/dconf/db/local.d/10-livesys"),
        os.path.join(target_root, "etc/dconf/db/local.d/livesys"),
    ]
    for d in live_dconf_dirs:
        ok, _, _ = _run_command(["test", "-f", d], "Check live config", progress_callback, timeout=5)
        if ok:
            _run_command(["rm", "-f", d], f"Remove live config {d}", progress_callback, timeout=5)
            print(f"Removed live config: {d}")

    # --- GNOME Software overrides (only when GNOME shell is installed; KDE-based images skip this) ---
    if _target_has_gnome_shell(target_root):
        # Livesys appends allow-updates=false; restore updates behavior on GNOME desktops.
        gs_override = os.path.join(target_root, "usr/share/glib-2.0/schemas/org.gnome.software.gschema.override")
        ok, _, _ = _run_command(["test", "-f", gs_override], "Check gs override", progress_callback, timeout=5)
        if ok:
            _run_command(["rm", "-f", gs_override], "Remove GNOME Software schema override", progress_callback, timeout=5)
            print("Removed org.gnome.software.gschema.override so updates tab is enabled")
        if write_file_as_root(gs_override, "[org.gnome.software]\nallow-updates=true\ndownload-updates=true\n", progress_callback):
            print("Wrote org.gnome.software.gschema.override with updates enabled")

        search_ini = os.path.join(target_root, "usr/share/gnome-shell/search-providers/org.gnome.Software-search-provider.ini")
        ok_cat, _, content = _run_command(["cat", search_ini], "Read search provider ini", progress_callback, timeout=5)
        if ok_cat and content:
            content = content.replace("DefaultDisabled=true", "DefaultDisabled=false")
            if "DefaultDisabled=" not in content:
                content = content.rstrip() + "\nDefaultDisabled=false\n"
            if write_file_as_root(search_ini, content, progress_callback):
                print("Re-enabled GNOME Software search provider")

    try:
        _run_in_chroot(target_root, ["glib-compile-schemas", "/usr/share/glib-2.0/schemas"], "Compile GLib schemas", progress_callback)
    except Exception as e:
        print(f"Warning: Could not compile schemas: {e}")

    # --- Ensure essential directories exist ---
    essential_dirs = [
        os.path.join(target_root, "proc"),
        os.path.join(target_root, "sys"),
        os.path.join(target_root, "dev"),
        os.path.join(target_root, "run"),
        os.path.join(target_root, "tmp")
    ]
    
    for dir_path in essential_dirs:
        try:
            os.makedirs(dir_path, exist_ok=True)
        except Exception as e:
            print(f"Warning: Could not create {dir_path}: {e}")
    
    # Remove leftover junk: .img files, LiveOS, live user homes
    _cleanup_installed_root_junk(target_root)
    
    print("Live environment setup complete.")
    if progress_callback:
        progress_callback("Live environment setup complete.", 1.0)
    
    return True, ""

def generate_fstab_for_target(target_root, progress_callback=None):
    """Generate a basic /etc/fstab inside the target based on currently mounted target filesystems.
    Uses UUIDs for reliability and includes entries for /, /boot, and /boot/efi if present.
    """
    try:
        fstab_path = os.path.join(target_root, "etc/fstab")
        print(f"Generating fstab at {fstab_path} ...")

        # Query all mounts under target_root (include submounts for /boot, /boot/efi)
        findmnt_cmd = [
            "findmnt", "-rn", "--submounts", "-o", "SOURCE,TARGET,FSTYPE,OPTIONS", f"--target={target_root}"
        ]
        result = subprocess.run(findmnt_cmd, capture_output=True, text=True, check=False, timeout=10)
        if result.returncode != 0 or not result.stdout.strip():
            return False, f"Could not enumerate mounts for {target_root}: {result.stderr.strip()}"

        entries = []
        for line in result.stdout.splitlines():
            try:
                source, target, fstype, options = (field.strip() for field in line.split())
            except ValueError:
                parts = line.split()
                if len(parts) < 3:
                    continue
                source, target, fstype = parts[:3]
                options = ",".join(parts[3:]) if len(parts) > 3 else "defaults"

            if not target.startswith(target_root.rstrip("/")):
                continue
            rel_mount = target[len(target_root):] or "/"
            if fstype in {"proc", "sysfs", "devtmpfs", "devpts", "tmpfs", "efivarfs"}:
                continue

            uuid = None
            if source.startswith("/dev/"):
                try:
                    uuid_res = _sudo_run(["blkid", "-o", "value", "-s", "UUID", source], run_timeout=5)
                    if uuid_res and uuid_res.returncode == 0 and uuid_res.stdout.strip():
                        uuid = uuid_res.stdout.strip()
                except Exception as e:
                    print(f"Warning: blkid failed for {source}: {e}")
            device_field = f"UUID={uuid}" if uuid else source

            if fstype == "vfat":
                opts = "rw,relatime,fmask=0077,dmask=0077,codepage=437,iocharset=iso8859-1,shortname=mixed,errors=remount-ro"
                dump_pass = "0 2"
            elif fstype == "btrfs" and options and "subvol=" in options:
                opts = options
                opts = re.sub(r"\bsubvol=/root\b", "subvol=root", opts)
                dump_pass = "0 1" if rel_mount == "/" else "0 2"
            else:
                opts = "rw,relatime"
                dump_pass = "0 1" if rel_mount == "/" else "0 2"

            entries.append(f"{device_field}\t{rel_mount}\t{fstype}\t{opts}\t{dump_pass}")

        if not entries:
            return False, "No eligible mounts found to generate fstab"

        ensure_directory(os.path.dirname(fstab_path), progress_callback)
        fstab_content = "# Generated by Centrio Installer\n" + "".join(
            e + "\n" for e in sorted(entries, key=lambda s: 0 if s.split()[1] == "/" else 1)
        )
        if not write_file_as_root(fstab_path, fstab_content, progress_callback):
            return False, "Failed to write fstab"

        print(f"fstab generated with {len(entries)} entries")
        return True, ""
    except Exception as e:
        return False, f"Failed to generate fstab: {e}"

def restart_network_manager():
    """Restart NetworkManager on the host to refresh networking/DNS for DNF and Flatpak."""
    success, err, _ = _run_command(
        ["systemctl", "restart", "NetworkManager.service"],
        "Restart NetworkManager",
        timeout=30,
    )
    if success:
        print("NetworkManager restarted successfully")
        # Brief pause for NM to come up and reconnect
        time.sleep(2)
    else:
        print(f"Warning: Failed to restart NetworkManager: {err}")
    return success


def check_network_connectivity():
    """Return True if the system has usable network connectivity (for DNF/Flatpak)."""
    try:
        r = subprocess.run(
            ["nmcli", "networking", "connectivity", "check"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode != 0:
            return False
        out = (r.stdout or "").strip().lower()
        return out in ("full", "limited")
    except Exception:
        return False


def install_skipped_network(config_data):
    """True when installs must not use networked DNF (cache-only / rpm instead).

    That applies when the user chose Continue without network, when network
    status is not connected, or when config is missing (conservative default).
    """
    if not isinstance(config_data, dict):
        return True
    net = config_data.get("network") or {}
    if bool(net.get("skip_network", True)):
        return True
    if net.get("network_status") != "connected":
        return True
    return False


def install_packages_on_live_copy(target_root, package_config, progress_callback=None):
    """Installs additional packages on top of the copied live environment.
    
    This function is similar to install_packages_enhanced but optimized for
    a live environment copy where the base system is already present.
    """
    
    print("Installing additional packages on live environment copy...")
    missing_install_packages.clear()
    
    # Get configuration
    packages = package_config.get("packages", [])
    repositories = package_config.get("repositories", [])
    flatpak_enabled = package_config.get("flatpak_enabled", True)
    flatpak_packages = package_config.get("flatpak_packages", [])
    
    print(f"Additional packages to install: {len(packages)}")
    print(f"Additional repositories: {len(repositories)}")
    print(f"Flatpak enabled: {flatpak_enabled}")
    print(f"Flatpak packages to install: {len(flatpak_packages)}")
    
    btrfs_subvolumes = package_config.get("btrfs_subvolumes", False)
    offline_install = package_config.get("offline_install", False)
    if repositories:
        if offline_install:
            print("Skipping additional repository setup (offline install).")
        else:
            if progress_callback:
                progress_callback("Setting up additional repositories...", 0.1)
            success, err = setup_repositories(target_root, repositories, progress_callback)
            if not success:
                print(f"Warning: Some repositories failed to setup: {err}")
                # Continue anyway, as base system is already present
    
    # --- Install Additional Packages ---
    if packages:
        if progress_callback:
            progress_callback("Installing additional packages...", 0.2)
        
        # Use DNF to install additional packages (not the full system)
        success, err = _install_packages_dnf_impl(
            target_root, packages, progress_callback, keep_cache=True, cacheonly=offline_install
        )
        if not success:
            return False, err

    # --- BTRFS Snapper setup (when root subvolume used) ---
    snapper_related = ("snapper", "python3-dnf-plugin-snapper", "grub-btrfs", "inotify-tools")
    snapper_missing = [p for p in snapper_related if p in missing_install_packages] if btrfs_subvolumes else []
    if btrfs_subvolumes and snapper_missing:
        print(f"Skipping snapper setup because these packages are missing: {' '.join(snapper_missing)}")
    elif btrfs_subvolumes:
        if progress_callback:
            progress_callback("Configuring snapper for BTRFS rollback...", 0.35)
        ok_rpm, _, _ = _run_command(
            ["rpm", "-q", "snapper", f"--root={target_root}"],
            "Check if snapper installed", progress_callback, timeout=5
        )
        if not ok_rpm:
            return False, "BTRFS snapshots selected but snapper is not installed. Enable network so snapper can be installed."
        _DBUS_UNSET = ["DBUS_SESSION_BUS_ADDRESS", "DBUS_SYSTEM_BUS_ADDRESS"]
        ok, err, _ = _run_in_chroot(target_root, ["snapper", "--no-dbus", "-c", "root", "create-config", "/"],
                                    "Create snapper config for root", progress_callback, timeout=30,
                                    env_unset=_DBUS_UNSET)
        if not ok:
            return False, err or "snapper create-config failed (required for BTRFS rollback)."
        print("Snapper config 'root' created successfully.")
        # Auto-configure: timeline snapshots + cleanup
        snapper_settings = [
            ("TIMELINE_CREATE", "yes"),
            ("TIMELINE_CLEANUP", "yes"),
            ("TIMELINE_LIMIT_HOURLY", "10"),
            ("TIMELINE_LIMIT_DAILY", "10"),
            ("TIMELINE_LIMIT_MONTHLY", "10"),
            ("TIMELINE_LIMIT_YEARLY", "10"),
            ("NUMBER_CLEANUP", "yes"),
            ("NUMBER_LIMIT", "50"),
        ]
        for key, val in snapper_settings:
            _run_in_chroot(target_root, ["snapper", "--no-dbus", "-c", "root", "set-config", key, val],
                           f"Snapper set-config {key}", progress_callback, timeout=10, env_unset=_DBUS_UNSET)
        # Enable timeline (hourly) and cleanup (daily) timers for the installed system
        for timer in ["snapper-timeline.timer", "snapper-cleanup.timer"]:
            _run_in_chroot(target_root, ["systemctl", "enable", timer],
                           f"Enable {timer}", progress_callback, timeout=10, env_unset=_DBUS_UNSET)
        # Fedora/RHEL-compatible grub-btrfs config.
        # Upstream defaults assume /boot/grub, but Fedora uses /boot/grub2.
        grub_btrfs_cfg_dir = os.path.join(target_root, "etc/default/grub-btrfs")
        grub_btrfs_cfg = os.path.join(grub_btrfs_cfg_dir, "config")
        grub_btrfs_cfg_content = """GRUB_BTRFS_DISABLE=false
GRUB_BTRFS_GRUB_DIRNAME=\"/boot/grub2\"
GRUB_BTRFS_GBTRFS_DIRNAME=\"/boot/grub2\"
GRUB_BTRFS_MKCONFIG=/sbin/grub2-mkconfig
GRUB_BTRFS_SCRIPT_CHECK=grub2-script-check
GRUB_BTRFS_SNAPSHOT_KERNEL_PARAMETERS=\"systemd.volatile=state\"
"""
        ensure_directory(grub_btrfs_cfg_dir, progress_callback)
        write_file_as_root(grub_btrfs_cfg, grub_btrfs_cfg_content, progress_callback)

        # Remove our old custom 09_centrio_snapshots script if it exists from a previous install
        # attempt. It causes a duplicate submenu alongside the one 41_snapshots-btrfs generates.
        for stale_menu in [
            os.path.join(target_root, "etc/grub.d/09_centrio_snapshots"),
        ]:
            try:
                if os.path.lexists(stale_menu):
                    os.remove(stale_menu)
                    print(f"Removed stale custom GRUB menu script: {stale_menu}")
            except Exception as e:
                print(f"Warning: Could not remove stale custom GRUB menu script {stale_menu}: {e}")

        # Enable grub-btrfsd so GRUB menu is updated when new snapshots are created.
        ok_41, _, _ = _run_in_chroot(target_root, ["test", "-x", "/etc/grub.d/41_snapshots-btrfs"],
                                     "Check grub-btrfs script", progress_callback, timeout=5, env_unset=_DBUS_UNSET)
        if not ok_41:
            return False, "grub-btrfs integration missing: /etc/grub.d/41_snapshots-btrfs not found/executable."
        ok_inotify, _, _ = _run_in_chroot(target_root, ["test", "-x", "/usr/bin/inotifywait"],
                                          "Check inotify-tools for grub-btrfsd", progress_callback, timeout=5, env_unset=_DBUS_UNSET)
        if not ok_inotify:
            return False, "inotify-tools (inotifywait) missing; grub-btrfsd cannot watch snapshot changes."

        ok_d, err_d, _ = _run_in_chroot(target_root, ["systemctl", "enable", "grub-btrfsd.service"],
                                        "Enable grub-btrfsd for snapshot menu updates", progress_callback, timeout=10,
                                        env_unset=_DBUS_UNSET)
        if not ok_d:
            return False, err_d or "grub-btrfsd.service not available; automatic GRUB snapshot updates cannot be enabled."

        # Create a clean post-install snapshot BEFORE running grub2-mkconfig.
        # grub2-mkconfig runs 41_snapshots-btrfs; that script only writes the submenu to grub.cfg
        # when at least one snapshot exists. Without this, the submenu is absent on first boot and
        # grub-btrfsd has nothing to load entries into until grub2-mkconfig is run again manually.
        ok_snap, err_snap, _ = _run_in_chroot(
            target_root,
            ["snapper", "--no-dbus", "-c", "root", "create", "-t", "single",
             "-d", "Centrio post-install"],
            "Create post-install snapshot",
            progress_callback,
            timeout=30,
            env_unset=_DBUS_UNSET,
        )
        if not ok_snap:
            return False, err_snap or "Failed to create post-install snapshot required for initial GRUB snapshots menu."

        # Initial grub2-mkconfig: now that a snapshot exists, 41_snapshots-btrfs will write
        # the submenu stanza AND grub-btrfs.cfg so the menu is present on first boot.
        ok_g, err_g, _ = _run_in_chroot(
            target_root,
            ["grub2-mkconfig", "-o", "/boot/grub2/grub.cfg"],
            "Initial GRUB refresh for snapshot submenu",
            progress_callback,
            timeout=120,
            env_unset=_DBUS_UNSET
        )
        if not ok_g:
            return False, err_g or "Initial GRUB refresh failed after grub-btrfs setup."
        ok_menu_ref, _, _ = _run_in_chroot(
            target_root,
            ["grep", "-q", "grub-btrfs.cfg", "/boot/grub2/grub.cfg"],
            "Verify snapshots submenu reference in grub.cfg",
            progress_callback,
            timeout=10,
            env_unset=_DBUS_UNSET,
        )
        if not ok_menu_ref:
            return False, "GRUB was generated without a grub-btrfs submenu reference; snapshots would not appear in the boot menu."

        # Remove custom snapshot refresh units from older installer revisions.
        for stale in [
            os.path.join(target_root, "etc/systemd/system/centrio-grub-snapshots-refresh.service"),
            os.path.join(target_root, "etc/systemd/system/centrio-grub-snapshots-refresh.path"),
            os.path.join(target_root, "etc/systemd/system/multi-user.target.wants/centrio-grub-snapshots-refresh.path"),
        ]:
            try:
                if os.path.lexists(stale):
                    os.remove(stale)
                    print(f"Removed stale custom GRUB snapshot refresh unit: {stale}")
            except Exception as e:
                print(f"Warning: Could not remove stale custom GRUB snapshot refresh unit {stale}: {e}")
    # --- NVIDIA Drivers (x86_64 only; uses official NVIDIA repo, scriptlets enabled) ---
    nvidia_drivers = package_config.get("nvidia_drivers", False)
    arch = get_host_architecture()
    if nvidia_drivers and offline_install:
        print("Skipping NVIDIA driver install (requires network repositories).")
    elif nvidia_drivers and arch["arch"] == "x86_64":
        if progress_callback:
            progress_callback("Setting up NVIDIA driver repository...", 0.5)
        nvidia_repo_url = "https://developer.download.nvidia.com/compute/cuda/repos/rhel10/x86_64"
        nvidia_repo_path = os.path.join(target_root, "etc/yum.repos.d/cuda-x86_64.repo")
        try:
            repo_content = f"""[cuda-x86_64]
name=NVIDIA CUDA
baseurl={nvidia_repo_url}
enabled=1
gpgcheck=0
"""
            if not write_file_as_root(nvidia_repo_path, repo_content, progress_callback):
                print(f"Warning: Failed to write NVIDIA repo file {nvidia_repo_path}")
            else:
                print(f"Added NVIDIA CUDA repository: {nvidia_repo_url}")
        except Exception as e:
            print(f"Warning: Failed to add NVIDIA repo: {e}")
        nvidia_pkgs = [
            "dkms", "kernel-devel",
            "nvidia-driver", "kmod-nvidia-latest-dkms", "nvidia-driver-libs",
            "nvidia-driver-cuda-libs", "nvidia-modprobe", "nvidia-persistenced",
            "nvidia-kmod-common",
        ]
        if progress_callback:
            progress_callback("Installing NVIDIA drivers (scriptlets enabled)...", 0.55)
        success, err = _install_packages_dnf_impl(
            target_root, nvidia_pkgs, progress_callback, keep_cache=True, cacheonly=offline_install
        )
        if not success:
            print(f"Warning: NVIDIA driver installation failed: {err}")
        else:
            _DBUS_UNSET = ["DBUS_SESSION_BUS_ADDRESS", "DBUS_SYSTEM_BUS_ADDRESS"]
            ok_dkms, err_dkms, _ = _run_in_chroot(
                target_root,
                ["dkms", "autoinstall"],
                "Build NVIDIA kernel modules with DKMS",
                progress_callback,
                timeout=900,
                env_unset=_DBUS_UNSET,
            )
            if not ok_dkms:
                print(f"Warning: DKMS autoinstall for NVIDIA failed: {err_dkms}")
    
    # --- Setup Flatpak if enabled ---
    if flatpak_enabled:
        if progress_callback:
            progress_callback("Setting up Flatpak...", 0.85)
        
        success, err = setup_flatpak(target_root, progress_callback, offline_install=offline_install)
        if not success:
            print(f"Warning: Flatpak setup failed: {err}")
            # Don't fail the entire installation for Flatpak issues
        
        # --- Install Flatpak packages ---
        if flatpak_packages:
            if progress_callback:
                progress_callback("Installing Flatpak applications...", 0.9)
            
            success, err = install_flatpak_packages(target_root, flatpak_packages, progress_callback)
            if not success:
                print(f"Warning: Some Flatpak packages failed to install: {err}")
                # Don't fail the entire installation for Flatpak package issues
    
    if progress_callback:
        progress_callback("Additional package installation complete.", 1.0)
    
    print("Additional package installation completed successfully.")
    return True, ""
