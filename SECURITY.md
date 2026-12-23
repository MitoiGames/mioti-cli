# Security

## Reporting a vulnerability

Report it privately through GitHub: on this repository's **Security** tab, choose
**Report a vulnerability**. Please don't open a public issue, pull request or discussion for it.

We answer within five working days, and tell you what we'll do and when.

In scope: the `mioti` tool and the starter game. If the problem is
in the MIOTI Games platform itself (the Play Shell, the room service or an API), report it the same
way and we'll route it.

## Developer credentials and uploads

`mioti upload` and `mioti status` read the developer token only from `MIOTI_TOKEN`; there is no token
command-line option or plaintext configuration file. Set `MIOTI_API_URL` to the HTTPS API origin.
Plain HTTP is accepted only on loopback for local development and tests.

The tool sends the bearer token only to that API origin. It checks the ZIP before connecting, refuses
API and upload redirects, requires an HTTPS upload URL, and streams the file without adding the bearer
token to the upload request. It also redacts token-shaped values and URLs from errors. Signed upload
URLs are credentials too: do not log, save, or share them. Rotate a developer token immediately if it
is exposed.

## Supported versions

Only the latest release gets security fixes.

## Verifying a release

Each release is built by GitHub Actions from a signed tag. Its assets come with `SHA256SUMS` and a
GitHub artifact attestation:

```sh
sha256sum --check SHA256SUMS
gh attestation verify mioti.py --repo MitoiGames/mioti-cli
```
