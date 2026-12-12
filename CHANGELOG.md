# Changelog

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
