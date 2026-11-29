# Roadmap

Plans, not promises. Please open an issue if something here matters to you or is missing.

## Shipped

- 0.1: direct messages, group rooms with mention gating, access control by verified address,
  a setup wizard, and delivery for scheduled jobs. Text only.

## Now

- Listing in the Hermes plugin catalog (submitted, waiting for review).
- Test against ejabberd and public servers, and on Linux.
- Test a scheduled delivery from a real cron job.

## Next

- Voice messages and files in both directions (XEP-0066, XEP-0363), as in the
  [OpenClaw XMPP channel](https://github.com/rickysinghmba/openclaw-xmpp).
- Typing notifications in rooms as an option.
- Live tests in CI against a Prosody server.

## Later

- Reactions and message corrections.
- Several accounts per profile.
- End-to-end encryption (OMEMO).

## Not planned

- A way to turn off certificate checks.
- Treating a room nickname as an identity.
