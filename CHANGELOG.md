# Changelog

## v3.2.0 - Dependency install resilience

- Fixed a session-killing failure in setup.ps1: recursive `Get-ChildItem`
  in the persistent-change fingerprint could terminate the whole desktop
  session when files changed underneath it during an install. The
  fingerprint now walks with per-directory guards, skips regenerable
  folders (node_modules/.venv) during the walk, and never aborts the
  session on error.
- Dependency installs in Koch Runner now honor shutdown (terminating the
  package-manager process tree and reporting `interrupted`), use a
  1800-second timeout, are locked against concurrent installs, and count
  packages on the same top-level basis as the npm lockfile so progress
  no longer shows done == total while still linking.
- When a session is about to expire during an active install, setup.ps1
  requests a bounded panel grace extension (max 15 minutes per install)
  instead of killing the install mid-write.
- Koch Runner graceful shutdown now waits for the command worker to
  report its final status before exiting.

## v3.1.0 - Panel persistent storage

- Persistent RDP data is now stored as one zip archive in Kochengsdex panel
  storage instead of `persistent-data/` in the GitHub repository. The runner
  restores and saves snapshots through the authenticated panel agent API.
- Removed the secret-file filter and `PERSISTENT_INCLUDE_SECRETS`; personal
  files, bot sessions, databases and `.env` never enter Git, so GitHub push
  protection cannot block a session.
- Fixed missing-path `Get-ChildItem` failures during provisioning and made the
  snapshot upload clean up its temporary staging folder.
- Backups and restores now operate on panel archive copies.

## v3.0.0 - Kochengsdex

- Rebranded the project to Kochengsdex (workflow, logs, account,
  hostname, wallpaper and documentation).
- Added a 4K minimal wallpaper applied through machine policy and a one-time
  per-user logon task, so it persists after restarts.
- Added a lightweight performance profile: telemetry, diagnostics, search
  indexing, Superfetch, Xbox services and consumer content are disabled while
  Remote Desktop, audio, clipboard and networking stay untouched.
- Connection details are printed only after Remote Desktop is verified as
  listening, including username, password, IP, port and ready state.
- Fixed empty `SESSION_MINUTES` ending the session immediately, unsafe session
  lengths, missing Tailscale readiness, unverified RDP state and fragile
  `connection.json` publishing.
- Added `tests/validate.ps1` for static validation of the setup script, workflow,
  branding, wallpaper and connection payload.

## v2

SAFE MODE NO ADMIND YA
