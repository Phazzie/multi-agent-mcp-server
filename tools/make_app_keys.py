"""Make one secret key per app for Trio Hub (contract seam 1).

Run it on your own computer:  python tools/make_app_keys.py
It prints:
  1. each app's key: give each app only its own key (it goes in that app's hub URL);
  2. the TRIO_APP_KEYS line for Vercel, which holds fingerprints only, never keys.
Nothing is saved to disk. Run it again to replace every key.
"""
import hashlib
import secrets
import sys

APPS = sys.argv[1:] or [
    "claude-code", "muse", "grok-bot", "cursor", "claude-duet",
    "studio-brain", "ticket-writer", "video-runner",
]

pairs = []
print("Keys (keep these secret, one per app):\n")
for app in APPS:
    key = secrets.token_urlsafe(24)
    pairs.append(f"{app}={hashlib.sha256(key.encode()).hexdigest()}")
    print(f"  {app:14} {key}")
print("\nVercel environment variable TRIO_APP_KEYS (safe to store, fingerprints only):\n")
print("  " + ",".join(pairs))
