# Correcting a fraternity member's email

For two cases only: a member lost both the password and the mailbox, or the first admin's email was mistyped when the site was set up. Fraternity sites only. A member who can still sign in changes their own email in their account; a member who still has the mailbox uses Forgot password.

**Every real run (`--apply`) on staging or production needs Coach Ed's word each time.** A word given for one run does not cover the next.

## Who confirms the person

No code can tell whether the person asking is the member.

- A member: a fraternity administrator the operator already knows confirms the person, through a contact already on file. Never through a contact given in the request itself.
- The first admin: the client's account owner confirms.

No confirmation, no run.

## Run it, dry run first

Run it in a temporary container. The arguments go into the Bunny container's startup command, so **both emails stay in Bunny's container configuration until the container is deleted**. Delete it as soon as the run is read back. On staging, see `docs/runbooks/migrations.md`, "Reading the migration state on staging"; for production, see "On production" below. A staging `--apply` run follows the same job rules as the steps under "On production" below: dry run first and read back, a guard against a second apply because Bunny may restart the container, print `done` and idle, delete the container afterwards, and never re-run a job that applied.

```
python manage.py fraternity_correct_email --site SITE_ID --current-email OLD --new-email NEW \
    --repeat-new-email NEW --actor STAFF_USERNAME --reason "TEXT"
```

- `--actor` is your active staff user. `--reason` is kept in the operator audit: write no name, email or number in it. The command refuses a reason that holds "@"; it cannot spot a name or a number.
- Without `--apply` nothing is written or sent, and every refusal already shows. Read the masked emails and the warnings back, and read the new email back to whoever confirmed the person.
- Then the same command with `--apply`, after Coach Ed's word.

If it says a waiting claim uses the new email, an admin rejects that claim.

It refuses a member who is suspended or deactivated (an admin restores them first) and an email another fraternity member holds. If it says no member has the current email, look up the current one again: the member may have just changed it.

## On production

**These written steps are no approval. Each real run needs Coach Ed's word each time.**

The run is a temporary container named `oneoff`: read `docs/runbooks/bunny-production.md`, "Production one-off containers", and follow all of it. **It takes production down twice**, 1 to 3 minutes each, when the container is added and when it is removed. Never run it during a release.

1. Read the new email back to whoever confirmed the person. Get Coach Ed's word, and tell him before the run what it changes and about the two outages.
2. Check that no `oneoff` container exists and that `/readyz/` answers 200. Otherwise stop.
3. The job uses the image and environment `api` runs now, with its startup command replaced so that `init-api.sh` does not run (`docs/runbooks/migrations.md`).
4. It does the dry run first and reads it back: the member id, the masked emails and the warnings. It applies (`--apply`) only if that is what was expected, then reads back and logs the masked before and after values. It guards against a second apply, since Bunny may restart the container. It prints `done` and then idles; it never exits.
5. Delete the container, also after an error or a timeout. Wait for `/readyz/` 200 three times in a row.
6. Check that `oneoff` is gone. Record the result, the masked before and after values, `/healthz/` and `/readyz/`, and tell Coach Ed.

Never re-run a job that applied. After a timeout or an unverified write, read the data first.

The local job script also holds both emails: keep it outside the repository in a 0600 file and delete it once the result is recorded. Keep the `APPLIED` marker, which must hold no email.

## What it does

The new email starts unconfirmed, the password is deleted, unused codes stop and every session ends. A confirmed old address is told the email changed; an unconfirmed one is not, because it may belong to a stranger. If that notice cannot be sent the change still stands and the command says so.

## Afterwards

The member opens **Forgot password** with the new email, gets a code there and sets a new password. That confirms the email. Until then nobody can sign in to the account.

A wrong new email gives the account to whoever owns that mailbox. To correct it, run the command again with the wrong address as `--current-email`.
