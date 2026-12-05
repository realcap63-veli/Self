"""
pc_diagnose.py - PC health check, fault/corruption scan and driver helper (Windows).

Usage (run Command Prompt as Administrator for the deep checks):
    python pc_diagnose.py                  quick check (CPU, RAM, disks, battery, problem devices)
    python pc_diagnose.py --deep           + corrupted system files (SFC, DISM), disk health, event log errors
    python pc_diagnose.py --drivers        + outdated / unsigned / faulty drivers + driver updates waiting on Windows Update
    python pc_diagnose.py --all            everything above
    python pc_diagnose.py --fix            repair corrupted system files (DISM RestoreHealth + SFC /scannow)
    python pc_diagnose.py --update-drivers install available driver updates from Windows Update
                                           (creates a restore point first)

A report is also saved to pc_report.txt next to this script.
diagnose() returns plain text, so Jarvis can read it out later.
Needs psutil (already installed by Jarvis's requirements.txt).
"""
import ctypes
import json
import os
import platform
import subprocess
import sys
import time
from datetime import datetime, timedelta

import psutil

IS_WINDOWS = platform.system() == "Windows"
OLD_DRIVER_YEARS = 3


# ----------------------------------------------------------------- helpers
def _gb(n: float) -> str:
    return f"{n / (1024 ** 3):.1f} GB"


def _is_admin() -> bool:
    if not IS_WINDOWS:
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _decode(raw: bytes) -> str:
    # sfc/dism sometimes print UTF-16, which shows up as NUL bytes
    if b"\x00" in raw:
        try:
            return raw.decode("utf-16-le", errors="ignore").replace("\r", "")
        except Exception:
            pass
    return raw.decode("utf-8", errors="ignore").replace("\r", "")


_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0  # no flashing console windows when Jarvis runs this


def _run(cmd, timeout=3600):
    """Run a command, return (returncode, text)."""
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW)
        return p.returncode, _decode(p.stdout) + _decode(p.stderr)
    except subprocess.TimeoutExpired:
        return -1, "Timed out."
    except Exception as e:  # noqa: BLE001
        return -1, f"Could not run command: {e}"


def _ps(script: str, timeout=600):
    """Run PowerShell, return (returncode, text)."""
    return _run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        timeout=timeout,
    )


def _ps_json(script: str, timeout=600):
    """Run PowerShell that ends in ConvertTo-Json; always return a list."""
    code, out = _ps(script, timeout)
    out = out.strip()
    if code != 0 or not out:
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else [data]


# ------------------------------------------------------------ basic checks
def _top_processes(count: int = 5):
    procs = list(psutil.process_iter(["name"]))
    for p in procs:
        try:
            p.cpu_percent(None)  # prime the counter
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    time.sleep(1)

    rows = []
    for p in procs:
        try:
            cpu = p.cpu_percent(None)
            mem = p.memory_info().rss
            rows.append((p.info["name"] or "?", cpu, mem))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    by_cpu = sorted(rows, key=lambda r: r[1], reverse=True)[:count]
    by_mem = sorted(rows, key=lambda r: r[2], reverse=True)[:count]
    return by_cpu, by_mem


def _basic(lines, warnings):
    uptime = datetime.now() - datetime.fromtimestamp(psutil.boot_time())
    days, rem = uptime.days, uptime.seconds
    lines.append(f"System: {platform.system()} {platform.release()} ({platform.machine()})")
    lines.append(f"Uptime: {days}d {rem // 3600}h {(rem % 3600) // 60}m")
    if days >= 7:
        warnings.append("PC hasn't been restarted in a week or more. A restart can fix slowness.")

    cpu = psutil.cpu_percent(interval=1)
    cores = psutil.cpu_count(logical=True)
    lines.append(f"CPU: {cpu:.0f}% across {cores} logical cores")
    if cpu > 85:
        warnings.append("CPU usage is very high right now.")

    vm = psutil.virtual_memory()
    lines.append(f"Memory: {vm.percent:.0f}% used ({_gb(vm.used)} of {_gb(vm.total)})")
    if vm.percent > 85:
        warnings.append("Memory is nearly full. Close heavy apps or tabs.")

    for part in psutil.disk_partitions(all=False):
        try:
            usage = psutil.disk_usage(part.mountpoint)
        except (PermissionError, OSError):
            continue
        lines.append(
            f"Disk {part.device}: {usage.percent:.0f}% used "
            f"({_gb(usage.free)} free of {_gb(usage.total)})"
        )
        if usage.percent > 90:
            warnings.append(f"Disk {part.device} is almost full.")

    batt = psutil.sensors_battery()
    if batt is not None:
        state = "charging" if batt.power_plugged else "on battery"
        lines.append(f"Battery: {batt.percent:.0f}% ({state})")
        if batt.percent < 20 and not batt.power_plugged:
            warnings.append("Battery is low. Plug in the charger.")

    by_cpu, by_mem = _top_processes()
    lines.append("")
    lines.append("Top by CPU:")
    for name, c, _ in by_cpu:
        lines.append(f"  {name}: {c:.0f}%")
    lines.append("Top by memory:")
    for name, _, m in by_mem:
        lines.append(f"  {name}: {m / (1024 ** 2):.0f} MB")


