# SOP-14: CRM v3, সিকোয়েন্স, AI Queue, Executive Overview ও অটোমেশন চেইন (A-D)

> **উদ্দেশ্য:** সমন্বিত Sales ওয়ার্কস্পেস (`CRM_UI=v3`), অনুমোদন-ভিত্তিক AI Queue ও কেবল পঠনযোগ্য Business Q&A, রোল-নিয়ন্ত্রিত Executive Overview ও Weekly CEO Report, এবং মানব-অনুমোদন ধাপসহ Automation v2 প্লেবুক (Chain A–D) পরিচালনা করা।

## ১. ফিচার ফ্ল্যাগ (`CRM_UI=v2|v3`)

- **`CRM_UI=v2` (ডিফল্ট):** পুরোনো v2 CRM, Outreach, AI Command Center ও Overview অপরিবর্তিত রাখে এবং কোনো v3 CRM CSS/JS লোড করে না।
- **`CRM_UI=v3`:** গ্রুপকৃত **Sales** নেভিগেশন (`Deals`, `People`, `Organizations`, `Meetings`, `Sequences`, `Replies`, `Proposals`, `Clients`, `Website`), Deals বোর্ড ও টেবিল ভিউ, ৩-কলাম রেকর্ড পেজ, সমন্বিত Sequences ও YouTube প্রস্পেক্টিং, **AI Queue** ও read-only Q&A, এবং রোল-ভিত্তিক Overview টাইলস চালু করে।

## ২. ডিলস বোর্ড, শর্তাবলি ও ৩-কলাম রেকর্ড পেজ (`/crm/pipeline`, `/crm/organizations/<id>`, `/crm/people/<id>`)

১. **ডিলস বোর্ড ও টেবিল:** **Sales -> Deals** (`/crm/pipeline`) খুলুন। **Board** (ডিফল্ট) ও **Table** ভিউয়ের মধ্যে পরিবর্তন করুন।
   - **লাল ব্যাজ (`No next activity`):** স্টেজে `requires_next_action=TRUE` থাকলে এবং `next_action` ফাঁকা থাকলে দেখাবে।
   - **কমলা ব্যাজ (`Aging Xd`):** স্টেজে থাকার দিন (`days_in_stage`) `max_age_days` অতিক্রম করলে দেখাবে।
২. **স্টেজ পরিবর্তনের গার্ডরেইল:** কোনো ডিলকে এমন স্টেজে সরালে যেখানে `required_fields` (`organization_id`, `estimated_budget`, `next_action`, `lost_reason`) বাকি আছে, নীরবে ব্যর্থ না হয়ে **Missing Fields** মোডাল খুলে যাবে। **Lost** করতে `lost_reason` দেওয়া বাধ্যতামূলক।
৩. **৩-কলাম রেকর্ড ভিউ:** যেকোনো ডিল কার্ড বা Organization / Person পেজ খুলুন:
   - **বাম কলাম:** ইনলাইন এডিটযোগ্য তথ্য (`PATCH /crm/api/v3/records/<kind>/<id>`) ও ইমেইল/ইউটিউব তথ্য।
   - **মাঝের কলাম:** সমন্বিত অ্যাক্টিভিটি স্ট্রিম (`All`, `Calls`, `Emails`, `Meetings`, `Notes`, `Stage`, `AI`) ও নোট যোগ।
   - **ডান কলাম:** Organization **Client Health** (অন-টাইম ডেলিভারি %, ভিডিওপ্রতি রিভিশন, অর্থ পরিশোধের গড় দিন [অনুমতি থাকলে], শেষ যোগাযোগ, ওপেন ডিল, সক্রিয় রিটেইনার) + সম্পর্কিত রেকর্ড + Quick Actions (**Log call**, **Copy booking link**, **Draft email**, **Create proposal**, **Add task**)।
৪. **Contact ও Lead ডেটাবেস (`/crm`, `/crm/people`):** AND/OR ফিল্টার, **Saved Views**, **Columns** পিকার, ইমপোর্টের আগে **CSV Import Dedupe Preview**, এবং `crm.export` অনুমতি-সাপেক্ষ **Export CSV** ব্যবহার করুন।

## ৩. সিকোয়েন্স, মেইলবক্স হেলথ ও YouTube প্রস্পেক্টিং (`/outreach`, `/outreach/inbox`)

