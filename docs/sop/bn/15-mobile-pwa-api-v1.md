# SOP-15: মোবাইল রেসপন্সিভ শেল, PWA ইনস্টল ও `/api/v1` নেটিভ অ্যাপ প্রস্তুতি

> **উদ্দেশ্য:** ৩৭৫ পিক্সেল মোবাইল ফোনে StoryZenic Digital ERP পরিচালনা করা (বটম নেভিগেশন, টেবিল-থেকে-কার্ড লেআউট, ৪৪ পিক্সেল ট্যাপ টার্গেট), সংবেদনশীল API বা HTML ডেটা ক্যাশ না করে স্ট্যাটিক-শেল PWA ইনস্টল করা, এবং `/api/v1/*` দিয়ে নেটিভ অ্যাপ যুক্ত করা।

## ১. মোবাইল রেসপন্সিভ লেআউট ও বটম নেভিগেশন (`<= ৬৪০ পিক্সেল`)

- **ব্রেকপয়েন্ট:** `1024 px` (ট্যাবলেট গ্রিড) এবং `640 px` (ফোন লেআউট)।
- **বটম নেভিগেশন বার:** লগইন করা অবস্থায় ফোনে (`<= 640 px`) নিচে স্থির বার দেখা যায় (`Home`, `Tasks`, `Inbox`, `Time`, `More`), এবং কন্টেন্টের নিচে পর্যাপ্ত প্যাডিং থাকে যাতে কোনো বাটন বা টোস্ট ঢেকে না যায়।
  - **Home:** `overview.view` অনুমতি থাকলে `/overview`, নইলে `/`-এ নিয়ে যায়।
  - **Tasks / Inbox / Time:** ব্যবহারকারীর রোল অনুমতি (`production.view`, `inbox.view`, `time.view`) অনুযায়ী প্রদর্শিত হয়।
  - **More ড্রয়ার:** ব্যবহারকারীর অনুমোদিত সব মডিউল (`Home`, `Work`, `Sales`, `Team`, `Money`, `System`) গ্রুপ আকারে দেখায় এবং দ্রুত **Search / Jump** ও **Toggle Theme** (Dark ডিফল্ট / Light সমতা) দেয়।
- **কার্ড-ভিত্তিক টেবিল ও ৪৪ পিক্সেল টার্গেট:** ৬৪০ পিক্সেলের নিচে `.br-table-wrap` টেবিলের প্রতিটি সারি `data-label` শিরোনামসহ কার্ড আকারে সাজানো থাকে এবং সব বাটন, ইনপুট, সিলেক্ট ও টাইমার বাটন কমপক্ষে `44 px` উচ্চতার হয় (`375 px` স্ক্রিনে কোনো অনুভূমিক স্ক্রল থাকে না)।

## ২. মূল ৮টি মোবাইল ফ্লো (`৩৭৫ পিক্সেল`)

১. **My Tasks ও Board (`/production`):** এক সময়ে একটি স্ট্যাটাস কলাম; অনুভূমিক সোয়াইপ বা উপরের চিপ দিয়ে কলাম বদলানো যায়; স্ট্যাটাস চিপে ট্যাপ বা কার্ডে লং-প্রেস (`520 ms`) করলে **Set Status** পিকার খোলে; টাস্ক ভিউ পূর্ণ স্ক্রিনে খোলে।
২. **Time (`/time`):** বড় Start/Stop টাইমার বাটন, আজকের এন্ট্রি কার্ড হিসেবে (৪৪ পিক্সেল Edit/Void বাটনসহ), এবং সহজ ম্যানুয়াল টাইম ফর্ম।
৩. **Approvals (`/admin`):** ডুয়াল-কন্ট্রোল অনুমোদন কার্ড আকারে গুরুত্বপূর্ণ তথ্য ও Approve/Reject বাটনসহ।
৪. **Attendance (`/attendance`):** দ্রুত Check In / Check Out বাটন, ১-ট্যাপ **Explain Late** বাটন, এবং সরাসরি **Leave Request** (`/leave-calendar`) লিংক।
৫. **Deals (`/crm/pipeline`):** এক সময়ে একটি স্টেজ কলাম (সোয়াইপ সমর্থনসহ), পূর্ণ স্ক্রিন ডিল ড্রয়ার (`Log call`, `Move Stage...`), ও টেবিল ভিউ।
৬. **Overview ও Inbox (`/overview`, `/inbox`):** এক-কলামের ক্লিকেবল KPI টাইলস ও স্ট্যাক করা ইনবক্স সারি (`All`, `Approvals`, `Notifications`, `Mentions` ফিল্টারসহ)।

## ৩. ইনস্টলযোগ্য PWA শেল ও গোপনীয়তা নীতি (`static/manifest.webmanifest`, `static/sw.js`)

- **ইনস্টল:** Android-এ Chrome/Edge বা iOS-এ Safari থেকে **Install App** / **Add to Home Screen** ব্যবহার করুন। ম্যানিফেস্টে `display: "standalone"`, `start_url: "/"` এবং `#090b0f` থিম রঙ নির্ধারিত আছে।
- **কঠোর স্ট্যাটিক-শেল সার্ভিস ওয়ার্কার (`static/sw.js`):**
  - **শুধুমাত্র** `/static/`-এর GET স্ট্যাটিক ফাইল (`CSS`, `JS`, ফন্ট, SVG আইকন, `manifest.webmanifest`) ক্যাশ করে।
  - `/api/*`, `*/api/*`, কোনো `POST`/`PATCH`/`PUT`/`DELETE` অনুরোধ বা ব্যক্তিগত/আর্থিক ডেটাযুক্ত কোনো HTML পেজ (`text/html`) **কখনোই ক্যাশ করে না**।

## ৪. `/api/v1/` নেটিভ অ্যাপ API ও টোকেন অথ

- **টোকেন অথ:**
  - `POST /api/v1/auth/token`: `email`, `password` এবং (MFA চালু থাকলে) `totp_code` ও `device_id`/`platform` (`android|ios|web`) দিয়ে স্বল্প-মেয়াদী HMAC Bearer `access_token` (`900` সেকেন্ড) ও ডাটাবেজ-সংরক্ষিত `refresh_token` (`30` দিন) ইস্যু করে।
  - `POST /api/v1/auth/refresh` এবং `POST /api/v1/auth/revoke` দিয়ে টোকেন নবায়ন ও ডিভাইস-ভিত্তিক বাতিল করা যায়।
- **API মানদণ্ড:**
  - অভিন্ন এরর কাঠামো: `{"error": {"code": "...", "message": "...", "fields": {...}}, "request_id": "..."}`।
  - তালিকা এন্ডপয়েন্টে কার্সর পেজিনেশন (`cursor`, `limit`) ও `updated_since` সিঙ্ক; এডিটে `updated_at` ভিত্তিক `409` কনকারেন্সি পরীক্ষা; এবং তৈরি-করা `POST` রিকোয়েস্টে `Idempotency-Key` সমর্থন।
  - `GET /api/v1/openapi.json` (এবং `docs/api/openapi.json`) লাইভ OpenAPI 3.1 স্পেক সরবরাহ করে।
- **পুশ ডিভাইস রেজিস্ট্রেশন (`POST /api/v1/devices/register`):** পুশ টোকেন Vault দিয়ে এনক্রিপ্ট করে রাখে (`api_devices.push_token_encrypted`); `PushNotificationAdapter` (FCM/APNs) ডিফল্টভাবে নিষ্ক্রিয় (`API_V1_PUSH_ENABLED=off`)।
