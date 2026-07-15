# Sendy Batch Ops MCP

A browser-independent, verification-first MCP server for safely preparing and
scheduling batch campaigns in [Sendy](https://sendy.co/).

It uses Sendy's public API wherever possible and a programmatic authenticated
HTTP session for operations Sendy does not expose through the public API. It
does not require Playwright, Selenium, browser-derived cookies, or CDP.

## Why this exists

Most Sendy automation proves only that an API call returned successfully. This
server proves the batch itself: the dedicated list exists, every supplied email
is subscribed, the active count matches exactly, and a scheduled campaign is
visible in Sendy with the expected list and future send time.

The server intentionally exposes no delete, blacklist, or send-now tools.

## Tools

- `sendy_health` checks API and authenticated-session access.
- `sendy_list_lists` lists or searches lists for one brand.
- `sendy_create_dedicated_list` creates or reuses an exact-name list.
- `sendy_ensure_custom_fields` creates and verifies personalization fields.
- `sendy_import_batch` imports supplied fields and verifies exact membership.
- `sendy_prepare_verified_batch` runs list, field, import, and proof steps.
- `sendy_verify_membership` checks every address and the exact active count.
- `sendy_schedule_verified_campaign` schedules only a verified batch, then
  confirms the live status, one expected recipient list, and future send time.

Every write tool requires an explicit confirmation argument.

## Requirements

- Python 3.11+
- A self-hosted Sendy installation
- A Sendy API key
- A Sendy login with access to the brands you want to manage

Some list/custom-field and proof operations use Sendy's authenticated web
endpoints because equivalent public APIs are not available. Sendy upgrades may
change those endpoints, so test against your installation before production
use.

## Install

```powershell
git clone https://github.com/DaveTheProfessor/sendy-batch-ops-mcp.git
cd sendy-batch-ops-mcp
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e .
```

On macOS or Linux, activate with `source .venv/bin/activate`.

## Configure

Copy `.env.example` as a reference, but inject values through your MCP client or
secret manager. Do not commit a populated `.env` file.

Required:

```text
SENDY_BASE_URL=https://sendy.example.com
SENDY_API_KEY=...
SENDY_BRAND_ID=1
```

For list creation, custom fields, and live scheduling proof:

```text
SENDY_LOGIN_EMAIL=you@example.com
SENDY_LOGIN_PASSWORD_FILE=/absolute/path/to/sendy-password.txt
SENDY_SESSION_COOKIE_FILE=/absolute/path/to/sendy-session.json
```

Optional state and sender defaults:

```text
SENDY_LIST_MAP_FILE=/absolute/path/to/sendy-list-map.json
SENDY_CAMPAIGN_LEDGER_FILE=/absolute/path/to/sendy-campaign-ledger.json
SENDY_TIMEZONE=America/New_York
SENDY_FROM_NAME=Your Name
SENDY_FROM_EMAIL=sender@example.com
SENDY_REPLY_TO=replies@example.com
```

`SENDY_LOGIN_PASSWORD` is also supported, but a protected password file or
secret-provider injection is safer. A saved session is only a cache; automatic
login refreshes it when it expires.

## Run

```powershell
sendy-batch-ops-mcp
```

Or run the source directly:

```powershell
python server.py
```

Configure your MCP client as a stdio server using either command. Provide the
environment variables through that client's secret/configuration mechanism.

## Safety model

- State-changing operations require explicit confirmation flags.
- Brand IDs are explicit on list and campaign writes.
- Exact list names are reused rather than duplicated.
- Existing subscribers are not re-added.
- Invalid and duplicate email addresses are rejected.
- Imports are limited to 500 unique addresses per call.
- Scheduling is refused unless every address is subscribed and the list's
  active count equals the batch size exactly.
- Past and immediate sends are refused.
- A local ledger is never accepted as campaign proof.
- Existing campaign titles are reused only when the live list, time, and status
  match exactly.
- A new schedule is not reported complete until Sendy's live pages prove it.

## Tests

```powershell
python -m unittest -v test_server
```

The tests use mocks and do not connect to Sendy.

## License

MIT
