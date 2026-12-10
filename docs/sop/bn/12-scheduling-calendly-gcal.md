# SOP-12: শিডিউলিং, Calendly ওয়েবহুক এবং Google Calendar টু-ওয়ে সিঙ্ক

> **উদ্দেশ্য:** মূল ওয়েবসাইটে `Get a call` দিয়ে কল বুকিং, `CALENDLY_WEBHOOKS=on` ওয়েবহুক প্রসেসিং, কল প্রেপ/আউটকাম টাস্ক এবং Google Calendar টু-ওয়ে ওয়াচ সিঙ্ক পরিচালনার নিয়ম নির্ধারণ করা।

## ১. মূল সাইট `Get a call` ও বুকিং নীতি (D9)

- ERP-এর ভেতরে নিজস্ব বুকিং স্লট পেজ হোস্ট করা হবে না। সব কল বুকিং **Integrations Hub -> Calendly**-তে সেট করা `https://` Calendly URL-এ পাঠাবে।
- `/site`-এর হেডার ও হিরোতে **Get a call** এবং কনট্যাক্ট ফর্ম সাবমিটের পর **Book a call now** বাটন দেখাবে, যেখানে নাম, ইমেইল ও `utm_*` প্যারামিটার স্বয়ংক্রিয়ভাবে প্রি-ফিল থাকবে।

## ২. Calendly ওয়েবহুক সেটআপ (`Integrations Hub`)

1. `/integrations`-এ এনক্রিপ্টেড Personal Access Token, Webhook Signing Key, Organization URI এবং পাবলিক Scheduling URL সেভ করার পর পরিবেশ ভেরিয়েবলে `CALENDLY_WEBHOOKS=on` চালু করুন। (ডিফল্ট `off` থাকলে `POST /api/v1/webhooks/calendly` নিরাপদে `404` রিটার্ন করবে।)
2. প্রতিটি রিকোয়েস্টে `Calendly-Webhook-Signature: t=<unix>,v1=<hex>` ৩ মিনিটের রিপ্লে উইন্ডোর মধ্যে constant-time HMAC-SHA256 দিয়ে যাচাই হয় (`401` অননুমোদিত হলে) এবং `webhook_receipts`-এ ডুপ্লিকেট রোধ হয়।
3. **ইভেন্ট হ্যান্ডলিং:**
   - `invitee.created`: কনট্যাক্ট (`crm_people`), অর্গানাইজেশন ও ডিল (`discovery`) তৈরি/ম্যাচ করে, ইমেইল বা `assignment_rules` থেকে হোস্ট নির্ধারণ করে, UTC-তে `meetings` রেকর্ড রাখে, কলের ২ ঘণ্টা আগে `"Prep: call with <name>"` (১৫ মিনিট আগে রিমাইন্ডার ও `_untrusted()` অ্যাপ্রুভ-ফার্স্ট AI ব্রিফসহ) এবং কল শেষে ৩০ মিনিট পর `"Log call outcome"` টাস্ক তৈরি করে।
   - `invitee.canceled` (রিশিডিউল): পুরোনো মিটিং `canceled` করে নতুন মিটিংয়ে `rescheduled_from_id` লিংক করে এবং টাস্কগুলো নতুন সময়ে সরিয়ে নেয়। সাধারণ ক্যানসেল বা `invitee_no_show.created` ফলো-আপ টাস্ক ও পেন্ডিং AI ড্রাফট তৈরি করে।
   - `routing_form_submission.created`: বুকিং ছাড়াই কনট্যাক্ট ও ডিল তৈরি করে।

## ৩. CRM Meetings ও কল আউটকাম লগিং (`/crm/meetings`, `/calendar`)

- **Sales -> Meetings** (`/crm/meetings`) অথবা `/calendar`-এ **Meetings** লেয়ার চালু করে `Asia/Dhaka` সময়ে কল তালিকা দেখুন।
- কল শেষে **Log Outcome** ক্লিক করে স্ট্যাটাস (`completed`, `follow_up`, `no_show`, `canceled`), ডিল ভ্যালু এবং পরবর্তী ফলো-আপ তারিখ সেভ করুন।
- শিডিউল করা `meetings` সময় স্বয়ংক্রিয়ভাবে `/capacity` ওয়ার্কলোড ম্যাট্রিক্সের দৈনিক ক্যাপাসিটি থেকে বিয়োগ হয়।

## ৪. Google Calendar টু-ওয়ে সিঙ্ক ও গোপনীয়তা

- Google পুশ নোটিফিকেশন (`POST /api/v1/webhooks/google-calendar`) `calendar_watch_channels.token_hash` যাচাই করে এনক্রিপ্টেড `sync_token_encrypted` দিয়ে ইনক্রিমেন্টাল পুল চালায়; `410` (`SyncTokenInvalid`) পেলে পূর্ণ উইন্ডো রিসিঙ্ক করে।
- একই কলের Google ইভেন্ট `external_object_links`-এ যুক্ত হয়ে Calendly মিটিংয়ের সাথে ডুপ্লিকেট হওয়া প্রতিরোধ করে।
- ব্যক্তিগত ইভেন্ট (`visibility='restricted'`) শুধু মালিক (`owner_user_id`) ও HR/Admin পূর্ণ দেখতে পাবেন; সহকর্মীদের ক্যালেন্ডারে তা `"Busy"` হিসেবে দেখাবে।
- দৈনিক ওয়ার্কার ৪৮ ঘণ্টার মধ্যে মেয়াদোত্তীর্ণ ওয়াচ চ্যানেল নবায়ন (`calendar_watch_renewal`) এবং ৯০ দিনের পুরোনো `webhook_receipts` পরিষ্কার করে।