# ------------------------------------------------- faults / corrupted files
def _problem_devices(lines, warnings):
    """Devices Windows reports as faulty in Device Manager."""
    rows = _ps_json(
        "Get-CimInstance Win32_PnPEntity | Where-Object {$_.ConfigManagerErrorCode -ne 0} "
        "| Select-Object Name,ConfigManagerErrorCode,PNPClass | ConvertTo-Json -Compress"
    )
    lines.append("")
    lines.append("Device Manager faults:")
    if not rows:
        lines.append("  None.")
        return
    for r in rows:
        name = r.get("Name") or "Unknown device"
        lines.append(f"  {name} (class {r.get('PNPClass')}, error code {r.get('ConfigManagerErrorCode')})")
        warnings.append(
            f"Device '{name}' has a fault (Code {r.get('ConfigManagerErrorCode')}). "
            "Run with --update-drivers or reinstall its driver."
        )


def _disk_health(lines, warnings):
    rows = _ps_json(
        "Get-PhysicalDisk | Select-Object FriendlyName,MediaType,HealthStatus,OperationalStatus "
        "| ConvertTo-Json -Compress"
    )
    lines.append("")
    lines.append("Physical disk health:")
    if not rows:
        lines.append("  Could not read (try running as Administrator).")
        return
    for r in rows:
        status = r.get("HealthStatus")
        lines.append(f"  {r.get('FriendlyName')} ({r.get('MediaType')}): {status}")
        if str(status).lower() != "healthy":
            warnings.append(
                f"Disk '{r.get('FriendlyName')}' reports '{status}'. Back up your files now."
            )


def _event_log_errors(lines, warnings):
    rows = _ps_json(
        "$e = Get-WinEvent -FilterHashtable @{LogName='System';Level=1,2;"
        "StartTime=(Get-Date).AddDays(-7)} -MaxEvents 1000 -ErrorAction SilentlyContinue; "
        "if ($e) { $e | Group-Object ProviderName | Sort-Object Count -Descending "
        "| Select-Object -First 6 Name,Count | ConvertTo-Json -Compress }"
    )
    lines.append("")
    lines.append("Critical/error events in the last 7 days (System log):")
    if not rows:
        lines.append("  None found.")
        return
    disk_sources = {"disk", "ntfs", "volmgr", "stornvme", "storahci", "iastora", "partmgr"}
    for r in rows:
        name, count = r.get("Name"), r.get("Count")
        lines.append(f"  {name}: {count}")
        if str(name).lower() in disk_sources:
            warnings.append(
                f"{count} disk/file-system errors from '{name}' this week. "
                "This can mean a failing drive or corrupted file system."
            )
        if str(name).lower() == "microsoft-windows-kernel-power":
            warnings.append("Unexpected shutdowns/power loss detected (Kernel-Power).")
        if "whea" in str(name).lower():
            warnings.append("Hardware errors reported (WHEA). Check CPU/RAM/overheating.")


def _system_file_check(lines, warnings):
    lines.append("")
    lines.append("System file integrity:")
    if not _is_admin():
        lines.append("  Skipped. Run Command Prompt as Administrator for this check.")
        return

    lines.append("  Running SFC (can take several minutes)...")
    code, out = _run(["sfc", "/verifyonly"])
    low = out.lower()
    if "did not find any integrity violations" in low:
        lines.append("  SFC: no corrupted system files found.")
    elif "found integrity violations" in low or "found corrupt" in low:
        lines.append("  SFC: corrupted system files FOUND.")
        warnings.append("Corrupted Windows system files found. Run: python pc_diagnose.py --fix")
    else:
        tail = [l for l in out.strip().splitlines() if l.strip()][-1:] or ["no output"]
        lines.append(f"  SFC: result unclear (exit {code}): {tail[0]}")

    lines.append("  Running DISM health check...")
    code, out = _run(["dism", "/Online", "/Cleanup-Image", "/CheckHealth"])
    low = out.lower()
    if "no component store corruption detected" in low:
        lines.append("  DISM: component store is healthy.")
    elif "repairable" in low or "corruption" in low:
        lines.append("  DISM: component store corruption detected.")
        warnings.append("Windows component store is damaged. Run: python pc_diagnose.py --fix")
    else:
        lines.append(f"  DISM: result unclear (exit {code}).")

    lines.append("  Checking file system (read-only chkdsk)...")
    code, out = _run(["chkdsk", "C:", "/scan"], timeout=1800)
    low = out.lower()
    if "found no problems" in low or code == 0:
        lines.append("  chkdsk: no file system problems on C:.")
    else:
        lines.append(f"  chkdsk: problems reported on C: (exit {code}).")
        warnings.append("File system errors on C:. Schedule a repair with: chkdsk C: /f (needs restart).")


