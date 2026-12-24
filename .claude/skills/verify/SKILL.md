---
name: verify
description: Check a finished change in this repository by running the real digest commands on a synthetic inbox and reading the resulting Telegram messages. Use before handing over or opening a PR for any change that can affect mail sync, parsing, digests, reminders, Telegram commands or message text.
---

# Verify the digests

Follow "Verify before handing work over" in [AGENTS.md](../../../AGENTS.md). It is the single
source for the steps, shared with Codex; do not copy them here.

Start with:

```bash
.venv/bin/python scripts/verify_digest.py
```

Then read every affected message as the person receiving it on a phone would. A green result
line with a message that reads wrong is a failed verification: report it.
