---
description: Save bounded Manager state and resume through Asst. Manager
---

Use existing context to save state; do not re-explore history at the context limit.
REWRITE docs/session-state/manager-now.md at each save, never append (cap 1,200 words; the validator fails above it): waiting on Ed, ordered next actions, in flight with branch/head, releases and holds, approvals in force (exact words), verification owed, crons, marching instruction verbatim. Timestamped history goes to docs/session-state/manager-log-YYYY-MM-DD.md, never read at startup. Preserve the marching instruction verbatim from the already-loaded consolidated description. Resolve stale pending entries against manager-decisions.md before saving.
Update manager-decisions.md when decisions changed. Preserve exact words/source/date/scope/environment, supersession and affected tasks; do not invent approvals. Save historical detail separately. Never rewrite the task map for handover.

Write a pointer docs/session-state/manager-<sid8>.md under 1 KB: save time (UTC), role, absolute checkout/Now/decisions/log paths, model, Asst. Manager ID, main HEAD (BE and FE), open PRs, "Rulings read through: <heading>", and one first action that is true at save. Write it after Now (the validator fails if the pointer is older than Now). Do not chain earlier snapshots. At normal context, run the read-only scripts/manager_context.py validator; at an emergency save first and mark validation owed. No exploratory reads merely to fill fields.

Finish pending replies and at-limit Supervisor handovers. Send Asst. Manager a message beginning HANDOVER PROMPT followed by the short prompt from docs/runbooks/manager-resume-prompt.txt, substituting absolute paths and IDs already known. Retries reuse that same prompt unchanged. Asst waits one minute, then sends every 30 seconds, max 60 until “I'm IN.”
Clear self and end the turn immediately with no queued messages; old conversation never acknowledges “I'm IN.” If clear is refused preserve files; respect runtime permissions. Fallback: give Coach Ed /clear and ready-to-paste prompt; this counts as an owner action under the gate (brief §1), so send it.
No new model, authority, release or approval workflow is introduced by handover.

Preserve pending owner-request IDs, exact scope, sent-at evidence and material changes in compact current state. Resume uses docs/runbooks/manager-owner-attention.md; do not reannounce Supervisor progress or re-send unchanged asks.

Visible-message gate: the single copy is the "Visible-message gate" paragraph in .claude/briefs/manager.md; apply it before every unsolicited visible reply.
