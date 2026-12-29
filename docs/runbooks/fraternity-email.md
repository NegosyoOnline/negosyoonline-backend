# Correcting a fraternity member's email

For two cases only: a member lost both the password and the mailbox, or the first admin's email was mistyped when the site was set up. Fraternity sites only. A member who can still sign in changes their own email in their account; a member who still has the mailbox uses Forgot password.

**Every real run (`--apply`) on staging or production needs Coach Ed's word each time.** A word given for one run does not cover the next.

## Who confirms the person

No code can tell whether the person asking is the member.

- A member: a fraternity administrator the operator already knows confirms the person, through a contact already on file. Never through a contact given in the request itself.
- The first admin: the client's account owner confirms.

No confirmation, no run.

## Run it, dry run first

The emails stay in the shell's history, so run it in the temporary container (`docs/runbooks/migrations.md`, "Reading the migration state on staging").

```
python manage.py fraternity_correct_email --site SITE_ID --current-email OLD --new-email NEW \
    --repeat-new-email NEW --actor STAFF_USERNAME --reason "TEXT"
```

- `--actor` is your active staff user. `--reason` is kept in the operator audit: write no name, email or number in it.
- Without `--apply` nothing is written or sent, and every refusal already shows. Read the masked emails and the warnings back, and read the new email back to whoever confirmed the person.
- Then the same command with `--apply`, after Coach Ed's word.

If it says a waiting claim uses the new email, an admin rejects that claim.

It refuses a member who is suspended or deactivated (an admin restores them first) and an email another fraternity member holds. If it says no member has the current email, look up the current one again: the member may have just changed it.

## What it does

The new email starts unconfirmed, the password is deleted, unused codes stop and every session ends. A confirmed old address is told the email changed; an unconfirmed one is not, because it may belong to a stranger. If that notice cannot be sent the change still stands and the command says so.

## Afterwards

The member opens **Forgot password** with the new email, gets a code there and sets a new password. That confirms the email. Until then nobody can sign in to the account.

A wrong new email gives the account to whoever owns that mailbox. To correct it, run the command again with the wrong address as `--current-email`.
