# Grid Pilot — بوت السكالبينغ الشبكي + تطبيق الهاتف

```
┌──────────────┐      Firestore       ┌──────────────┐     REST      ┌─────────┐
│ تطبيق الهاتف │ ◄──── حالة/تنبيهات ── │  البوت على   │ ◄──────────► │ Binance │
│ (PWA/Android)│ ──── أوامر/إعدادات ─► │ الخادم (VPS) │               └─────────┘
└──────────────┘  ◄── إشعارات FCM ──── └──────────────┘
```

- **مفاتيح Binance لا تغادر الخادم أبداً.** الهاتف يرسل أوامر (تشغيل/إيقاف/إعدادات) فقط.
- البوت يعمل 24/7 حتى لو أُغلق الهاتف. إذا انقطع Firebase يستمر التداول.
- كل الحالة محفوظة في `server/state_<SYMBOL>_<dry|live>.json`، ويستكمل البوت عمله تلقائياً بعد إعادة التشغيل.

## محتويات المشروع

| المسار | الوصف |
|---|---|
| `server/config.py` | كل المعايير المالية والإعدادات الافتراضية |
| `server/engine.py` | المحرك: الشبكة، التتبع الصاعد، الدمج الذكي، صندوق التخفيض، التراكم، درع الرسوم |
| `server/bot.py` | نقطة التشغيل: يربط المحرك بالهاتف عبر Firebase |
| `server/cloud.py` | جسر Firestore + إشعارات FCM |
| `app/www/` | تطبيق الهاتف (واجهة عربية، 4 تبويبات) |
| `firebase/firestore.rules` | قواعد الأمان (حسابك فقط) |

---

## 1) إعداد Firebase (مرة واحدة)

