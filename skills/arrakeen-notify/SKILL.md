---
name: arrakeen-notify
description: Post a notice to the user's Arrakeen page when something needs them personally and they could otherwise miss it - a decision or manual step (login, approval, payment, physical action) left open when the session ends or runs unattended, a result they asked to read, or a deadline. Also use it to close such a notice once it is resolved. Not for progress, routine completion or anything you can do yourself.
---

# Post a notice

A notice stays in the user's list until they deal with it. Every needless one makes the list worth
less, so most sessions post none.

## Post only when both are true
1. The user must do or read it personally:
   - a decision only they can make, and the session has ended or runs unattended
   - a manual step: a login, an approval, a payment, something physical
   - a result they asked to read
   - a deadline they have to meet
2. They could miss it otherwise.

## Do not post
- progress, or that a task is finished
- anything you can do or find out yourself
- anything already being answered in the live conversation
- a request for permission. A notice is not an approval and brings no answer back: use the normal
  permission prompt, and never go ahead because a notice was posted or closed.

## How

    python3 "/path/to/arrakeen/notices.py" add --kind todo --priority normal \
      --key orders-api-renew-certificate \
      --title "Renew the certificate of the orders API before 14 March" \
      --body "It expires on 14 March and the renewal needs your login.
    Steps: open the link, sign in, choose Renew. Nothing else is waiting for this." \
      --link https://example.com/certificates --source "orders-api"

- **kind**: `todo` if they must act or decide, `read` if reading is all.
- **priority**: `high` only if waiting until tomorrow does harm. `normal` is the default. `low` if any
  time will do.
- **title**: starts with a verb and makes sense weeks later without this conversation. Name the thing,
  not "the issue above".
- **body**: why it matters, the exact steps or options with your recommendation, and the deadline.
  Plain text, up to 4000 characters. For long text use `--body-file FILE`, or `-` for stdin.
- **key**: a stable name of the matter: project and topic, no date and no session id. The same key
  updates the notice, so look at `list` before you post about something older. A post replaces the
  whole notice: repeat every part that still holds.
- **secrets**: never include passwords, tokens or private keys. Say where to find them. The masking is
  only a safety net.

The command prints the key. An error is one line that says what to change. If it cannot be fixed, tell
the user in your final answer instead.

## Close it when it is resolved

    python3 "/path/to/arrakeen/notices.py" done orders-api-renew-certificate

Do this as soon as you see that the matter is settled or no longer applies. Close only notices about
your own work. `list` shows the open ones, `--help` explains the rest.
