// ضع هنا إعدادات تطبيق الويب من Firebase Console → Project settings → Your apps → Web app
// إذا تُركت كما هي يعمل التطبيق في "وضع العرض التجريبي" ببيانات وهمية.
self.FIREBASE_CONFIG = {
  apiKey: "YOUR_API_KEY",
  authDomain: "YOUR_PROJECT.firebaseapp.com",
  projectId: "YOUR_PROJECT",
  storageBucket: "YOUR_PROJECT.appspot.com",
  messagingSenderId: "YOUR_SENDER_ID",
  appId: "YOUR_APP_ID"
};
// Cloud Messaging → Web Push certificates → Key pair (للإشعارات في نسخة الويب PWA)
self.FCM_VAPID_KEY = "YOUR_VAPID_KEY";
// يجب أن يطابق BOT_ID في server/config.py
self.BOT_ID = "main";
