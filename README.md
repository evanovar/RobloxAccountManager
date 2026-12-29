<p align="center">
  <img src="assets/icon.png" width="112" height="112" alt="Evanovar RAM icon">
</p>

<h1 align="center">Evanovar RAM</h1>

<p align="center">
  An open-source Roblox account manager for Windows 10 and 11.<br>
  Organize accounts, launch multiple clients, and join games from the app.
</p>

<p align="center">
  <strong><a href="https://github.com/evanovar/RobloxAccountManager/releases/latest">Download for Windows</a></strong> ·
  <a href="https://www.evanovarram.com/">Website</a> ·
  <a href="https://www.evanovarram.com/documentation">Documentation</a> ·
  <a href="https://discord.gg/SZaZU8zwZA">Discord</a>
</p>

<p align="center">
  <a href="https://github.com/evanovar/RobloxAccountManager/releases/latest"><img src="https://img.shields.io/github/v/release/evanovar/RobloxAccountManager?label=release" alt="Latest release"></a>
  <a href="https://github.com/evanovar/RobloxAccountManager/releases"><img src="https://img.shields.io/github/downloads/evanovar/RobloxAccountManager/total" alt="Total downloads"></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/evanovar/RobloxAccountManager" alt="GPL-3.0 license"></a>
</p>

<p align="center">
  <img src="assets/account-manager.png" width="800" alt="Evanovar RAM showing account groups, per-client memory and CPU usage, game launch controls, and recent games">
</p>

> [!NOTE]
> Looking for a Linux version? Check out [Evanovar RAM for Linux](https://github.com/evanovar/RobloxAccountManagerLinux)

## Download

### Windows executable

1. Open the [latest release](https://github.com/evanovar/RobloxAccountManager/releases/latest).
2. Download `EvanovarRAM-v<version>.exe` and check the [Code signing policy](#code-signing-policy) to verify the file.
3. Run the executable.

### Run from source
Requirements:
- Python 3.15 (uv installs the required version automatically)
- uv 0.13.0 or newer
- Git
```powershell
git clone https://github.com/evanovar/RobloxAccountManager.git
cd RobloxAccountManager
uv sync --locked
uv run python src/main.py
```

## Development

Follow the [source and build guide](https://www.evanovarram.com/documentation/source) to run Evanovar RAM locally or build the Windows executable.

[Report a bug](https://github.com/evanovar/RobloxAccountManager/issues) · [Report a security issue privately](SECURITY.md)

## Code signing policy

Free code signing provided by [SignPath.io](https://about.signpath.io/), certificate by [SignPath Foundation](https://signpath.org/).


| Role | Member |
| --- | --- |
| Author | [@evanovar](https://github.com/evanovar) |
| Reviewer | [@evanovar](https://github.com/evanovar) |
| Approver | [@evanovar](https://github.com/evanovar) |

To check a download, right-click the executable and open **Properties -> Digital Signatures**. Select **SignPath Foundation** and open **Details** to confirm Windows reports a valid signature. Older releases may be unsigned.

See the [Privacy Policy](https://www.evanovarram.com/privacy) for local storage, automatic connections, and third-party services.

---

Evanovar RAM is an independent project inspired by ic3w0lf22’s Roblox Account Manager.
