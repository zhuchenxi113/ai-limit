# ai-limit

English | [简体中文](README.zh-Hans.md) | [繁體中文](README.zh-Hant.md)

GitHub downloads: https://github.com/zhuchenxi113/ai-limit/releases

Website: https://ai-limit.waitsugar.com

A lightweight tool to monitor real-time **Claude Code** and **Codex** usage limits, quota consumption, and token statistics — so you can adjust your AI usage before hitting rate limits. Available as a Windows tray app, a macOS menu bar app, or a CLI.

If you find it useful, a Star would be appreciated: [GitHub](https://github.com/zhuchenxi113/ai-limit) · [Gitee](https://gitee.com/zhuchenxi113/ai-limit)

## macOS Menu Bar App

Click AI Limit in the menu bar and choose **Panel theme** → **Follow system**, **Light**, or **Dark**. The app remembers your choice after a restart.

Lives in the menu bar, shows live quota at a glance — no terminal needed. Because it displays text data directly in the menu bar, it takes up more space than a typical icon-only app; a menu bar manager like Bartender is recommended.

![Menu bar screenshot](docs/screenshot-menubar.png)

<p align="center"><img src="docs/screenshot-menubar-dropdown-v0321-en.png" width="360" alt="AI Limit macOS menu in English" /></p>

**One-line install**

```bash
curl -fsSL https://raw.githubusercontent.com/zhuchenxi113/ai-limit/main/install.sh | bash
```

**First launch**

The app is signed with a Developer ID and notarized by Apple, so it should open normally — no Gatekeeper bypass needed. If macOS still blocks it (for example, if the notarization or certificate has lapsed), use whichever matches your macOS version:

- **macOS 15 Sequoia and later:** double-click the app. If the dialog only offers **Done** / **Move to Trash**, click **Done**, then open **System Settings → Privacy & Security**, scroll to **Security**, and click **Open Anyway** next to the blocked AI Limit message. Confirm with your password or Touch ID.
- **macOS 14 Sonoma and earlier:** right-click (Control-click) the app → **Open** → **Open** in the dialog.

**Features**

- 15 interface languages
- 5-hour / 7-day quota window toggle
- Claude and Codex shown simultaneously, each independently configurable
- Manual refresh
- Click to expand details (plan, usage, reset time)

**Privacy and optional features**

- **AI Direct Connection Protection** is included and off by default. Open **More → AI Direct Connection Protection** to install the component with macOS administrator approval. Every service group starts unchecked. Choose the groups you want to protect and click **Apply**. The app removes the firewall rules it loaded when you quit.
- **Mail notifications** cover service status and early quota resets. Follow the [email setup guide](#set-up-email-notifications) to configure the sender's mailbox.
- **Model pricing** fetches a public price list from **models.waitsugar.com** when the app starts and about once an hour while it runs. A failed fetch is retried after about 10 minutes. The price request carries no browser cookies, quota history, or mail credentials.

The macOS source also provides `ai-limit accounts claude`, `ai-limit accounts codex`, `ai-limit models`, and `ai-limit mail`. Run any command with `--help` for its options. On macOS, `mail configure` uses the menu bar app's settings and requires quitting the app while writing them.

### Set up email notifications

AI Limit sends notifications using SMTP (Simple Mail Transfer Protocol). It uses IMAP (Internet Message Access Protocol) to check the sender's Sent folder and avoid sending the same notification from multiple devices. SMTP must be available. Enabling IMAP as well helps prevent duplicates. If the IMAP check fails, the app still tries to send the notification. Set up these services on the **sender's mailbox**. The recipient can receive the messages as usual.

#### QQ Mail (@qq.com)

1. Sign in to [QQ Mail on the web](https://mail.qq.com/) on a computer. Open Settings → General → Third-party services (「设置 → 常规 → 第三方服务」). If your layout has an Account tab (「帐户」), look for mail client services there.
2. Enable IMAP/SMTP (「IMAP/SMTP 服务」) and follow the verification prompts. QQ Mail may ask you to send a verification text from your linked phone.
3. Copy the authorization code shown on the page. If the service is already enabled, choose Generate authorization code (「生成授权码」). Some layouts place it under Manage service (「管理服务」). See the [QQ Mail walkthrough with screenshots](https://consumer.huawei.com/cn/support/content/zh-cn16108643/) in Chinese.

#### NetEase 163 Mail (@163.com)

1. Sign in to [163 Mail on the web](https://mail.163.com/) on a computer. Open Settings → POP3/SMTP/IMAP (「设置 → POP3/SMTP/IMAP」).
2. Enable IMAP/SMTP (「IMAP/SMTP 服务」) and follow the phone verification prompts.
3. Copy the authorization code shown on the page. If the service is already enabled, choose Add authorization password (「新增授权密码」) on the same page, complete verification, and copy the new code. See the [163 Mail walkthrough with screenshots](https://consumer.huawei.com/cn/support/content/zh-cn15872099/) in Chinese.

#### Personal Gmail (@gmail.com)

1. Open your [Google Account security settings](https://myaccount.google.com/security) and turn on 2-Step Verification.
2. Open [App passwords](https://myaccount.google.com/apppasswords), create an app password named **AI Limit**, and copy the 16-character password Google generates. If the option is missing, check whether your account is managed by an organization or uses Advanced Protection. See [Google's app password instructions](https://support.google.com/accounts/answer/185833?hl=en).
3. IMAP is always available for personal Gmail, and SMTP requires no separate switch. AI Limit connects using the app password. See [Gmail's IMAP instructions](https://support.google.com/mail/answer/7126229?hl=en) and [SMTP documentation](https://developers.google.com/workspace/gmail/imap/imap-smtp).

#### Enter your details and send a test email

1. In the **AI Limit menu bar app**, open the Claude Code or Codex submenu and choose **Mail Notification…**. Enter your full sender email address and paste the generated authorization code or app password into **Auth code**. AI Limit chooses the server addresses and ports automatically.
2. Enter the address that should receive notifications in **Recipient mailbox**. Leave it blank to send to the sender's own address. Click **Send Test Email** and check the recipient's inbox and spam folder.
3. Enable the alerts you want, such as early resets of the seven-day quota, then click **Save**. Claude Code and Codex have separate notification switches. AI Limit stores the authorization code in macOS Keychain, and macOS may prompt for access.

**Build from source**

```bash
cd menubar
/opt/homebrew/bin/python3.13 setup.py py2app
bash make-dmg.sh
```

> Homebrew Python is required. Anaconda Python causes dylib path conflicts that prevent the packaged app from launching.

---

## Windows Tray App

The 0.3.40 source adds Firefox profile selection, mail alerts and model pricing. Use an app password from your mail provider. Windows Credential Manager stores it. Quit the tray app before running `ai-limit mail configure`.

Open AI Direct Connection Protection in the Windows tray menu to choose services, a tunnel and direct network adapters. Protection is off by default. Firewall rules may also block unrelated sites on shared networks. Mirrored WSL requires Python 3 and ip and adds a boot command to running distributions without overwriting existing commands. Upgrade in place to keep protection. Disable it before moving the installation. Uninstall requests permission to remove the rules.

The Windows app shows Claude Code and Codex quota as two compact taskbar tray icons. Click either icon to open the shared detail panel.

<table>
  <tr>
    <td align="center"><img src="docs/screenshot-windows-panel-v0324-en.png" width="250" alt="AI Limit Windows quota panel in English" /></td>
    <td align="center"><img src="docs/screenshot-windows-menu-v0324-en.png" width="326" alt="AI Limit Windows tray menu in English" /></td>
  </tr>
  <tr>
    <td align="center"><sub>Quota panel</sub></td>
    <td align="center"><sub>Tray menu and settings</sub></td>
  </tr>
</table>

Tray icons: <img src="docs/screenshot-windows-tray-icons-v0326.png" width="90" alt="Claude and Codex Windows tray icons" />

The icons redraw immediately when Windows switches between light and dark modes, and recover if Explorer rebuilds the notification area. Claude digits use a white/orange split for contrast against the orange quota fill, while Codex digits use a black/white split against its monochrome fill.

Open the tray menu or the panel's More settings menu and choose **Panel theme** to set Follow system, Light, or Dark. The preference is saved across restarts.

**Install**

Download the Windows installer and standalone CLI from the latest [GitHub Release](https://github.com/zhuchenxi113/ai-limit/releases/latest) or [Gitee Release](https://gitee.com/zhuchenxi113/ai-limit/releases). The installer uses a visible, per-user setup wizard and does not require administrator access.

> The current Windows build does not have an Authenticode certificate. Windows may show **Unknown publisher** or a SmartScreen warning. This is expected for the unsigned release; do not continue if the filename or download source is unexpected.

**Requirements and first launch**

- Windows 11 (the currently verified target)
- Firefox signed in to [claude.ai](https://claude.ai) and/or [chatgpt.com](https://chatgpt.com)
- Chrome and Edge cookies are not supported on Windows because their App-Bound Encryption prevents third-party tools from reading them
- Windows may initially place both new tray icons in the hidden overflow area. Open the taskbar overflow and drag the Claude and Codex icons onto the taskbar if you want the quota values always visible

**Features**

- Chinese / English UI, with an always-discoverable bilingual language menu
- 5-hour and 7-day quota with reset times and service status
- Independently configurable Claude and Codex tray icons and panel sections
- Adjustable 1–5 minute refresh interval and manual refresh
- In-app update checks: AI Limit verifies the release installer with its embedded Ed25519 public key before opening the standard setup wizard

**Build from source**

Install Python dependencies, PyInstaller, and Inno Setup 6, then run from Windows PowerShell:

```powershell
pip install -r requirements.txt
pip install pyinstaller
cd menubar\windows
pyinstaller pyinstaller.spec --noconfirm --clean
& "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe" installer.iss
```

---

## CLI

The CLI supports macOS and Windows, and its output language is detected automatically from your system locale. Examples for both macOS Terminal and Windows PowerShell are shown below.

### Preview

#### macOS Terminal

<p align="center"><img src="docs/screenshot-cli-v0321-en.png" width="653" alt="AI Limit CLI in macOS Terminal, English" /></p>

#### Windows PowerShell

<p align="center"><img src="docs/screenshot-cli-v0324-en.png" width="653" alt="AI Limit CLI in Windows PowerShell, English" /></p>

### Requirements

- macOS or Windows
- Python 3.8+
- Chrome or Firefox signed in to [claude.ai](https://claude.ai) (for Claude quota)
- Chrome or Firefox signed in to [chatgpt.com](https://chatgpt.com) (recommended path for Codex quota)
- Optional: [Codex CLI](https://developers.openai.com/codex/cli) installed and signed in (fallback when browser cookies are unavailable)

### Usage Prerequisites

ai-limit only reads your existing local Claude / ChatGPT browser session and local usage records. It does not provide subscriptions and does not bypass any quota limits.

- If Claude Code is available and signed in, Claude Code quota is shown.
- If ChatGPT / Codex is available and signed in, Codex quota is shown.
- Services that are unavailable or not signed in show a ⚠️ warning. You can hide each service from the menu bar app under `Services`.
- If both services are unavailable, the menu bar shows `ai-limit ⚠️` or the corresponding error state.

### Installation

**Windows: one-line install (PowerShell)**

```powershell
irm https://raw.githubusercontent.com/zhuchenxi113/ai-limit/main/install.ps1 | iex
```

This downloads a standalone `ai-limit.exe` (no Python required) and adds it to your user `PATH`. Open a new PowerShell (or Windows Terminal / WSL2) window afterward and run `ai-limit`. It only writes to your per-user `PATH`, no administrator rights needed. This is separate from the Windows Tray App installer above — installing one does not install the other.

**macOS / manual install (any platform): clone and run from source**

**1. Clone the repo**

```bash
git clone https://github.com/zhuchenxi113/ai-limit.git ~/Developer/ai-limit
```

**2. Install dependencies**

```bash
pip install -r requirements.txt
```

**3. Add an alias**

Add to `~/.zshrc`:

```bash
alias ai-limit="python3 ~/Developer/ai-limit/usage.py"
```

Then reload:

```bash
source ~/.zshrc
```

### Usage

```bash
ai-limit              # Last 7 days (default)
ai-limit --days 1     # Today only
ai-limit --all        # Full history
ai-limit --detail     # Show per-model token breakdown
```

The CLI detects the system language and supports 15 languages. Override with `AI_LIMIT_LANG`:

```bash
AI_LIMIT_LANG=en ai-limit   # force English
AI_LIMIT_LANG=zh ai-limit   # force Chinese
AI_LIMIT_LANG=ja ai-limit   # force Japanese
```

---

## Data Sources

### Claude Code

| Data | Source |
|------|--------|
| Token usage details | `~/.claude/projects/**/*.jsonl` |
| macOS live quota | Browser cookie → `claude.ai/api/organizations/{orgId}/usage` |
| Windows live quota | Firefox cookie → `claude.ai/api/organizations/{orgId}/usage` |

On macOS, quota reading uses an active browser session and falls back gracefully with an error message and direct link if the cookie is unavailable. Windows exposes no data-source setting and does not fall back to OAuth. After signing in to claude.ai with Firefox it reads the web quota automatically; while signed out, the Claude icon shows a yellow warning and asks the user to sign in.

### Codex

On macOS, data sources are tried in this order:

| Priority | Data | Source | Triggers 5h window? |
|------|------|--------|------|
| 1 | Live quota | Browser cookie → `chatgpt.com/backend-api/codex/usage` | ❌ No |
| 2 | Live quota | `codex app-server` WebSocket → `account/rateLimits/read` | ⚠️ Yes |
| 3 | Local fallback | `~/.codex/sessions/**/*.jsonl` | ❌ No |

The browser path is read-only and returns **merged Cloud + CLI usage**. On macOS, if it fails and the current 5-hour window has expired, the `codex app-server` initialization fallback can start a new rolling window.

The Windows tray reads Firefox only and uses only the browser analytics endpoint. It exposes no data-source setting and does not fall back to CLI OAuth, local snapshots, or `codex app-server`.

## Notes

- Windows browser-cookie reading supports Firefox only; macOS can decrypt browser cookies through Keychain
- **macOS: cookie reading breaks right after a macOS upgrade**: if both Claude Code and Codex suddenly show "cannot read browser cookies", check System Settings → Privacy & Security → Full Disk Access and make sure "AI Limit" is turned on. Even if it already looks on, try toggling it off/on (or simply reopening that settings pane) and relaunch the app — the exact mechanism isn't fully confirmed, but this has resolved it in practice
- **Unofficial API**: Claude quota is fetched from an internal claude.ai endpoint, not an official API — it may break with future updates
- **Occasional ⚠️ (Cloudflare challenge)**: claude.ai / chatgpt.com may temporarily serve a Cloudflare bot-challenge to non-browser requests (based on TLS fingerprint — even a valid cookie can be blocked), surfaced as a ⚠️. It usually clears on its own. This affects any non-browser tool accessing these sites — the official Claude Code / Codex CLIs hit the same thing — so it is not a defect of ai-limit and generally needs no action. If the warning persists, open the Claude usage page or CodeX dashboard from the menu and **keep the tab open** — the active browser session accelerates recovery
- `<synthetic>` model entries are error placeholders written by Claude Code on API failures; they are excluded from all statistics
- Per-model output share is only available for Claude Code; Codex does not expose per-model breakdown

## Maintenance

This is a personal tool maintained on a best-effort basis. Issues and PRs are welcome but not guaranteed to be addressed promptly. No long-term support is promised.

- [Changelog](CHANGELOG.md)
- [Windows 0.3.24 release notes](docs/releases/v0.3.24.md)
- [Contributing guide](CONTRIBUTING.md)
- [Security policy](SECURITY.md)
- [Windows update security design](docs/windows-update-security.md)

## Other projects by the author

- [CalcPro — Calculator](https://apps.apple.com/us/app/id6759244291): Available on the App Store. If the link doesn't open on your device, search for "WaitSugar CalcPro" in the App Store.
- [观点会审 (Decide)](https://decide.waitsugar.com/): A web-based decision-making tool.

## License

Project code: [Apache License 2.0](LICENSE)

Third-party notices: `browser-cookie3` is licensed under LGPL; the bundled Inno Setup Simplified Chinese translation is licensed under MIT (see `menubar/windows/languages/`).
