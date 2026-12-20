# Changelog

All notable user-facing changes to AI Limit are documented here.

## 0.3.43

- Choose Follow system, Light, or Dark for the panel on macOS and Windows. The setting persists across restarts and leaves menu bar and tray icons unchanged.

## 0.3.42

- macOS and Windows share a release version and include installers for both platforms.
- The macOS build excludes the Windows-only module namespace.

## 0.3.41

- Windows adds a tray dialog for direct connection protection, status warnings and repair of missing rules. Protection remains off by default.
- In-place upgrades retain active rules. The uninstaller requests permission to remove them.
- Windows setup removes obsolete Qt libraries that could prevent the upgraded tray app from opening.

## 0.3.40

- Windows adds Firefox profile selection, configurable tray icons, mail notifications, model pricing and additional interface languages.
- Windows mail settings use Credential Manager. Quit the tray app before changing preferences from the command line.
- The Windows installer includes optional direct connection protection. It is disabled by default. Mirrored WSL recovery requires Python 3, ip and support for WSL boot commands.

## 0.3.39

- macOS adds 15 interface languages, browser account selection, mail notifications, and model pricing.
- The installer includes optional AI Direct Connection Protection, disabled on first install.
- The command-line tool run from source can list signed-in accounts, compare model prices, and configure macOS mail notifications.
- Windows downloads remain on v0.3.27.

## 0.3.27 - 2026-08-05

### Added

- The Windows tray app, Windows CLI, and macOS menu bar app now detect Traditional Chinese (`zh-Hant`) as a distinct third language state alongside Simplified Chinese and English, instead of collapsing every Chinese locale into Simplified.

### Fixed

- The Windows quota panel timezone name no longer mixes in Simplified Chinese characters when the OS locale is Simplified Chinese but the language is explicitly forced to Traditional Chinese via `AI_LIMIT_LANG`.
- The update check now scans release history for the first release that actually has a matching installer asset, instead of assuming the newest tag always does. This avoids showing "update available" during a brief window when a new release exists for only one platform.

### Removed

- Releases no longer include a legacy-name compatibility installer for the updater shipped in v0.3.25. If you are still on v0.3.25 or earlier and have not updated since, your in-app update check will no longer find a matching asset; please download and install the latest release manually from the Releases page.

## 0.3.26 - 2026-08-03

### Changed

- Windows Release assets and macOS disk images now include the platform name in their filenames.
- Windows Claude quota digits now use a bold white/orange split, while Codex keeps its bold black/white split, preserving contrast across filled and transparent regions.
- Updated the README tray-icon screenshot and appearance notes to match the current Windows design.

### Fixed

- Windows tray icons now redraw immediately after the system taskbar switches between light and dark modes instead of retaining stale colors.
- Windows tray icons now return after Explorer rebuilds the notification area, including installations whose executable path changed during upgrade or QA.

### Upgrade compatibility

- Releases retain an independently signed legacy-name Windows installer copy so the updater shipped in v0.3.25 can still discover and verify newer versions. Manual downloads should use the `ai-limit-windows-<version>-setup.exe` asset.

## 0.3.25 - 2026-08-02

### Added

- Windows installer location can now be selected and is remembered for later upgrades.
- When the selected Windows install directory changes, setup confirms the move and safely uninstalls the previously registered copy before installing the new one.

### Fixed

- Windows in-app updates no longer block the tray application's interface thread while handing the installer to Windows. A detached helper now waits for AI Limit to exit before opening the visible installer.
- Windows command-line language detection now recognizes the native Simplified Chinese locale name.

### Upgrade note

- The updater included in Windows v0.3.24 may remain at “Updating…” before it can open the installer. If that happens, exit AI Limit and install v0.3.25 manually. Future updates use the corrected launch path.

## 0.3.24 - 2026-08-01

### Added

- First public Windows tray application, built with PySide6.
- Compact bilingual quota panel for Claude Code and Codex usage.
- Configurable automatic refresh interval from 1 to 5 minutes.
- Bilingual Inno Setup installer with Start menu and startup shortcuts.
- Visible in-app update flow with Ed25519 release-signature verification.
- Single-instance protection and separate light/dark tray icons.

### Changed

- Improved Windows panel styling, localization, update dialog, and tray interaction.
- Changing the refresh interval now updates the panel footer immediately.
- Shared usage requests now use more browser-like request metadata and clearer service status handling.

### Security

- Windows updates verify a signed release document, installer hash, filename, PE file format, embedded product version, and Authenticode state before launch.
- The first Windows release is not Authenticode code-signed. Windows may display an “Unknown publisher” or Microsoft Defender SmartScreen warning.

## 0.3.2 - 2026-06-02

### Changed

- Aligned the private development build version with the public v0.3.2 release.

## 0.3.1 - 2026-06-02

### Changed

- Aligned the Chinese and English menu panel widths.
- Updated English reset-time rows to use time-first formatting.

### Fixed

- Mounted installer DMGs at an explicit temporary path to avoid parsing `/Volumes` output.
- Read the app version with `plutil` so DMG packaging works reliably with arbitrary plist paths.

## 0.3.0 - 2026-05-29

### Added

- Added SwiftBar menu bar plugin for Claude Code and CodeX quota monitoring.
- Added menu bar display switching between 5-hour and 7-day quota windows.
- Added Chinese and English menu language switching.
- Added real manual refresh for SwiftBar by bypassing the short local cache.
- Added Claude and CodeX plan display in the SwiftBar detail menu.
- Added relative reset labels such as today, tomorrow, 2 days, and next weekday.

### Changed

- Switched the SwiftBar title to native text for sharper menu bar rendering.
- Improved SwiftBar detail menu alignment and compact quota rows.
- Formatted CodeX plan names as title case, for example Plus instead of PLUS.
- Simplified the menu bar display mode to one global 5-hour or 7-day choice.

### Fixed

- Avoided misleading menu bar values from automatically choosing the weekly quota.
- Reduced menu switching latency with a short SwiftBar usage cache.
- Hid SwiftBar default menu items where supported by SwiftBar metadata.
- Kept SwiftBar quota rows readable without threshold colors by avoiding disabled gray text.
