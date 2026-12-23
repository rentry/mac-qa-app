# Pin Ball QA — macOS App

A self-contained macOS desktop app for pre-launch website QA: accessibility
(axe-core, against WCAG 2.1 AA by default), broken links, SEO metadata,
readability, placeholder copy and other content flags, response times, and
optional Lighthouse scores, all from a browser-based GUI.

---

## Project structure

```
auditor_app/
├── launcher.py               ← App entry point (PyInstaller target)
├── audit_server.py           ← Flask backend (audit logic)
├── audit_gui.html            ← Browser-based GUI frontend
├── qa_checks.py              ← Links, SEO, content, anomaly checks
├── page_auditor.py           ← Playwright + axe-core page audits
├── issue_grouping.py         ← Groups issues repeated across pages
├── setup_checker.py          ← First-run dependency installer
├── PinBallQA.spec           ← PyInstaller build config
├── build_mac.sh              ← One-command build script
└── README.md                 ← This file
```

---

## Accessibility standard

Under **Accessibility issues**, choose the standard axe-core audits against:

| Setting | Use for |
|---|---|
| **WCAG 2.1 AA (ADA Title II)**, the default | State and local government and public higher ed. This is the technical standard in the DOJ's ADA Title II rule (28 CFR 35.200). |
| WCAG 2.2 AA | Going beyond the legal minimum. Adds newer criteria such as 2.5.8 Target Size. |
| WCAG 2.0 AA (Section 508) | Federal agencies and federally funded work under Section 508. |
| WCAG 2.1 A | A quick first pass at the most basic requirements. |

**Also report best practices** (on by default) adds axe-core's recommended
rules that go beyond WCAG, such as landmarks and heading order.

Each accessibility finding is labelled with its WCAG success criterion and
level, for example `1.4.3 Contrast (Minimum) · AA`, or `Best practice`. In the
results, selecting the **Accessibility** filter shows a **Show** dropdown with:

- **Failures of the chosen standard,** e.g. "WCAG 2.1 AA (ADA Title II)
  failures". Critical and serious ones are Errors.
- **Each failed success criterion,** e.g. "1.4.3 Contrast (Minimum)", to work
  through one requirement at a time.
- **Needs review:** axe-core couldn't decide automatically, for example
  contrast over a background image. A person needs to check these.
- **Best practices:** recommended, not required. These are never counted as
  Errors.

The chosen standard is recorded in the `wcag_standard` column of every CSV.

## Results view

- **Page-specific** lists issues unique to each page. **Repeated issues** lists
  issues found on many pages once each, with the pages they're on. Every
  finding together is in the "All findings" CSV.
- Filter by check: Accessibility, Broken links, SEO, Readability, or Content
  flags. On the Page-specific tab, a count like `0 +1` means no page-specific
  rows but one matching repeated issue.
- Sort any column, including **Type** (Error, Warning, Notice), by clicking its
  header.
- **Lighthouse is off by default** because it's the slowest check. When it
  doesn't run, its score cards and columns are hidden.
Lighthouse's accessibility score uses Lighthouse's own fixed rule set and isn't
affected by this setting.

Automated testing finds only part of what WCAG requires. Keyboard use, screen
reader behavior, captions, and content meaning still need manual review.

---

## Re-running audits (saved results)

Every audit crawls every page, but pages that haven't changed since the last
audit reuse their saved results, so a re-run after fixes only re-audits the
pages you touched. The log says how many pages were reused.

A page counts as unchanged when both of these match the last run:

- **Its rendered markup.** Markup-only fixes (alt text, ARIA, heading levels,
  form labels) and stylesheet version bumps (`style.css?ver=…`) count as
  changes. Things that differ on every load (nonces, security tokens, inline
  script contents, HTML comments) don't.
- **The audit settings:** which checks are on, their thresholds, the axe-core
  version, and whether you're logged in. Changing any of these re-audits
  everything.

Always fresh on every run: the crawl, link checks, error pages, and everything
compared across pages (repeated issues, duplicate titles).

