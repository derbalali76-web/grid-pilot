import subprocess
out = subprocess.run(["journalctl", "-u", "gridbot-manager", "--since", "-40 min", "--no-pager"], capture_output=True, text=True).stdout
for line in out.splitlines():
    if "Public key" in line or "Deprecation" in line or "multicast" in line.lower():
        continue
    print("MGR", line[-260:])
st = subprocess.run(["systemctl", "list-units", "gridbot@*", "--no-pager", "--all"], capture_output=True, text=True).stdout
print("UNITS", st)
