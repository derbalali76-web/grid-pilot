// إعدادات تطبيق الويب من Firebase (مشروع grid-pilot-7c4ac)
// هذه الإعدادات ليست سرية؛ الحماية تأتي من قواعد Firestore.
self.FIREBASE_CONFIG = {
  apiKey: "AIzaSyDTR0DWfvKcKjKFCZp1ONDAEVKA29XfmPc",
  authDomain: "grid-pilot-7c4ac.firebaseapp.com",
  projectId: "grid-pilot-7c4ac",
  storageBucket: "grid-pilot-7c4ac.firebasestorage.app",
  messagingSenderId: "1059927307602",
  appId: "1:1059927307602:web:4b848e9357b4da9a56768b"
};
// Cloud Messaging → Web Push certificates → Key pair (للإشعارات في نسخة الويب PWA فقط)
self.FCM_VAPID_KEY = "YOUR_VAPID_KEY";
// يجب أن يطابق BOT_ID في server/config.py
self.BOT_ID = "main";
