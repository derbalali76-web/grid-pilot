# -*- coding: utf-8 -*-
"""
config.py — إعدادات بوت السكالبينغ الشبكي الديناميكي (Binance Spot)
عدّل القيم هنا ثم أعد تشغيل البوت. الحالة محفوظة، فلن تضيع الصفقات المفتوحة.
"""
import os

# ======================================================================
# 1) المعايير المالية الأساسية
# ======================================================================

# الزوج المتداول (يُفضَّل زوج بعمولة Maker صفرية). عند تغييره يستخدم البوت ملف حالة منفصلاً.
SYMBOL = "SOLFDUSD"

# رأس مال التشغيل النشط بالدولار (يُوزَّع على طبقات الشبكة الرئيسية)
ACTIVE_CAPITAL = 6000.0

# الكاش الاحتياطي المقفول للطوارئ والقيعان بالدولار (لا يُلمس إلا لشبكة القاع)
RESERVE_CAPITAL = 2000.0

# عدد طبقات الشراء تحت السعر الحالي
GRID_LAYERS = 32

# الفارق بين الطبقات كنسبة مئوية من السعر (0.20 تعني 0.2%)
# الفارق نسبي، لذلك يصغر بالدولار تلقائياً كلما هبط السعر.
GRID_STEP_PERCENT = 0.20

# فارق شبكة القاع الفرعية (أصغر لالتقاط الارتدادات الخاطفة)
BOTTOM_STEP_PERCENT = 1.0
# طبقات ذكية: قليلة وكبيرة في الهدوء، كثيرة وصغيرة في الاتجاه/التذبذب (GRID_LAYERS يبقى قيمة البداية)
SMART_LAYERS = True
LAYERS_MIN = 10
LAYERS_MAX = 25
# رد فعل فوري على هبوط سريع (FAST_DROP_PERCENT خلال 15 دقيقة)
FAST_REACT = True
# النسخة المدمجة: لا تقليص للطبقات تحت متوسط الأسبوع + شبكة ذكية بالاتجاه + بيع متحرك
LONG_GUARD = True
LONG_GUARD_LAYERS = 20
LONG_HOURS = 168
GRID_DIR_AWARE = True
GRID_SELL_MAX = 2.0
G2_MIN_TREND = 0.3
GRID_SELL_TRAIL = True
FAST_TREND = 0.6
FAST_COOLDOWN_SEC = 1800
FAST_DROP_PERCENT = 0.8      # هبوط خلال 15 دقيقة يطلق رد الفعل السريع
LAYERS_DECAY = 0.85          # سرعة رجوع الطبقات بعد الهدوء (كل 15 دقيقة)
BOTTOM_ADAPTIVE = True       # فارق شراء الاحتياط يتسع مع قوة الاتجاه (1%→3%)
BOTTOM_STEP_MAX = 3.0
BOTTOM_TREND_K = 2
FILL_SPACING = True           # مسافة الشراء تتضاعف كلما امتلأت الشبكة
FILL_START = 0.15
FILL_DOUBLE = 0.20
FILL_MAX_MULT = 10
FILL_GAP_MAX = 1.2          # سقف مسافة الطبقة الواحدة بعد التوسيع (%)
BOOST_FILL_FADE = True        # التكبير يخف كلما امتلأت الشبكة
FADE_FROM = 0.25
FADE_TO = 0.6
DRIFT_DETECT = False          # كشف الهبوط البطيء على 8 ساعات
DRIFT_HOURS = 8
DRIFT_Z_MIN = 1.0
DRIFT_Z_FULL = 2.0
BOTTOM_TIER2 = False          # احتياط على مرحلتين: جزء أعمق بمسافة أوسع
BOTTOM_TIER2_PERCENT = 50.0
BOTTOM_TIER2_LAYERS = 10
BOTTOM_TIER2_STEP_MULT = 1.5
BOTTOM_SELL_UPTREND = True   # بيع الاحتياط: 0.12% في العرضي/الهبوط ويتسع مع قوة الصعود
BOTTOM_SELL_MIN = 0.12
BOTTOM_SELL_MAX = 2.0
# وضع الهدوء الشديد: تذبذب صغير وبلا اتجاه → أصغر فارق + أقصى إقراض من الاحتياط
CALM_ENABLED = True
CALM_STEP_PERCENT = 0.08
CALM_ER = 0.15
CALM_ATR_PERCENT = 0.5
CALM_BOOST_MAX = 20
CALM_RESERVE_PERCENT = 100