1. أنشئ مشروعاً في [console.firebase.google.com](https://console.firebase.google.com).
2. **Authentication → Sign-in method** → فعّل *Email/Password*. ثم **Users → Add user** وأنشئ حسابك. انسخ الـ **UID**.
3. **Firestore Database → Create database** (اختر منطقة قريبة مثل `europe-west`).
4. افتح `firebase/firestore.rules` وضع الـ UID مكان `PUT_YOUR_UID_HERE`، ثم انشر القواعد (من صفحة Rules في الكونسول أو `firebase deploy --only firestore:rules`).
5. **Project settings → Your apps → Web app** → انسخ `firebaseConfig` إلى `app/www/firebase-config.js`.
6. **Project settings → Cloud Messaging → Web Push certificates** → Generate key pair → ضعه في `FCM_VAPID_KEY`.
7. **Project settings → Service accounts → Generate new private key** → احفظ الملف باسم `firebase-key.json` (للخادم فقط، لا تضعه في التطبيق).

> الخطة المجانية (Spark) تكفي: البوت يكتب نحو 6 آلاف تحديث يومياً، والحد المجاني 20 ألفاً.

---

## 2) الخادم السحابي (VPS)

**المواصفات الكافية:** 1 vCPU، 1–2 GB RAM، Ubuntu 22.04 أو 24.04.

**مزوّدون مقترحون:**
- **Hetzner Cloud** (ألمانيا/فنلندا): الأرخص عادةً للمواصفات نفسها، وثابت.
- **AWS Lightsail / EC2 — منطقة Tokyo (ap-northeast-1):** الأقرب إلى خوادم Binance، فيكون التأخير أقل.
- **DigitalOcean** (فرانكفورت/سنغافورة): واجهة سهلة.

> ⚠ لا تختر خادماً في **الولايات المتحدة**: Binance.com تحجب عناوين IP الأمريكية.

### التثبيت على Ubuntu
```bash
sudo apt update && sudo apt install -y python3-venv python3-pip
sudo useradd -m -s /bin/bash gridbot
sudo mkdir -p /opt/gridbot && sudo chown gridbot:gridbot /opt/gridbot
# انسخ مجلد server إلى /opt/gridbot/server (مثلاً عبر scp أو git)
sudo -u gridbot bash -c '
  cd /opt/gridbot && python3 -m venv venv &&
  venv/bin/pip install -r server/requirements.txt &&
  cp server/.env.example server/.env'
sudo -u gridbot nano /opt/gridbot/server/.env      # ضع المفاتيح
# ارفع firebase-key.json إلى /opt/gridbot/server/
sudo chmod 600 /opt/gridbot/server/.env /opt/gridbot/server/firebase-key.json
```

### تجربة يدوية أولاً (وضع المحاكاة)
```bash
cd /opt/gridbot/server && set -a && source .env && set +a
../venv/bin/python bot.py
```
ستظهر لوحة متابعة في الطرفية كل 15 ثانية، وتصل البيانات إلى التطبيق. أوقفه بـ `Ctrl+C`.

### التشغيل الدائم (يعود تلقائياً بعد إعادة تشغيل الخادم)
```bash
sudo cp /opt/gridbot/server/gridbot.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now gridbot
journalctl -u gridbot -f          # متابعة السجل
```

### مفتاح Binance API
- فعّل **Enable Spot & Margin Trading** فقط. **لا تفعّل السحب (Withdrawals) أبداً.**
- فعّل **Restrict access to trusted IPs** وضع عنوان IP الخادم.
- في وضع المحاكاة المفاتيح اختيارية؛ إن وُضعت يتحقق البوت من العمولة الحقيقية.

---

## 3) تطبيق الهاتف

### الطريقة السريعة: PWA عبر Firebase Hosting
```bash
npm i -g firebase-tools
firebase login && firebase use --add        # اختر مشروعك
firebase deploy --only hosting,firestore:rules
```
افتح الرابط `https://<project>.web.app` من Chrome على الهاتف ← القائمة ← **إضافة إلى الشاشة الرئيسية**. الإشعارات تعمل في PWA.

### تطبيق Android عبر Capacitor (لـ Google Play)
```bash
cd app
npm install
npx cap add android
```
1. في Firebase Console أضف تطبيق **Android** بالمعرّف `com.derbal.gridpilot` ونزّل `google-services.json` إلى `app/android/app/`.
2. `npx cap sync android && npx cap open android` ثم ابنِ الـ APK/AAB من Android Studio.
3. في التطبيق: تبويب **التنبيهات ← تفعيل الإشعارات** (يُستخدم الإشعار الأصلي لـ Android تلقائياً).

> بدون إعدادات Firebase يفتح التطبيق في **وضع العرض التجريبي** ببيانات وهمية لمعاينة الواجهة.

---

## 4) الاستخدام من الهاتف

| التبويب | المحتوى |
|---|---|
| **اللوحة** | الأرباح، الدورات، العالقة، صندوق التخفيض، منحنى الأرباح، توازن المحفظة، أزرار التحكم، درع الرسوم |
| **الشبكة** | خريطة مرئية لمستويات الشراء والبيع وشبكة القاع، وتقدّم خصم كل صفقة عالقة |
| **الإعدادات** | تعديل كل المعايير مع حاسبة فورية (قيمة الصفقة، ربح الدورة، عمق الحماية)، والتبديل محاكاة/حقيقي |
| **التنبيهات** | سجل الأحداث وتفعيل الإشعارات |

**أوضاع التحكم:**
- **تشغيل:** كل شيء يعمل.
- **إيقاف مؤقت:** لا شراء جديد، وأوامر البيع مستمرة لجني الأرباح.
- **إيقاف كامل:** إلغاء كل أوامر البوت. العملات المملوكة تبقى، وتُوضع أوامر بيعها عند إعادة التشغيل.

**قواعد الأمان في الخادم:**
- تغيير الزوج والتبديل إلى الحقيقي يتطلبان **الإيقاف الكامل** أولاً.
- التبديل إلى الحقيقي يتطلب كتابة `LIVE` في التطبيق، ووجود المفاتيح على الخادم، و`ALLOW_REMOTE_LIVE_SWITCH = True`.
- كل قيمة مرسلة من الهاتف تُفحص بحدود دنيا وقصوى، والقيم المرفوضة تظهر تحت حقلها.
- الأوامر التي يتجاوز عمرها دقيقتين تُتجاهل (مثلاً لو أُرسلت والبوت مطفأ).

---

## 5) ملاحظات الاستراتيجية

- **قيمة الصفقة** = `ACTIVE_CAPITAL / GRID_LAYERS`، والربح لكل دورة ≈ `قيمة الصفقة × GRID_STEP_PERCENT`، ثابت بالدولار مهما هبط السعر.
- **عمق الحماية** = `1 − (1 − step)^layers`. مثال: 32 طبقة × 0.2% تغطي هبوطاً بنحو 6.2% فقط. تحت ذلك لا تبقى طبقات شراء، وتبدأ الصفقات العليا بالتحول إلى عالقة.
- **LIMIT_MAKER فقط:** إذا رُفض الأمر لأنه سيُنفَّذ فوراً، يُعاد تسعيره بـ Tick واحد (حتى 6 محاولات).
- **التتبع الصاعد:** يبقى أعلى أمر شراء على بُعد 1–2 خطوة تحت السعر، بنقل أبعد أمر شراء سفلي دون سيولة إضافية.
- **درع الرسوم:** إذا أصبحت عمولة Maker موجبة يُجمَّد الشراء وتُلغى أوامر الشراء المفتوحة، وتستمر أوامر البيع.
- **المحاكاة متحفظة:** أمر الشراء يُحتسب منفذاً فقط إذا نزل أفضل سعر شراء تحت سعره (لا مجرد ملامسته)، لذلك تكون نتائجها عادةً أقل من الواقع لا أعلى.