**Tick "Re-audit every page"** after CSS-only fixes, such as color contrast, on
sites that don't add a version number to their stylesheet URLs. Those changes
aren't visible in the page markup.

Saved results are kept per site for 90 days in
`~/Library/Application Support/PinBallQA/cache/`. They contain no
page HTML and no credentials. **Clear saved results** in the app deletes them
for the current site.

---

## Staging sites and logins

Open **Site access** in the app. Pick the option that matches how the site
asks for a login:

| What you see when you visit the site | Choose |
|---|---|
| The browser's own small username/password box (WP Engine, Kinsta, Pantheon, `.htpasswd`) | **Password pop-up**, then enter the username and password |
| A login page on the site (WordPress, Modern Campus, SSO, two-factor) | **Log in with browser** |

**Log in with browser** opens a separate Chromium window (not your everyday
Chrome, so saved passwords won't autofill). Log in there, then click
**I'm logged in** in the app. The session is kept in memory only, until the
app quits, and is used only for that site. Use **Log in again** if it expires.
If pages start redirecting to the login page mid-audit, the log says so and
those pages are marked as errors.

While logged in, the audit:

- **Skips logout and admin URLs** (`/wp-admin`, `wp-login.php`, `logout`,
  `sign-out`, `/admin/`, links with `?action=`). This stops it from logging
  itself out or following admin links that trash or publish content.
- **Skips Lighthouse.** Lighthouse can only send credentials to every request a
  page makes, including third-party fonts and analytics. Staging performance and
  SEO scores aren't meaningful anyway.
- **Sends credentials only to the audited site,** never to external links or
  other hosts.

Use a non-admin account if you can. Admin toolbars and edit controls otherwise
show up on every page and get audited as site-wide issues.

---

## Sites behind Cloudflare or another firewall

Firewalls often block automated audits. You'll see a log warning that the
homepage returned 403 with no links (title "Attention Required! | Cloudflare"
or "Just a moment..."), and only the homepage gets audited.

The fix is a firewall rule that lets the audit through by a secret header,
which works from any network (unlike an IP allowlist):

1. Pick a long random secret, e.g. `openssl rand -hex 24`.
2. In the site's Cloudflare dashboard, add a WAF custom rule **at the top of
   the list**:
   - Expression: `any(http.request.headers["x-audit-token"][*] eq "YOUR-SECRET")`
   - Action: **Skip** → all remaining custom rules, rate limiting rules,
     managed rules, and Super Bot Fight Mode
3. If the site uses the free plan's **Bot Fight Mode**, no rule can skip it.
   Turn it off while auditing (or use Super Bot Fight Mode on a paid plan).
4. In the app, open **Firewall access**, keep the header name
   `X-Audit-Token`, and paste the secret.

The header is sent only to the audited site, never to external links. The one
exception is Lighthouse, which applies extra headers to every request a page
makes (fonts, analytics, CDNs), so treat the secret as site-specific and
change it if it may have leaked. Remove the rule when the audit work is done.

---

## Version control

`.gitignore` excludes PyInstaller output (`build/`, `dist/`), Python caches,
virtualenvs, macOS metadata, and audit output (CSV files, which can contain
client data). If those were committed before, untrack them
once with:

```bash
git rm -r --cached build dist __pycache__ .DS_Store 2>/dev/null
git commit -m "Stop tracking build output"
```

---

## For developers: building the app

You only need to do this when you want to create a new `.app` to distribute.
You need a Mac with Python 3.10+ installed.

```bash
# From the project directory:
chmod +x build_mac.sh
./build_mac.sh
```

This produces:
- `dist/Pin Ball QA.app` — the double-clickable app
- `dist/PinBallQA.zip` — ready to share with teammates

The build takes 1–3 minutes. You only need to rebuild when the code changes.

---

## For teammates: installing

1. Download and unzip `PinBallQA.zip`
2. Drag `Pin Ball QA.app` to your Applications folder
3. Double-click to open

**First launch only:** A setup window will appear and automatically install:
- Homebrew (if not already installed)
- Node.js
- axe-core
- Lighthouse
- Python dependencies
- Playwright's Chromium browser

This takes about 2–5 minutes and only happens once. After that, the app
opens instantly every time.

> **macOS Gatekeeper note:** On first open, macOS may show a warning saying
> the app "cannot be opened because the developer cannot be verified."
> To get past this: right-click (or Control-click) the app → Open → Open.
> You only need to do this once.

> **Note:** On first launch, macOS may show a "Privacy & Security" notification
> saying the app "was prevented from modifying apps." This is normal — it occurs
> because the setup process installs required tools (Homebrew, Node.js, axe-core,
> Lighthouse). It does not indicate a problem and will not appear again after
> the first run.

---

## Where output files go

Results are saved to the output folder chosen in the app (Desktop by default):

| File | What it's for |
|---|---|
| `qa_results.csv` | **Start here.** Issues specific to each page. Issues repeated across many pages are removed. |
| `qa_results_repeated.csv` | One row per repeated issue, with its scope and every affected URL. |
| `qa_results_all.csv` | Every finding on every page, with `scope`, `group_id`, and `pages_affected` columns for filtering. |

### How repeated issues are grouped

An issue counts as "repeated" when the same thing (same axe rule on the same
element markup, same broken link target, same placeholder phrase, and so on) is
found on at least N pages. N defaults to 3 and can be changed in the app.

- **site-wide**: on 80%+ of pages, usually the global header, footer, or layout
- **section**: every affected page is under one URL section (e.g. `/events/`), usually that section's template
- **repeated**: on several pages that don't share a section

Duplicate titles and meta descriptions are always grouped, even across 2 pages.

### Site scope: redirects and subdomains

- **Subdomains are excluded by default.** Links to `athletics.example.edu` from
  `www.example.edu` aren't crawled or audited, since subdomains are often
  separate systems (athletics, catalog, library) outside a project's scope.
  Tick **Include subdomains** to audit them as part of the site.
- **Links that redirect off the site aren't audited.** If `/athletics`
  redirects to a subdomain or another domain, it's skipped, and the pages that
  link to it get a notice: "Link leaves the site (not audited)".
- **Links that redirect within the site** are audited once, at their final
  address, and pages linking to the old address get a "Link redirects" notice
  so the link can be updated.

### Triage information on broken links

Each broken link shows where it sits on the page (header, navigation, main
content, sidebar, footer). Header, navigation, and footer links are usually
template fixes, and main-content links are usually editor fixes. Links to
files say what kind they are, e.g. `Broken link (404, PDF)` or
`Broken link (404, XML data file)`.

### Error pages and link checks

- Pages that return 4xx/5xx (or look like a "Page not found" page served with a
  200) are not audited for SEO, content, or accessibility. The error is reported
  on the pages that link to them, or on the page itself if nothing links to it
  (e.g. a stale sitemap entry).
- Each unique link is checked once per audit. HEAD failures are retried with GET.
- External links that still fail are rechecked in a real browser. If the browser
  loads them, the finding is dropped. If the site also blocks the browser (common
  with LinkedIn, Instagram, and X), the finding becomes a "could not verify" notice.

---

## Running in development (without building)

If you want to run the app directly without building a `.app`:

```bash
# Install dependencies
pip3 install flask flask-cors requests beautifulsoup4 playwright
playwright install chromium
npm install -g axe-core lighthouse

# Start the server
python3 audit_server.py

# Open the GUI
open audit_gui.html
```

---

## Troubleshooting

**"Port 5000 already in use"**
Another process (often macOS AirPlay Receiver) is using port 5000.
Go to System Settings → General → AirDrop & Handoff → turn off AirPlay Receiver.
Or change `PORT = 5000` in `launcher.py` to `5001` and rebuild.

**Setup fails at Node.js / Homebrew**
Homebrew installation requires an internet connection and may ask for your
Mac password in the terminal. If it fails, install Node.js manually from
https://nodejs.org, then relaunch the app.

**axe-core or Lighthouse not found after setup**
Open Terminal and run:
```bash
npm install -g axe-core lighthouse
```
Then relaunch the app.

**Playwright Chromium missing**
```bash
python3 -m playwright install chromium
```