# إذا ابتعد هدف بيع صفقة عن السعر الحالي بأكثر من هذه النسبة تُصنَّف "عالقة" (STUCK)
STUCK_DISTANCE_PERCENT = 10.0

# إعادة استثمار الأرباح: "OFF" أو "LAYERS" (إضافة طبقات جديدة) أو "SIZE" (تكبير قيمة الصفقة)
COMPOUND_MODE = "LAYERS"

# True = محاكاة حية بأسعار Binance الحقيقية دون أوامر فعلية | False = تداول حقيقي
DRY_RUN = True


# ======================================================================
# 2) إعدادات متقدمة (القيم الافتراضية مناسبة لمعظم الحالات)
# ======================================================================

# شبكة القاع
BOTTOM_LAYERS = 10 # عدد طبقات شبكة القاع
BOTTOM_RESERVE_PERCENT = 100.0 # النسبة المقتطعة من RESERVE_CAPITAL لشبكة القاع

# صندوق التخفيض (Offset Pool)
STUCK_EXIT_PROFIT_PERCENT = 0.20  # أقل ربح للصفقة العالقة بعد خصم الصندوق من تكلفتها
OFFSET_MIN_APPLY = 1.0            # أقل رصيد في الصندوق ($) قبل تعديل سعر البيع (لتقليل الأوامر)

# الاستثمار التراكمي
COMPOUND_SIZE_MIN = 10.0          # في وضع SIZE: أقل ربح متراكم ($) قبل تكبير قيمة الصفقة

# الحمايات (انظر نتائج الاختبار التاريخي في backtest/results)
TREND_FILTER = False              # إيقاف الشراء حين يكون السعر تحت متوسط TREND_MA_DAYS يوماً
TREND_MA_DAYS = 50
TREND_BAND_PERCENT = 1.0          # هامش لتجنب التذبذب حول المتوسط
CRASH_GUARD = False               # إيقاف الشراء مؤقتاً بعد هبوط حاد
CRASH_DROP_PERCENT = 3.0          # نسبة الهبوط...
CRASH_WINDOW_MIN = 15             # ...خلال هذه الدقائق
CRASH_PAUSE_MIN = 60              # مدة الإيقاف بالدقائق
STUCK_STOP_LOSS_PERCENT = 0       # بيع الصفقة العالقة إذا تجاوزت خسارتها هذه النسبة (0 = معطّل)

# الفارق المتكيف مع حالة السوق
ADAPTIVE_STEP = False             # الفارق = ATR الساعة × ATR_MULT بين الحدين
ATR_HOURS = 24                    # عدد شموع الساعة لقياس التذبذب والاتجاه
ATR_MULT = 0.5
STEP_MIN_PERCENT = 0.12 # أصغر فارق (سوق هادئ)
STEP_MAX_PERCENT = 1.5 # أكبر فارق (سوق عنيف أو هبوط باتجاه)
ER_TREND_THRESHOLD = 0.5          # مؤشر الكفاءة: فوقه مع هبوط = اتجاه هابط → أقصى فارق
RESPACE_ON_REGIME = True          # إعادة توزيع أوامر الشراء غير المنفذة عند تغير حالة السوق
RESPACE_CHANGE_RATIO = 0.5        # فقط إذا تغير الفارق بـ 50% أو أكثر (مرة في الساعة كحد أقصى)
GRID_TIER_GROWTH = 1.08 # تباعد الطبقات كلما نزلنا (1.0 = متساوية، 1.08 = تتسع 8% لكل طبقة)

