set -e
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq >/dev/null
apt-get install -y -qq fail2ban >/dev/null
cat > /etc/fail2ban/jail.local <<'J'
[DEFAULT]
bantime  = 1d
findtime = 10m
maxretry = 4
backend  = systemd
banaction = ufw

[sshd]
enabled = true
port    = 22

[recidive]
enabled  = true
logpath  = /var/log/fail2ban.log
backend  = auto
bantime  = 1w
findtime = 1d
maxretry = 3
J
systemctl enable --now fail2ban >/dev/null 2>&1
systemctl restart fail2ban
# تشديد SSH دون قطع الدخول الحالي
cat > /etc/ssh/sshd_config.d/10-harden.conf <<'S'
MaxAuthTries 3
LoginGraceTime 20
X11Forwarding no
S
sshd -t && systemctl reload ssh 2>/dev/null || systemctl reload sshd
sleep 3
echo "== fail2ban"; systemctl is-active fail2ban; fail2ban-client status sshd | grep -E "Currently|Total"
echo "== sshd"; sshd -T | grep -Ei '^(maxauthtries|logingracetime|permitrootlogin|passwordauthentication) '