# ------------------------------------------------------------------ drivers
def _driver_check(lines, warnings):
    lines.append("")
    lines.append("Drivers:")
    rows = _ps_json(
        "Get-CimInstance Win32_PnPSignedDriver | Where-Object {$_.DeviceName} "
        "| Select-Object DeviceName,Manufacturer,DriverVersion,DeviceClass,IsSigned,"
        "@{n='Date';e={if($_.DriverDate){$_.DriverDate.ToString('yyyy-MM-dd')}}} "
        "| ConvertTo-Json -Compress",
        timeout=300,
    )
    if not rows:
        lines.append("  Could not read driver list.")
        return

    cutoff = datetime.now() - timedelta(days=365 * OLD_DRIVER_YEARS)
    old, unsigned = [], []
    for r in rows:
        maker = (r.get("Manufacturer") or "").lower()
        version = str(r.get("DriverVersion") or "")
        # built-in Windows drivers are dated 2006 on purpose; "(Standard ...)" makers
        # and 10.0.x versions are Windows inbox drivers too
        if "microsoft" in maker or maker.startswith("(standard") or version.startswith("10.0."):
            continue
        if r.get("IsSigned") is False:
            unsigned.append(r)
        try:
            d = datetime.strptime(r.get("Date") or "", "%Y-%m-%d")
        except ValueError:
            continue
        if d.year < 2000:  # bogus placeholder dates (e.g. 1968) are not real ages
            continue
        if d < cutoff:
            old.append((d, r))

    lines.append(f"  {len(rows)} drivers scanned.")
    if old:
        old.sort(key=lambda t: t[0])
        lines.append(f"  Outdated (older than {OLD_DRIVER_YEARS} years): {len(old)}")
        for d, r in old[:15]:
            lines.append(
                f"    {r.get('DeviceName')} [{r.get('DeviceClass')}] "
                f"v{r.get('DriverVersion')} dated {d:%Y-%m-%d} ({r.get('Manufacturer')})"
            )
        if len(old) > 15:
            lines.append(f"    ...and {len(old) - 15} more.")
        warnings.append(
            f"{len(old)} drivers are older than {OLD_DRIVER_YEARS} years. "
            "Update graphics, network, chipset and audio first."
        )
    else:
        lines.append("  No outdated third-party drivers.")

    if unsigned:
        lines.append(f"  Unsigned drivers: {len(unsigned)}")
        for r in unsigned[:10]:
            lines.append(f"    {r.get('DeviceName')} ({r.get('Manufacturer')})")
        warnings.append("Unsigned drivers found. They can cause crashes. Replace with signed versions.")

    lines.append("")
    lines.append("Driver updates available from Windows Update:")
    updates = _ps_json(
        "$s = New-Object -ComObject Microsoft.Update.Session; "
        "$r = $s.CreateUpdateSearcher().Search(\"IsInstalled=0 and Type='Driver'\"); "
        "$r.Updates | ForEach-Object { [pscustomobject]@{Title=$_.Title; "
        "Date=$_.DriverVerDate.ToString('yyyy-MM-dd')} } | ConvertTo-Json -Compress",
        timeout=900,
    )
    if not updates:
        lines.append("  None found (or Windows Update could not be reached).")
    else:
        for u in updates:
            lines.append(f"  {u.get('Title')} (dated {u.get('Date')})")
        warnings.append(
            f"{len(updates)} driver updates are waiting. Run: python pc_diagnose.py --update-drivers"
        )