# العقود أُلغيت نهائياً — البوت Spot فقط. هذه القيم لم تعد تُقرأ.
# ---------------- التصميم المعتمد (تلقائي) ----------------
STEP_MODE = "AUTO"                # المسافة = نصف التذبذب الساعي × (1 + 3 × قوة الاتجاه)
MAX_COIN_PERCENT = 100.0          # لا سقف ثابت: تقسيم رأس المال (شبكة/احتياط) هو الحد
TREND_Z = True                   # الاتجاه القصير يُقبل فقط إذا تجاوزت الحركة الضجيج الطبيعي (لا مبالغة في التباعد)
TREND_Z_MIN = 1.2
TREND_Z_FULL = 2.5
SETTLE_ENABLED = True            # بعد هبوط: إذا استقر السعر 30 دقيقة في نطاق ضيق دون أي شراء، تقترب أوامر الشراء
SETTLE_MINUTES = 30
SETTLE_RANGE_PERCENT = 0.8
CRASH_HOLD_RESERVE = True        # أثناء الانهيار السريع: الاحتياط وطبقات الصندوق ينتظران حتى يهدأ السوق
MAX_OPEN_ORDERS = 150             # حد أوامر البوت المفتوحة (حد Binance 200 لكل زوج)
STABLE_DEVIATION_PERCENT = 0.5    # إذا ابتعدت العملة المستقرة عن الدولار بهذه النسبة يتوقف الشراء وتُنبَّه
BACKUP_INTERVAL_SEC = 600         # نسخة احتياطية من حالة البوت في Firebase
STEP_SIGMA_FRACTION = 0.0        # 0 = المسافة الأساسية = الحد الأدنى (أكثر دورات في العرضي)، ثم تتسع للشراء × (1 + 3 × قوة الاتجاه)
SELL_FOLLOWS_NOISE = True         # هدف البيع يبقى عند المسافة الأساسية حتى في الاتجاه (يلتقط الارتدادات الصغيرة)
POOL_POLICY = "STUCK"             # أرباح الاحتياط: STUCK (تخفيض العالق) / PROFIT (رصيد) / LAYERS (صفقات) / MANUAL

# ---------------- تكبير الطبقات القريبة في السوق العرضي ----------------
RANGE_BOOST_ENABLED = True # كلما كان السوق عرضياً أكثر تكبر صفقات أقرب الطبقات (ليس رقماً ثابتاً)
RANGE_BOOST_MAX = 5.0             # أقصى مضاعف لحجم الصفقة القريبة
RANGE_BOOST_LAYERS = 5            # عدد الطبقات القريبة التي تُكبَّر
RANGE_BOOST_RESERVE_PERCENT = 80.0 # أقصى نسبة من الاحتياط تُستعمل للتكبير
RANGE_ER_THRESHOLD = 0.3          # تحت هذا يُعتبر السوق عرضياً (Efficiency Ratio)
RANGE_HOURS = 12                  # ساعات قياس حالة السوق
RANGE_BOOST_CRASH_PERCENT = 0.8   # هبوط بهذه النسبة خلال 15 دقيقة يلغي التكبير فوراً (تذبذب العرضي العادي لا يكفي)
RANGE_BOOST_PAUSE_SEC = 1800       # مدة إيقاف التكبير بعد الهبوط السريع: 30 دقيقة

# ---------------- تدوير العالق (Spot فقط) ----------------
ROTATE_ENABLED = True # حين يتوقف الشراء والصفقات عالقة: تداول جزء من العملات العالقة حول السعر
ROTATE_FRACTION = 20.0 # نسبة العملات المملوكة التي تُتداول
ROTATE_STEP_PERCENT = 0.5
ROTATE_ON_EXHAUST = False  # التدوير يبدأ فور نفاد الشبكة (لا ينتظر العالق عند −10%)
BRIDGE_ENABLED = False     # جسر: جزء من الاحتياط يُفتح حين تنفد الشبكة
BRIDGE_PERCENT = 30.0
BRIDGE_LAYERS = 5
ROTATE_PICK = "cheap"   # أي العملات تُدوَّر أولاً: الأرخص أو الأغلى (expensive) # فارق البيع ثم إعادة الشراء

# ---------------- جانب العملات (Spot فقط) ----------------
SELL_GRID_ENABLED = False         # شبكة «بيع ثم شراء» بعملات مملوكة بجانب شبكة «شراء ثم بيع»
SELL_GRID_CAPITAL = 0.0           # قيمة العملات المخصصة لهذا الجانب بالدولار (في الحقيقي: عملات موجودة في المحفظة خارج الشبكة)
SELL_GRID_LAYERS = 0              # 0 = نفس عدد طبقات الشبكة
SELL_GRID_STEP_PERCENT = 0.0      # 0 = نفس فارق الشبكة
REBALANCE_ENABLED = False         # تعويض العملات المبيعة في الصعود من الأرباح المحققة فقط، وفوق متوسط TREND_MA_DAYS فقط
REBALANCE_DRIFT_PERCENT = 15.0    # تبدأ الموازنة حين ينقص ما يعادل عملات الجانب بهذه النسبة عن البداية

