#!/usr/bin/env python3
"""Telegram jodne ki madad: bot ko jaanch kar chat ID batata hai, ya test message bhejta hai."""
import os
import sys
import requests

token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
chat = (os.getenv("TELEGRAM_CHAT_ID") or "").strip()
if not token:
    sys.exit("TELEGRAM_BOT_TOKEN secret nahi mila. GitHub Settings > Secrets me banao.")

api = f"https://api.telegram.org/bot{token}"
me = requests.get(f"{api}/getMe", timeout=20).json()
if not me.get("ok"):
    sys.exit("Token galat lag raha hai: " + str(me.get("description")))
print("Bot mil gaya: @" + me["result"]["username"])

if not chat:
    updates = requests.get(f"{api}/getUpdates", timeout=20).json().get("result", [])
    seen = {}
    for u in updates:
        m = u.get("message") or u.get("channel_post") or {}
        c = m.get("chat")
        if c:
            seen[c["id"]] = c.get("title") or c.get("first_name") or c.get("username") or "?"
    if not seen:
        sys.exit("\nAbhi koi chat nahi mili. Telegram me apne bot ko kholkar /start bhejo "
                 "(ya bot ko group me jodkar wahan koi message likho), phir ye workflow dobara chalao.")
    print("\nIn chats me se apni wali ki ID TELEGRAM_CHAT_ID secret me daalo:")
    for cid, name in seen.items():
        print(f"   {cid}    ({name})")
else:
    r = requests.post(f"{api}/sendMessage", timeout=20,
                      data={"chat_id": chat, "text": "✅ Telegram jud gaya! Video Bot ke sandesh yahin aayenge."})
    if r.status_code == 200:
        print("Test message bhej diya. Telegram check karo.")
    else:
        sys.exit(f"Message nahi gaya (HTTP {r.status_code}): {r.text[:200]}\n"
                 "Chat ID sahi hai? Aapne bot ko /start bheja hai?")