# ------------------------------------------------------------------- repair
def repair() -> str:
    """Repair corrupted system files. Needs Administrator."""
    if not _is_admin():
        return "Repair needs Administrator rights. Open Command Prompt as Administrator and try again."
    out_lines = ["Repairing Windows (this can take 10-30 minutes)..."]
    code, out = _run(["dism", "/Online", "/Cleanup-Image", "/RestoreHealth"])
    out_lines.append(f"DISM RestoreHealth finished (exit {code}).")
    code, out = _run(["sfc", "/scannow"])
    low = out.lower()
    if "successfully repaired" in low:
        out_lines.append("SFC: corrupted files were repaired. Restart your PC.")
    elif "did not find any integrity violations" in low:
        out_lines.append("SFC: nothing to repair.")
    elif "unable to fix" in low:
        out_lines.append("SFC: some files could not be fixed. See C:\\Windows\\Logs\\CBS\\CBS.log")
    else:
        out_lines.append(f"SFC finished (exit {code}).")
    out_lines.append("Optional: schedule a disk repair with  chkdsk C: /f  (runs at next restart).")
    return "\n".join(out_lines)


def update_drivers() -> str:
    """Install driver updates from Windows Update. Needs Administrator."""
    if not _is_admin():
        return "Driver updates need Administrator rights. Open Command Prompt as Administrator and try again."
    out_lines = ["Creating a restore point first (so you can roll back)..."]
    _ps(
        "Enable-ComputerRestore -Drive 'C:\\' -ErrorAction SilentlyContinue; "
        "Checkpoint-Computer -Description 'Before Jarvis driver update' "
        "-RestorePointType MODIFY_SETTINGS -ErrorAction SilentlyContinue"
    )
    out_lines.append("Searching, downloading and installing driver updates (can take a while)...")
    script = r"""
$s = New-Object -ComObject Microsoft.Update.Session
$r = $s.CreateUpdateSearcher().Search("IsInstalled=0 and Type='Driver'")
if ($r.Updates.Count -eq 0) { 'NONE'; exit }
$c = New-Object -ComObject Microsoft.Update.UpdateColl
foreach ($u in $r.Updates) { if (-not $u.EulaAccepted) { $u.AcceptEula() }; [void]$c.Add($u) }
$d = $s.CreateUpdateDownloader(); $d.Updates = $c; [void]$d.Download()
$i = $s.CreateUpdateInstaller(); $i.Updates = $c
$res = $i.Install()
foreach ($n in 0..($c.Count-1)) {
  $code = $res.GetUpdateResult($n).ResultCode
  "$($c.Item($n).Title) => " + @{2='installed';3='installed with errors';4='failed';5='aborted'}[[int]$code]
}
if ($res.RebootRequired) { 'REBOOT' }
"""
    code, out = _ps(script, timeout=3600)
    text = out.strip()
    if text == "NONE":
        out_lines.append("No driver updates available from Windows Update.")
    else:
        out_lines.append(text or "No output. Check Settings > Windows Update > Advanced options > Optional updates.")
        if "REBOOT" in text:
            out_lines.append("Restart your PC to finish installing.")
    out_lines.append(
        "Tip: for graphics drivers, Windows Update is often behind. Get the latest from "
        "NVIDIA, AMD or Intel directly, or from your PC maker's support page (Dell, HP, Lenovo, ASUS...)."
    )
    return "\n".join(out_lines)


# --------------------------------------------------------------------- main
def diagnose(deep: bool = False, drivers: bool = False) -> str:
    lines, warnings = [], []

    _basic(lines, warnings)

    if IS_WINDOWS:
        _problem_devices(lines, warnings)
        if deep:
            _disk_health(lines, warnings)
            _event_log_errors(lines, warnings)
            _system_file_check(lines, warnings)
        if drivers:
            _driver_check(lines, warnings)
    elif deep or drivers:
        lines.append("")
        lines.append("Deep and driver checks are Windows-only.")

    if not _is_admin() and IS_WINDOWS and (deep or drivers):
        warnings.append("Not running as Administrator, so some checks may be incomplete.")

    lines.append("")
    if warnings:
        lines.append("Problems found:")
        lines.extend(f"  - {w}" for w in warnings)
    else:
        lines.append("Looks healthy. No problems found.")
        if not (deep or drivers):
            lines.append("For a fuller scan run with --all.")

    return "\n".join(lines)


def _save_report(text: str):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pc_report.txt")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"PC report - {datetime.now():%Y-%m-%d %H:%M}\n\n{text}\n")
        print(f"\nReport saved to {path}")
    except OSError:
        pass


if __name__ == "__main__":
    args = set(sys.argv[1:])
    if "--fix" in args:
        print(repair())
    elif "--update-drivers" in args:
        print(update_drivers())
    else:
        everything = "--all" in args
        report = diagnose(deep=everything or "--deep" in args, drivers=everything or "--drivers" in args)
        print(report)
        _save_report(report)
