# SOP-13: ClickUp ইমপোর্ট, প্যারালাল রান এবং অবসর গ্রহণ (ধাপ A-F)

> **উদ্দেশ্য:** ClickUp থেকে টাস্ক, সাবটাস্ক, চেকলিস্ট, কমেন্ট, টাইম এন্ট্রি ও লিংক নিরাপদে StoryZenic Digital ERP-তে (`Production` Board v3) আনা, ড্রিফট মনিটর করা এবং ClickUp বন্ধ করার পূর্ণ নীতিমালা।

## ১. লাইভ ClickUp API / MCP টোকেন সক্রিয় করা

ডিফল্ট অবস্থায় ClickUp অ্যাডাপ্টার **বন্ধ / স্যান্ডবক্স** থাকে এবং কোনো বহিরাগত HTTP কল করে না।

১. Owner (`super_admin`) হিসেবে **Settings -> Integrations Hub** (`/integrations`) খুলুন।
২. **ClickUp Tasks** কার্ডে যান।
৩. **Connect ClickUp Tasks** (OAuth2) ব্যবহার করুন অথবা এনক্রিপ্টেড **Access Token**, **Workspace ID** ও **List ID** দিন; লাইভ কলের জন্য প্রস্তুত হলে **Sandbox** আনচেক করে পাসওয়ার্ড দিয়ে **Save Encrypted** ক্লিক করুন।
৪. যেকোনো ইমপোর্টের আগে কেবল পঠনযোগ্য **A. Inventory** চালিয়ে সংযোগ যাচাই করুন।
৫. MCP দিয়ে পড়ার জন্য **MCP Server & Tokens** থেকে নির্দিষ্ট ব্যবহারকারীর রোল অনুযায়ী স্কোপড টোকেন ইস্যু করুন।

## ২. ছয়-ধাপের ইমপোর্ট ও কাটওভার প্রক্রিয়া (ধাপ A-F)

**Integrations Hub -> ClickUp Importer, Parallel Drift Monitor & Cutover** (`/integrations#clickup-import`) থেকে ক্রমানুসারে চালান:

১. **ধাপ A — Inventory (`POST /integrations/api/clickup/import/inventory`):**
   - স্পেস, ফোল্ডার, লিস্ট, স্ট্যাটাস, কাস্টম ফিল্ড, সদস্য ও স্ট্যাটাসভিত্তিক টাস্ক সংখ্যা পড়ে (ক্লোজড টাস্কসহ; কোনো পরিবর্তন করে না)।
২. **ধাপ B — Mapping ও অনুমোদন (`.../mapping` ও `.../approve-mapping`):**
   - ClickUp স্ট্যাটাসকে ১০টি `work_statuses`-এ ম্যাপ করে, ইমেইল অনুযায়ী সদস্যকে `employees`-এ, লিস্ট বা `"HOLY #136"` প্রিফিক্স অনুযায়ী `clients`-এ (`task_prefix`), কাস্টম ফিল্ড এবং `tags`-এ ম্যাপ করে।
   - Owner অমিলে থাকা সদস্য বা স্ট্যাটাস ঠিক করে ম্যাপিং অনুমোদন করেন।
৩. **ধাপ C — Dry Run (`POST /integrations/api/clickup/import/dry-run`):**
   - প্রোডাকশন `deliverables` টেবিলে কোনো ডেটা না লিখে স্ট্যাটাস অনুযায়ী সংখ্যা, আনম্যাচড ব্যক্তি, ক্লায়েন্টবিহীন টাস্ক, ডুপ্লিকেট এবং বাতিল অ্যাটাচমেন্ট লিংকের রিপোর্ট দেয়।
৪. **ধাপ D — Resumable Import (`POST /integrations/api/clickup/import/run`):**
   - `include_closed=true` সহ টাস্ক, সাবটাস্ক, চেকলিস্ট, প্রতি পেজে ২৫টি করে কমেন্ট (`chatter_messages`), টাইম এন্ট্রি (`time_entries`), `"imported from ClickUp"` হিস্ট্রি এবং **কেবল এক্সটার্নাল লিংক** (`is_valid_external_link` দ্বারা যাচাইকৃত `asset_links`; কোনো ফাইল আপলোড নয়) ইমপোর্ট করে।
   - `external_object_links` দিয়ে পুনরায় চালালেও ডুপ্লিকেট তৈরি হয় না। প্রতি মিনিটে **৮০ রিকোয়েস্টের নিচে** (`৭৫`/মিনিট) গতি নিয়ন্ত্রণ করা হয়।
   - ClickUp থেকে `429` রেট-লিমিট পেলে `cursor_json` চেকপয়েন্ট সংরক্ষণ করে বিরতি নেয়; **D. Import / Resume** ক্লিক করলে ঠিক সেই টাস্ক ও কমেন্ট পেজ থেকে পুনরায় শুরু হয়।
৫. **ধাপ E — Parallel Run ও দৈনিক ড্রিফট রিপোর্ট (`worker.py` `clickup_drift_report`):**
   - ২ থেকে ৪ সপ্তাহ বাইন্ডিং চালু রেখে সমান্তরাল পরিচালনা করুন; ২য় সপ্তাহ থেকে নতুন সব টাস্ক শুধু ERP-তেই তৈরি করুন।
   - ওয়ার্কার প্রতিদিন ERP ও ClickUp তুলনা করে স্ট্যাটাস অমিল (`status_mismatch`) এবং অনুপস্থিত টাস্ক (`missing_in_erp`, `missing_in_clickup`) `clickup_import_issues` ও **My Inbox** (`/inbox`)-এ নোটিফিকেশন পাঠায়।
৬. **ধাপ F — Cutover ও অবসর (`POST /integrations/api/clickup/import/cutover`):**
   - চূড়ান্ত ডেল্টা ইমপোর্ট সম্পন্ন করে `clickup_list_bindings` নিষ্ক্রিয় করে এবং কাটওভার রিপোর্ট তৈরি করে।
   - এরপর Owner ClickUp read-only করে পূর্ণ CSV ব্যাকআপ নেবেন এবং সাবস্ক্রিপশন বাতিল করবেন।

## ৩. ClickUp অবসর গ্রহণের শর্ত (Exit Criteria)

ধাপ F চূড়ান্ত করার আগে নিচের ৪টি শর্ত পূরণ হতে হবে:

১. পরপর **৫ কর্মদিবস জিরো ড্রিফট** (`zero_drift_5_days_met = true`) এবং কোনো অমীমাংসিত `clickup_import_issues` না থাকা।
২. `/production`-এ প্রতিটি সক্রিয় টাস্কে **অ্যাসাইনি**, **ক্লায়েন্ট** ও **ডিউ ডেট** নির্ধারিত থাকা।
৩. টিমের প্রতিটি সদস্য অন্তত একবার ERP-তে লগইন করে একটি কার্ড মুভ করা।
৪. কাটওভার রিপোর্টে **Owner-এর চূড়ান্ত অনুমোদন**।
