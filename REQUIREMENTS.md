# Requirements

## Runner

- GitHub-hosted `windows-latest` runner (Windows Server 2022/2025).
- PowerShell 5.1 or newer (`pwsh` is used by the workflow).
- Administrator rights on the runner (GitHub-hosted runners provide this).

## GitHub configuration

- Secret `TS_AUTHKEY` with a valid, reusable Tailscale auth key.
- Optional secrets `RDP_USER`, `RDP_PASSWORD`, `SESSION_MINUTES`.
- Workflow permission `contents: write` so `connection.json` can be published.

## Network

- The runner must reach `pkgs.tailscale.com` and the Tailscale coordination
  server.
- The client machine must be connected to the same tailnet and have an RDP
  client installed.

## Repository assets

- `assets/kochengsdex-wallpaper.jpg` (4K wallpaper, applied at first sign-in).
- `scripts/setup.ps1` (provisioning script).
- `tests/validate.ps1` (optional static validation before pushing changes).