HEDGE_ENABLED = False             # أُلغيت العقود نهائياً (Spot فقط) — لا يُقرأ هذا الإعداد             # فتح بيع على المكشوف إذا كسر السعر أسفل الشبكة
HEDGE_MAX_LOSS_PERCENT = 0        # التفعيل عند خسارة غير محققة = هذه النسبة من رأس المال (0 = حسب عمق الشبكة)
HEDGE_TRIGGER_PERCENT = 3.0       # المسافة تحت أدنى طبقة لتفعيل الحماية
HEDGE_RELEASE_PERCENT = 2.0       # العودة فوق خط التفعيل بهذه النسبة لرفع الحماية
HUNT_ENABLED = False              # صيد الهبوط: تداول جزء من العملات المحمية أثناء الحماية
HUNT_FRACTION = 30                # النسبة من العملات المملوكة المخصصة للصيد (%)
HUNT_STEP_PERCENT = 0.7           # فارق شبكة الصيد (بيع عند الارتداد / شراء عند الهبوط)
RECENTER_ENABLED = False          # إذا بقيت الحماية طويلاً: بيع العملات + إغلاق العقد + شبكة جديدة حول السعر
RECENTER_AFTER_HOURS = 72
HEDGE_SYMBOL = "SOLUSDT"          # العقد الدائم المستخدم للحماية
HEDGE_EXTRA_PERCENT = 0           # حماية زائدة: بيع أكثر من العملات المملوكة بهذه النسبة للربح من استمرار الهبوط
HEDGE_MARGIN_USDT = 1300          # غير مستعمل
HEDGE_LEVERAGE = 5                # غير مستعمل

# التنفيذ
MAX_REPRICE_ATTEMPTS = 6          # محاولات إعادة تسعير أمر LIMIT_MAKER المرفوض (بفارق Tick)
POLL_INTERVAL_SEC = 3             # الفاصل الزمني بين دورات المتابعة (بالثواني)
DASHBOARD_INTERVAL_SEC = 15       # الفاصل الزمني لطباعة لوحة المتابعة

# درع الرسوم
FEE_CHECK_INTERVAL_SEC = 600      # فحص عمولة Maker كل 10 دقائق
CANCEL_BUYS_ON_FEE_CHANGE = True  # إلغاء أوامر الشراء المفتوحة فوراً إذا أصبحت العمولة موجبة
DRY_RUN_SIMULATED_MAKER_FEE = None  # للتجربة فقط: ضع 0.001 لاختبار التجميد في المحاكاة

# الاتصال
USE_TESTNET = False               # True لاستخدام Binance Spot Testnet (لا يدعم فحص العمولة)
API_KEY = os.getenv("BINANCE_API_KEY", "")
API_SECRET = os.getenv("BINANCE_API_SECRET", "")

# تنبيهات Telegram (اختياري — اتركها فارغة لتعطيلها)
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# بادئة وسم الأوامر (clientOrderId) — حروف/أرقام فقط
ORDER_TAG = "SG"
LOG_FILE = "bot.log"


# ======================================================================
# 3) الربط السحابي مع تطبيق الهاتف (Firebase)
# ======================================================================
# ملف مفتاح حساب الخدمة (Service Account) من Firebase — إن لم يوجد يعمل البوت محلياً فقط
FIREBASE_CREDENTIALS = os.getenv("FIREBASE_CREDENTIALS", "firebase-key.json")
BOT_ID = os.getenv("BOT_ID", "main")  # معرّف البوت في Firestore (يجب أن يطابق التطبيق)
STATUS_PUSH_INTERVAL_SEC = 15     # إرسال لوحة المتابعة للهاتف كل 15 ثانية (≈5800 كتابة/يوم)
HISTORY_POINT_MINUTES = 15        # نقطة جديدة في منحنى الأرباح كل 15 دقيقة

# أمان: السماح بالتبديل إلى التداول الحقيقي من الهاتف؟ (يتطلب أيضاً مفاتيح API على الخادم)
ALLOW_REMOTE_LIVE_SWITCH = True
# تشغيل الشبكة تلقائياً عند أول إقلاع؟ (False = ينتظر زر "تشغيل" من الهاتف)
AUTO_START = True

# الإشعارات
NOTIFY_EACH_CYCLE = False         # إشعار لكل دورة ربح (قد يكون كثيراً في السكالبينغ)
CYCLE_SUMMARY_MINUTES = 60        # ملخص دوري للأرباح (0 لتعطيله)
