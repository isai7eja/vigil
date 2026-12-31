# 0038. Two-way Slack: thread follow-ups and reaction feedback

Status: accepted (implemented, no real Slack workspace touched): **please review**

## What it does
- A reply in the thread of a published investigation becomes **one follow-up investigation**. Its brief
  carries the question (not who asked; that stays on the job timeline) and the previous run's summary, findings (claim + severity) and next
  steps. It is answered **in the same thread** (`thread_ts` = the thread root), headed "Follow-up answer"
  with every line of the question quoted (escaped; Slack's own `&amp;` escaping undone first), so a
  reply cannot make the bot appear to state a finding. A follow-up that failed or was refused shows its state instead.
- An emoji reaction on our message is **feedback**: 👍 / ✅ = helpful, 👎 / ❌ = not helpful (lists in
  `slack.positive_reactions` / `negative_reactions`, must not overlap; skin-tone variants count). It is a
  **vote per (job, user, helpful|not_helpful)**: the same person adding 👍 and ✅ is one vote; removing the
  last such reaction takes the vote back; a remove without an add changes nothing. Votes are kept per
  fingerprint (`feedback:{fingerprint}`, newest `slack.feedback_history`), and each change goes on the job's
  timeline (also capped at `feedback_history` entries). The next brief for that fingerprint gets the counts
  only, never who voted, so the agent knows its earlier answer was judged unhelpful and digs differently.

## Security
- `POST /slack/events` verifies the Slack v0 signature (HMAC-SHA256 over `v0:{timestamp}:{raw body}`,
  constant-time compare) and rejects requests older than `slack.max_event_age_s` (300 s) — replay protection.
- No signing secret configured → 503 for every request (fail closed). Bad, missing or stale signature → 401.
- Slack retries the same event; `slack-event:{event_id}` dedupes it, so one reply is one follow-up. The id
  is claimed only for events that change state, and released if handling fails, so a retry after a
  database error is processed instead of being dropped as a duplicate. Event ids are pruned after
  `slack.event_keep_s` (1 day); thread maps and follow-up counters with the investigation artifacts.
- Bodies over `slack.max_body_bytes` are refused (413) before any hashing. Payloads are parsed into typed
  models; anything that is not a Slack Events object is a 400.
- Bot messages, edits/other subtypes, top-level channel messages and threads we did not start are ignored.
  A thread belonging to another cluster's investigation is ignored (each cluster's api answers its own).
- At most `slack.max_follow_ups_per_thread` (3) follow-ups per thread; the question is cut to
  `slack.max_question_chars`. This bounds agent cost from a chatty thread.
- **The question text is never evidence.** Numbers in `follow_up` / `feedback` brief keys cannot back a
  finding — otherwise "we saw 4321 MiB" in a reply could be cited as if it were measured.

## Dev setup (no real Slack)
- Dev publishers write the Block Kit message to a file. To make threads work, the file publisher gives each
  message a synthetic `ts` (epoch seconds) and records `slack-message:{channel}:{ts}` and
  `slack-thread:{channel}:{root ts}` → job, as the real poster will with the `ts` Slack returns.
- `dev/slack-secret.sh` creates a random signing secret in the cluster (never in git);
  `dev/slack-sim.py` sends signed replies and reactions to the api, exactly as Slack would.

## Real posting (built, tested against the throwaway workspace)
- `slack.post_investigations` (off by default) + `SLACK_BOT_TOKEN`: investigations are posted with
  `chat.postMessage`; the channel id and `ts` Slack returns are recorded, so replies and reactions map back.
  `SLACK_CHANNEL` pins every post to a test channel. A refused post keeps the job state, stores the error
  on the job and the rendered message (with the error) as an artifact.
- `dev/with-local-secrets.sh <cmd>` runs a command with `local-secrets.yaml` (git/docker-ignored) as env.
- Live: investigation `71c327ad` was posted to the test channel and its thread recorded.

## Not done (needs a real Slack app)
- Inbound from the real workspace needs Socket Mode (an `xapp-` token) and a small bridge that signs each
  event with the signing secret and posts it to `/slack/events`; not built until that token exists.
- Slack app manifest (event subscriptions `message.channels`, `reaction_added`, `reaction_removed`).

## Alternatives rejected
- Slash commands / interactive buttons: need public interactivity URLs and more scopes; thread replies are
  what people already do.
- Re-running the full investigation for each reply: costlier and loses the "answer the question asked" focus.
