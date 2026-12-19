#!/usr/bin/env python3
"""Buffer account ke channels ki ID dikhata hai (BUFFER_CHANNEL_IDS banane ke liye)."""
import os
import sys
import json
import requests

API = "https://api.buffer.com"


def gql(query):
    key = os.getenv("BUFFER_API_KEY")
    if not key:
        sys.exit("BUFFER_API_KEY secret nahi mila. GitHub Settings > Secrets me banao.")
    r = requests.post(API, headers={"Authorization": f"Bearer {key}",
                                    "Content-Type": "application/json"},
                      json={"query": query}, timeout=60)
    try:
        data = r.json()
    except ValueError:
        sys.exit(f"Buffer ka jawab samajh nahi aaya (HTTP {r.status_code}): {r.text[:200]}")
    if data.get("errors"):
        sys.exit("Buffer error: " + data["errors"][0].get("message", str(data["errors"][0])))
    return data["data"]


orgs = gql("query { account { organizations { id name } } }")["account"]["organizations"]
if not orgs:
    sys.exit("Is Buffer account me koi organization nahi mili.")

wanted = []
for org in orgs:
    print(f"\nOrganization: {org['name']}   (ID: {org['id']})")
    q = "query { channels(input: { organizationId: %s }) { id name service } }" % json.dumps(org["id"])
    for c in gql(q)["channels"]:
        print(f"   Channel: {c['name']:<30} service: {c['service']:<10} ID: {c['id']}")
        if c["service"] in ("instagram", "facebook"):
            wanted.append(c["id"])

print("\n--------------------------------------------------")
print("Instagram + Facebook ke liye BUFFER_CHANNEL_IDS me ye daalo:")
print(",".join(wanted) if wanted else "(koi Instagram/Facebook channel nahi mila)")
print("--------------------------------------------------")
