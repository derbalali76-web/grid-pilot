#!/usr/bin/env bash
# Grid Pilot — تثبيت البوت على خادم Ubuntu (يُشغَّل كـ root)
set -e
SRC="$(cd "$(dirname "$0")" && pwd)"
DEST=/opt/gridbot
echo "==> [1/6] تثبيت الحزم..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip unzip >/dev/null

echo "==> [2/6] إنشاء مستخدم gridbot ومجلد البوت..."
id gridbot >/dev/null 2>&1 || useradd -m -s /bin/bash gridbot
mkdir -p $DEST/server
cp -r "$SRC"/. $DEST/server/

echo "==> [3/6] مفتاح Firebase..."
for k in "$SRC/firebase-key.json" /root/firebase-key.json; do
  [ -f "$k" ] && cp "$k" $DEST/server/firebase-key.json && break
done
if [ ! -f $DEST/server/firebase-key.json ]; then
  echo "!! لم أجد firebase-key.json — ارفعه إلى /root ثم أعد تشغيل هذا السكربت"; exit 1
fi

echo "==> [4/6] بيئة Python والمكتبات (دقيقة أو دقيقتان)..."
python3 -m venv $DEST/venv
$DEST/venv/bin/pip install -q --upgrade pip
$DEST/venv/bin/pip install -q -r $DEST/server/requirements.txt

echo "==> [5/6] ملف الإعدادات السرية..."
if [ ! -f $DEST/server/.env ]; then
  cat > $DEST/server/.env <<ENV
BINANCE_API_KEY=
BINANCE_API_SECRET=
FIREBASE_CREDENTIALS=$DEST/server/firebase-key.json
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
ENV
fi
chown -R gridbot:gridbot $DEST
chmod 600 $DEST/server/.env $DEST/server/firebase-key.json

echo "==> [6/6] تشغيل البوت كخدمة دائمة..."
cp $DEST/server/gridbot.service /etc/systemd/system/gridbot.service
# المشتركون: نسخة بوت لكل مشترك (gridbot@uid) + مدير المشتركين
cp $DEST/server/gridbot@.service /etc/systemd/system/gridbot@.service
cp $DEST/server/gridbot-manager.service /etc/systemd/system/gridbot-manager.service
mkdir -p $DEST/users $DEST/manager
chown gridbot:gridbot $DEST/users
chmod 700 $DEST/manager
# إعدادات مشتركة لنسخ المشتركين (بدون مفاتيح بوت المدير)
grep -v -E '^(BINANCE_API_|TELEGRAM_)' $DEST/server/.env > $DEST/server/.env.shared || true
chown gridbot:gridbot $DEST/server/.env.shared; chmod 600 $DEST/server/.env.shared
systemctl daemon-reload
systemctl enable gridbot gridbot-manager >/dev/null 2>&1
systemctl restart gridbot
systemctl restart gridbot-manager
# تحديث الكود يصل لكل بوتات المشتركين
for u in $(systemctl list-units --plain --no-legend 'gridbot@*' | awk '{print $1}'); do systemctl restart "$u"; done
sleep 8
systemctl --no-pager --lines=0 status gridbot | head -3
echo
echo "==== آخر سطور السجل ===="
journalctl -u gridbot --no-pager -n 15
echo
echo "✅ تم. البوت يعمل الآن في وضع المحاكاة. افتح التطبيق على هاتفك."
echo "   متابعة السجل:   journalctl -u gridbot -f"
echo "   إعادة التشغيل: systemctl restart gridbot"