- **Sequences:** ধাপ, বিলম্ব (delay), মেইলবক্স পুল, দৈনিক সীমা এবং প্রতিটি ধাপের পরিসংখ্যান (`sent`, `opened`, `replied`, `bounced`) দেখুন ও যোগ করুন।
- **Mailbox Health ও DNS:** দৈনিক ক্যাপ ব্যবহার (`sent_today / daily_cap`), পজ অবস্থা এবং SPF/DKIM/DMARC/MX ফলাফল দেখুন।
- **Saved YouTube Searches ও Prospect Queue (Chain D):** সাপ্তাহিক `crm.youtube_daily_quota_units` সীমার মধ্যে চ্যানেল খুঁজুন, **BD Prospect Review Queue** থেকে ডুপ্লিকেট বাদ দেওয়া ও স্কোর করা তালিকা যাচাই করে **Approve & Enroll** বা **Reject** (কারণসহ) করুন।
- **Replies (`/outreach/inbox`):** উত্তর প্রাপ্য থ্রেড আগে দেখুন, ক্যাটাগরি ঠিক করুন (`interested` হলে অটোমেশন বুকিং লিংকসহ ড্রাফট তৈরি করে অনুমোদনের জন্য রাখবে) এবং রিপ্লাই ড্রাফট করুন।

## ৪. AI Queue ও Read-Only Business Q&A (`/ai`)

- **অনুমোদন-প্রথম কিউ:** সব AI প্রস্তাব (ইমেইল ড্রাফট, লিড স্কোর, চ্যানেল অডিট, ফলো-আপ/ক্লায়েন্ট ডাইজেস্ট) **AI Queue**-তে **Approve**, **Edit**, ও **Reject** বাটনসহ অপেক্ষা করে। Owner কোনো ক্লায়েন্টকে `clients.auto_send_client_ids`-এ যুক্ত না করা পর্যন্ত কোনো ইমেইল স্বয়ংক্রিয়ভাবে যায় না।
- **Read-Only Business Q&A:** `POST /ai/api/v3/qa`-তে ব্যবসার তথ্য নিয়ে প্রশ্ন করুন। এতে send, pay বা delete-এর কোনো টুল নেই এবং `accounting.view` ছাড়া ইনভয়েস তথ্য লুকানো থাকে।

## ৫. Executive Overview ও Weekly CEO Report (`/overview`)

- উপরের KPI টাইলস ক্লিক করে সংশ্লিষ্ট ফিল্টার্ড পেজে যাওয়া যায়; `accounting.view` না থাকলে টাকার টাইলস (`Cash in bank`, `Receivables overdue`, `Retainer MRR`, `Revenue MTD`) দেখা যায় না।
- নিচে **Production at risk**, **Goals**, **Needs you** (অপেক্ষমাণ অ্যাপ্রুভাল, মেয়াদোত্তীর্ণ ডেলিভারেবল, নেক্সট-স্টেপবিহীন ডিল), **Points Leaderboard** এবং প্রতি সোমবার সকাল ১০:০০ `Asia/Dhaka` সময়ে তৈরি হওয়া **Weekly CEO Report** প্রিভিউ থাকে (`bi.view`)।

## ৬. Automation v2 প্লেবুক (Chain A–D)

Settings-এ `automations.playbooks_enabled` দিয়ে নিয়ন্ত্রণযোগ্য (অ্যাপ্রুভাল দেওয়া, টাকা পাঠানো, আর্থিক রেকর্ড ভয়েড বা বেতন/ব্যাংক তথ্য পরিবর্তন সর্বদা নিষিদ্ধ):
- **Chain A (Onboarding):** `proposal.signed` বা `deal.won` হলে ক্লায়েন্ট চিহ্নিত করা, কন্ট্রাক্ট ড্রাফট (ডুয়াল-কন্ট্রোল), প্রজেক্ট ও কর্মদিবস-ভিত্তিক ডেলিভারেবল তৈরি, PM নির্ধারণ, ডিপোজিট ইনভয়েস ড্রাফট, অনবোর্ডিং চেকলিস্ট এবং ওয়েলকাম ড্রাফট AI Queue-তে রাখা।
- **Chain B (Task Follow-Up):** `to_do`-তে এডিটর সাজেস্ট/অ্যাসাইন, ৮/১৬ ঘণ্টার স্থবির টাস্ক নাজ, ৪ ঘণ্টার রিভিউ নাজ এবং ৪৮ ঘণ্টার `client.feedback_overdue` ফলো-আপ ড্রাফট AI Queue-তে যোগ।
- **Chain C (Billing & Payroll):** `completed` ডেলিভারেবল ও অনুমোদিত ওভারেজ ফি মাসিক ড্রাফট ইনভয়েসে যোগ, ৩/৭/১৪ দিনের বকেয়া ডানিং ড্রাফট, পেমেন্ট রসিদ ড্রাফট এবং `POST /payroll/api/v3/attendance-close`-এ Engine v2 পে-রোল ড্রাফট তৈরি (ডুয়াল-কন্ট্রোল অনুমোদন বাধ্যতামূলক)।
- **Chain D (Prospecting & Reporting):** সাপ্তাহিক YouTube রিফ্রেশ -> BD কিউ -> ক্যাপড সিকোয়েন্স -> আগ্রহী রিপ্লাইতে বুকিং ড্রাফট -> সোমবার সকাল ১০:০০-এ CEO রিপোর্ট।
