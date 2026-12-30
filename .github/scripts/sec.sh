echo "== sshd"; sshd -T 2>/dev/null | grep -Ei '^(permitrootlogin|passwordauthentication|pubkeyauthentication|port|maxauthtries) '
echo "== firewall"; (ufw status 2>/dev/null | head -12) || echo "no ufw"; iptables -S INPUT 2>/dev/null | head -5
echo "== fail2ban"; systemctl is-active fail2ban 2>/dev/null || echo "fail2ban not installed"
echo "== listening"; ss -tlnp 2>/dev/null | awk 'NR>1{print $4, $6}' | sed 's/users:((//' | cut -c1-60
echo "== failed ssh logins (7d)"; journalctl -u ssh -u sshd --since "7 days ago" 2>/dev/null | grep -c "Failed password"
echo "== unique attacker IPs (7d)"; journalctl -u ssh -u sshd --since "7 days ago" 2>/dev/null | grep "Failed password" | grep -oE "from [0-9.]+" | sort -u | wc -l
echo "== successful logins (7d)"; journalctl -u ssh -u sshd --since "7 days ago" 2>/dev/null | grep -E "Accepted (password|publickey)" | awk '{print $9, $11}' | sort | uniq -c | head
echo "== updates"; (apt list --upgradable 2>/dev/null | grep -c security) || true
echo "== unattended"; systemctl is-enabled unattended-upgrades 2>/dev/null || echo no
echo "== secret perms"; ls -l /opt/gridbot/server/.env /opt/gridbot/manager/server_rsa.pem /opt/gridbot/server/firebase-key.json 2>/dev/null | awk '{print $1, $3, $9}'
echo "== os"; . /etc/os-release; echo $PRETTY_NAME; uptime -p
