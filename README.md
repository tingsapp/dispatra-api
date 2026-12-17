# Dispatra API

FastAPI/PostgreSQL backend for company accounts and the manual delivery workflow. Dispatchers and Shippers create Orders through shared validation and pricing services. Dispatchers assign drivers and vehicles; drivers execute ordered visits and submit evidence. Verified completion records Completed and preserves the saved price and delivery proof. V1 has no invoicing. A separate worker delivers queued email. The Order agent worker reads company order mailboxes and books complete emails. The Dispatch agent recommends drivers for unassigned Orders and, in AUTO mode, assigns them.

Platform owners can configure one monthly SaaS plan at `/admin/billing` (owner API: `/api/v1/platform/billing/plan`). The price starts unset and the free trial is 30 days. Apply migration `0041_subscription_plan` before serving the new page. Plan configuration does not collect payments or change existing trial deadlines. Public plan terms are served at `GET /api/v1/subscription/plan` after migration `0042_public_subscription_plan`; all plan writes remain owner-only.

## Local setup

Use Python 3.12+ and PostgreSQL 16+. Create a virtual environment and install `requirements.lock`. Copy `.env.example` to `.env`, set your own database credentials, and load it before running commands. The migration connection must be separate from the restricted runtime login. Never run the API with owner or superuser credentials.

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.lock
set -a
. ./.env
set +a
.venv/bin/alembic upgrade head
```

The migration administrator creates the `dispatra_app` NOLOGIN group. Create your own restricted login and set its password with PostgreSQL's `\password` prompt:

```sql
CREATE ROLE dispatra_runtime LOGIN NOSUPERUSER NOBYPASSRLS;
GRANT dispatra_app TO dispatra_runtime;
```

```sh
.venv/bin/python -m app.bootstrap
.venv/bin/uvicorn app.main:app --env-file .env --host 127.0.0.1 --port 8000
```

## Platform owner

There is no public platform-owner signup and no default owner password. `app.bootstrap` creates the single `ADMIN` in a migrated database, using migration credentials from the loaded private `.env`. It only reads credentials from an interactive terminal (never pipes, files or arguments), asks for the password twice, requires 12+ characters with three character classes (or a 20+ character passphrase) and rejects a password containing the login ID. Only an Argon2 hash is stored; nothing is printed or logged. A database index permits exactly one owner.

```sh
cd api
set -a; . ./.env; set +a
.venv/bin/alembic upgrade head                   # the command refuses an unmigrated database
.venv/bin/python -m app.bootstrap --status       # "No platform owner exists." / "Platform owner exists: <login>"
.venv/bin/python -m app.bootstrap                # prompts: login ID, password, confirmation
```

Then sign in at `/admin` (for example `http://localhost:3000/admin`). Rerunning the create command when an owner exists changes nothing and exits with an error that names the existing login ID.

Recovery (forgotten password or lockout): run `.venv/bin/python -m app.bootstrap --reset-password` in a terminal on the server. It prompts for a new password, reactivates the owner, revokes every owner session, clears that login's rate-limit bucket and records `platform_owner.password_reset` in the audit log. Use `--status` to recall the login ID. Owners change their own password at `/admin/profile`, which also signs out their other sessions.

To change the owner login ID without changing its password, run `.venv/bin/python -m app.bootstrap --change-login` in an interactive server terminal. It normalizes and validates the new login, locks the single owner, rejects a stale account version, preserves its password and active state, revokes only that owner’s sessions, clears the old/new owner login-rate buckets and records `platform_owner.login_changed`. Repeating the saved login makes no further change. It does not create an owner or expose an HTTP enrollment endpoint.

A full installation data reset is a separate private maintenance operation (`app.maintenance_reset.reset_application_data`), never an HTTP endpoint or agent tool. It requires explicit operator authorization, stopped API/workers, a verified restore-tested backup, migration credentials, the exact database/table inventory, preserved owner login/version and a stable operation UUID. It clears every old business/history/session row, atomically restores the existing owner row without changing its password, and retains only migration metadata and required platform plan/provider configuration. A new private reset audit and idempotency record are written. Repeating the same operation returns its original result and cannot erase newly created companies. Any external Stripe subscription blocks the reset until resolved.

The owner cannot sign in to company workspaces and company endpoints return 404 for owner sessions; no impersonation exists. Platform endpoints require an owner session (anonymous 401, company roles 403), and mutations require the usual `Origin`, `X-Requested-With: Dispatra` and `Idempotency-Key` headers:

| Action | Endpoint |
| --- | --- |
| Agent progress and saved activity | `GET /platform/agents/monitor`, `/logs` |
| Technical reports and repair history | `GET /platform/agents/issues?status=OPEN|ALL` |
| Request checks / decide a report | `POST /platform/agents/technical/check`, `/issues/{id}/approve`, `/issues/{id}/reject` |
| Owner inbox + unread count | `GET /platform/notifications` |
| Mark owner notice / all notices read | `POST /platform/notifications/{id}/read`, `/read-all` |
| List/search companies (`search`, `status=ACTIVE|SUSPENDED`, `after`, `limit`) | `GET /platform/organizations` |
| Create company + first dispatcher (one transaction) | `POST /platform/organizations` |
| Company detail and Shipper/Driver/Order totals | `GET /platform/organizations/{id}` |
| Edit company name and optional phone/address (`version`, contacts also need `settings_version`); slug is immutable | `PATCH /platform/organizations/{id}` |
| Suspend / activate (`version`) | `POST /platform/organizations/{id}/suspend`, `/activate` |
| Administration audit history | `GET /platform/organizations/{id}/audit` |
| Dispatcher account (GET; POST only if the company has no dispatcher account) | `GET/POST /platform/organizations/{id}/dispatchers` |
| Save company name, dispatcher details and optional new password (both versions) | `PATCH /platform/organizations/{id}/overview` |
| Edit login ID/name (`version`) | `PATCH /platform/organizations/{id}/dispatchers/{user}` |
| Activate / deactivate / reset password (`version`) | `POST .../dispatchers/{user}/activate`, `/deactivate`, `/reset-password` |
| Sign out every session | `POST .../dispatchers/{user}/revoke-sessions` |

The admin bell uses an owner-only inbox for dispatcher company-settings/password changes and critical company alerts (reported operational issues, disconnected order mailboxes and uncertain quote-email delivery). It refreshes every 15 seconds, opens the related company and supports individual/all-read actions. Notices store generic metadata only and never send email or expose operational records; existing notification rows are reused without a migration. Company list/detail include `logo_url` from Company Profile settings (empty when absent); the owner list reads only the logo from those settings and preserves search, pagination and legacy companies without settings. Company detail includes `shipper_count`, `driver_count` and `order_count` from saved company-scoped records in all statuses (including archived Shippers/Drivers), separately from retained account/session counts. Older company-command replay results are enriched without reapplying writes. Creation accepts optional `phone` (50 characters) and `address` (500 characters). Company detail reads both from Company Profile settings and includes `settings_version`; Overview/name-edit contact writes require it to prevent stale overwrites. Omitted contacts preserve existing values; blanks clear them; unchanged address text preserves structured data. No duplicate organization columns or migration are needed. The Overview command accepts an optional nested dispatcher `new_password` (12–128 characters) and saves it atomically with details, revokes that account’s sessions and audits `dispatcher.password_changed`. The supplied password is never returned or stored in operation results or audit rows. The web UI uses this inline form; the generated reset endpoint remains available for compatibility. Dispatcher creation and password reset return a server-generated `initial_password` once; idempotent replays, later reads, audit rows and stored operation results never contain it (replays return `null`). Login IDs and nonblank phones are unique within each role across companies. Different roles may reuse either contact. Web `/login` and native driver sign-in require no company input; the API resolves it from role/email. Migration `0038_role_login` preserves accounts and stops if existing contacts conflict within a role. Companies are limited to one dispatcher account: additional creation returns 409 even if the existing account is inactive. Activation cannot enable a second dispatcher. Migration `0036_single_dispatcher` keeps the oldest active dispatcher, deactivates other active dispatchers, revokes their sessions and records the changes in administration history. Inactive historical accounts and their records are preserved. A partial unique database index prevents concurrent active dispatchers. Deactivating, resetting a password or revoking sessions deletes that account's sessions. The last active dispatcher of a company cannot be deactivated. Suspension deletes every session in the company and closes open driver duty; afterwards a correct password receives `403` "workspace is suspended", an incorrect one the normal `401`. Activation does not restore ended sessions. Orders, directory records and audit history are unchanged by any of these commands. Queued quote email for a suspended company is not cancelled.

Swagger is at `/docs`; the versioned API is `/api/v1`. Use the web public entry at `/`, platform administration at `/admin` (companies at `/admin/companies`, a company at `/admin/companies/{id}`, owner profile at `/admin/profile`), and company workspaces at `/{company-slug}/`. Authenticated Profile uses database company settings, session email/role, and real password changes. Other operational frontend screens use browser demo records; connecting them while preserving their original UI is a separate integration step.

## Vehicle subscription pricing

The default plan and company subscription `monthly_price` are prices per registered vehicle per month. Expected recurring revenue multiplies each contributing company's saved rate by its current non-archived vehicle count; inactive registered vehicles still count, and an empty fleet contributes zero. Amounts remain exact and grouped by currency, with annualized revenue equal to monthly revenue times 12. Subscription status/start-date rules and workspace access remain independent. Existing saved price/currency values are preserved; no payment collection or schema migration is introduced.

## Admin agent Monitor

Migration `0037_agent_monitor` stores agent runs, append-only activity logs, technical reports and coarse runtime-error counters. `/admin/monitor` shows a single request-to-delivery flowchart with Order/Dispatch agents in the flow and the Technical agent monitoring it. Red dots mark agents needing attention; clicking anywhere on an agent card opens its scoped reports, with complete open-issue counts in accessible labels and the dialog. Activity, approvals and fix history remain in optional bounded dialogs. Restart Order and Dispatch workers after upgrading to record their progress; an idle completed run is not proof a process is alive. The owner notification bell opens Monitor for technical reports.

Run the Technical worker separately, with the same loaded environment and restricted runtime `DATABASE_URL` as the API:

```sh
set -a; . ./.env; set +a
.venv/bin/python -m app.agents.technical_worker
```

The worker checks every minute and picks up requested checks or approved repairs on its five-second loop. `--once` performs one cycle. A cross-process advisory lock prevents overlapping Technical cycles; migration/owner/bypass-RLS credentials are refused before repairs. It checks expired sessions, failed email intake and mailboxes, uncertain email acceptance, TMS/import/webhook failures, repeated background-delivery errors, recent API/web/native error categories and overdue Order/Dispatch progress.

Automatic fixes are limited to deleting **already-expired sessions**, preserving live sessions and domain records. Retrying a failed Order-agent task or mailbox connection requires a versioned, idempotent owner approval tied to the original saved target version. Repairs use existing intake/poll use cases, active-company checks and audit. Changed targets are superseded; interrupted execution is reported rather than blindly replayed. Requeueing is not proof an Order has been created. Code/deployment/configuration changes, uncertain delivery and other problems are reported for investigation, never executed as arbitrary commands. Background email/push/webhook workers retain their existing retry authority.

`POST /api/v1/diagnostics/runtime` accepts authenticated WEB/DRIVER fixed error categories, rate-limited and scoped from the session. API 5xx and browser/native handlers record category/count/time only, never messages, stacks, URLs, bookings or credentials. Native reporting preserves the original crash handler and ends on logout. Agent tables have forced owner-only RLS and expose no private target IDs or email/provider data. Logs currently have no automatic retention/pruning. Deployments must migrate and supervise the new worker explicitly; running FastAPI alone does not perform checks.

## Local signup verification email

The API queues signup and resend codes; it does not send them itself. Localhost needs the dedicated verification worker even when the same SMTP account works in production. With the local database and API services configured, install its persistent user service:

```sh
bash scripts/local-verification install
bash scripts/local-verification status
```

The worker loads the same `api/.env` as the local API, including its restricted runtime database credentials, SMTP configuration and mailbox encryption key. It starts with the local API and at user-service startup, restarts after a crash, and consumes only `verification.requested` events. It does not start the order/customer email worker. Codes that expired while the worker was stopped are discarded; use Resend code on the verification page to request a fresh one. Starting the worker can send still-valid queued verification codes. `start` and `stop` control this local worker without changing production.

## Demo pricing in PostgreSQL

New companies automatically receive the versioned [demo pricing seed](app/operations/seeds/demo_pricing_v1.json). It preserves the current client presets: seven Rate Cards (five active methods, including Imported price, and two archived cards), four Service Levels, ten Vehicle Types (nine active with dimensions and equipment, plus the retired `veh_5_ton`), thirteen Accessorials, fuel surcharge, GST/HST settings, and the 0–99 lb / Zone 1 / $20 starter matrix. Fragile starts at $15 and DG at $25 per flagged package unit; both rates are editable. No real driver, Shipper, Order, or payment account is created by this pricing seed.

For an existing company:

```sh
.venv/bin/python -m app.operations.seeding --company acme
```

The dispatcher can also call `POST /api/v1/companies/{slug}/pricing/seed` with an `Idempotency-Key`. Reruns add missing preset codes and leave existing values, archived/deleted catalogue entries, and default-card selection unchanged. The Imported price preset is active, never the company default, and adds no surcharges. Existing imported cards, including custom or archived cards, are preserved. Migration `0035_imported_rate_card` adds the missing preset to existing companies without changing other cards. Browser localStorage is never imported. The seed is demonstration configuration, not a determination of a company's applicable tax rates.

## Persistent demo accounts

Run the explicit administrator command after loading `.env` and applying migrations:

```sh
.venv/bin/python -m app.demo
```

This ensures the installation's admin and creates the dedicated `demo` company (Dispatra Demo), these accounts, one linked demonstration van, and the pricing presets above:

| Account | Email login | Portal path |
| --- | --- | --- |
| Admin (platform) | `admin@example.com` | `/admin` |
| Dispatcher | `dispatcher@example.com` | `/demo/` |
| Shipper | `shipper@example.com` | `/demo/shipper` |
| Driver | `driver@example.com` | `/demo/driver` |

All four seeded demo accounts start with password `123456`, stored as separate Argon2 hashes in PostgreSQL. The first run writes a private, Git-ignored `.local/demo-accounts.json` file (mode 0600) containing initial login details. Reruns preserve passwords, profile edits, disabled accounts, and pricing edits. The admin is created only when the installation has none; an admin created earlier with `app.bootstrap` is kept unchanged and reported with no password. Change the demo admin password at `/admin/profile`, and never run `app.demo` on a production database. The command refuses an unrelated company already using `demo`; it is never run automatically on application startup. For a new database, use `--credentials-file` with a new path if an older credentials file already exists. The file contains initial credentials only and is not updated by later password changes.

The demo Shipper uses the Fixed card so pricing works without an external distance request. Driver and Warehouse addresses are fictional Vancouver examples. The driver starts off duty, with no fabricated GPS or completed work. Driver login is implemented at the API; the web Driver route still needs its operational screen. Operational frontend screens continue using their existing browser stores until connected.

### This workspace's local database

The local development database is `dispatra_demo` on `127.0.0.1:55432`. Its data and PostgreSQL runtime are in the ignored `api/.local/` directory, outside disposable test storage. Owner and restricted runtime credentials are in the private `api/.env`. Normal server restarts preserve the records. After reboot, start it explicitly:

```sh
cd api
scripts/local-db start
.venv/bin/uvicorn app.main:app --env-file .env --host 127.0.0.1 --port 8000
```

On this machine the database is managed by `dispatra-local-db.service` in the user systemd session; use `systemctl --user start dispatra-local-db.service` and `systemctl --user status dispatra-local-db.service`. Its local PostgreSQL configuration uses `recovery_init_sync_method=syncfs` to avoid slow per-file synchronization during crash recovery. A user-service override requests PostgreSQL fast shutdown (`SIGINT`) and allows ten minutes for a safe stop.

Use `scripts/local-db status` or `scripts/local-db stop` to manage it. This script controls the local installation prepared in this workspace; a fresh clone can use the PostgreSQL/Compose setup above, then run `app.demo`. Keep `.local/` and `.env` out of Git and retain the database directory for persistent data. Never point test commands at `dispatra_demo`.

### Connected TMS and Dispatra API

A dispatcher connects one TMS under Integrations → Connected TMS (API address, key or token, endpoints, field maps, webhook or polling). Credentials and secrets are encrypted with the same server-only `MAILBOX_ENCRYPTION_KEY`; TMS and webhook hosts must resolve to public addresses (`TMS_ALLOW_PRIVATE_HOSTS=true` only for local testing). TMS webhooks post to `/api/v1/companies/{slug}/integrations/tms/events`, signed with HMAC-SHA256 of the body in `X-Signature`. Run the integration worker alongside the API for fleet sync, order polling, order processing, status delivery to the TMS and the company webhook:

```sh
.venv/bin/python -m app.integrations.worker
```

The Dispatra API accepts `Authorization: Bearer dsp_…` keys created under Integrations → Dispatra API, limited to the documented order, shipper, driver, vehicle and catalogue endpoints. See [spec.md](spec.md) §14.

## Manual workflow

All paths below are beneath `/api/v1/companies/{slug}`. Mutations require an allowed `Origin`, `X-Requested-With: Dispatra`, and an `Idempotency-Key` of 16–80 alphanumeric/hyphen characters. Edits/transitions require the returned `version`; driver Route commands also require `generation`. Keep the same key and identical payload when retrying a command. Stop and item IDs are client-generated UUIDs that must remain stable across retries.

| Workflow | Endpoints |
| --- | --- |
| Company identity, taxes, units, fuel, dispatch limit | `GET /settings`, `PUT /settings` |
| Service Levels, Accessorials, Vehicle Types | `GET/POST /catalog`, `PUT/DELETE /catalog/{id}` |
| Rate Cards | `GET/POST /rate-cards`, `PUT /rate-cards/{id}`, `POST /rate-cards/{id}/archive` |
| Shipper profile and generated login | `GET/POST /shippers`, `GET/PUT /shippers/{id}`, `POST /shippers/{id}/archive` |
| Driver profile, duty edit and generated login | `GET/POST /drivers`, `GET/PUT /drivers/{id}`, `POST /drivers/{id}/archive`, `POST /drivers/{id}/reset-password` |
| Fleet vehicles | `GET/POST /vehicles`, `GET/PUT /vehicles/{id}`, `POST /vehicles/{id}/archive` |
| Shipper self-service | `GET/PATCH /shipper/profile`, `GET /booking-options` |
| Preview / prospect quote | `POST /pricing/preview`, `POST /quotes`, `GET /quotes/{id}` |
| Booking / revision / cancellation | `GET/POST /orders`, `GET/PUT /orders/{id}`, `POST /orders/{id}/cancel` |
| Manual assignment / planned Route release | `POST /orders/{id}/assign`, `GET /routes`, `POST /routes/{id}/release` |
| Driver profile and duty | `GET /driver/profile`, `POST /driver/duty`, `POST /driver/duty/{id}/end` |
| Driver telemetry and manifests | `POST /driver/location`, `GET /driver/routes`, `GET /driver/routes/{id}` |
| Route start / execution / finish | `POST /driver/routes/{id}/start`, `POST /driver/routes/{id}/stops/{visit}/arrive`, `POST /driver/routes/{id}/stops/{visit}/complete`, `POST /driver/routes/{id}/finish` |
| Evidence | `POST/GET /driver/stops/{stop}/evidence`, `GET /evidence/{id}`, `GET /orders/{id}/delivery-proof` |
| Issues and resolution | `POST /orders/{id}/issues`, `GET /issues`, `POST /issues/{id}/resolve` |
| Operational reporting | `GET /monitor`, `GET /analytics`, `GET /analytics/export.csv`, `GET /drivers/{id}/activity` |

Logins use `/api/v1/auth/login` with `portal: dispatch`, `customer`, or `driver`, email/login ID, and password; the API resolves the company from the selected role and account. A new operational Shipper or Driver and its user account are created in one transaction. The generated password is returned once, is never persisted in idempotency results, and is absent on replay. If the first response is lost, use the reset workflow. Existing customer-account endpoints remain compatible; operational Shipper email changes are managed by the dispatcher, and Warehouse Address edits use the structured Shipper endpoint.

Shipper identities come from the authenticated session. Shippers cannot select another account/payer, override Rate Cards, submit arbitrary pricing distance, adjust prices, assign drivers, or perform billing. Driver manifests exclude pricing, payer records, internal notes, and other drivers' work.

## Pricing and routing

Money uses Decimal and cent rounding. Pricing supports Base + Distance, Fixed, Zone, Hourly, and explicit legacy imported totals; fixed service/vehicle charges; flat Accessorials; fuel; Shipper discounts; card minimums; and separate enabled GST/HST and provincial tax lines. Canonical units are km/kg/cm. Saved Orders retain the pricing context; explicit revisions retain previous snapshots. Completion leaves the saved customer price unchanged, including Hourly estimates. Billing and settlement happen in external systems. A Quote never creates an Order.

A booking with missing rates/distance or a failed routing provider is retained as `NEW` with `pricing.status: NEEDS_ATTENTION`; it cannot be assigned until reviewed. No fabricated zero price is used. Dispatchers can provide verified standalone Order distance. Shipper distance-based bookings use server routing when configured or wait for dispatcher pricing review.

- `ROUTING_PROVIDER=demo`: local planning from straight-line distance × 1.4 (streets) at 30 km/h (city driving), clearly labeled `DEMO_CITY_ESTIMATE`. Fleet plans (Plan all) and straight-line ETA fallbacks use the same estimate. This makes no external requests and is not a road ETA. It never supplies authoritative distance-based prices.
- `ROUTING_PROVIDER=google`: set a server-restricted `GOOGLE_ROUTES_API_KEY` with Routes API enabled. Assignment obtains a road-time matrix; standalone Order pricing obtains road distance. Only required fields are requested. Routing calls occur on explicit pricing/planning commands, not Monitor reads or map animation. Replayed successful mutation keys reuse committed results. Raw provider responses are not cached in PostgreSQL.
- `DISPATCH_ROUTING_PROVIDER=tomtom`: opt into operational truck routing separately from Google commercial pricing/geocoding. Requires server-only `TOMTOM_API_KEY`, Routing API + Matrix Routing v2 API and explicit shared exterior truck measurements under Vehicle Types. See [TomTom setup, ETA behavior and limits](docs/tomtom-routing.md).
- Tracking map: `GET /orders/{id}/tracking/map` returns a Google Static Maps PNG of the tracking view. Enable the Maps Static API on the Google Cloud project; the key is `GOOGLE_MAPS_STATIC_API_KEY` (falls back to `GOOGLE_ROUTES_API_KEY`). Set `GOOGLE_MAPS_URL_SIGNING_SECRET` (the project's URL signing secret) so every request is signed. Requires `ROUTING_PROVIDER=google`; otherwise the endpoint answers 409 and clients show no map. Road geometry is cached in memory per Order version and images for 60 seconds per exact map.
- Unconfigured routing fails for assignment instead of silently inventing travel times. Google-backed planning is capped at 25 stops per Route; standalone pricing supports 27 stops. Legacy Google planning times exclude live traffic and do not certify commercial vehicle road restrictions. TomTom operational routing uses traffic and explicit truck profiles; see its separate limits above.

Reference: [Google route matrix](https://developers.google.com/maps/documentation/routes/compute_route_matrix), [route directions](https://developers.google.com/maps/documentation/routes/compute_route_directions), and [provider storage/display policies](https://developers.google.com/maps/documentation/routes/policies). Production UI must retain required attribution.

Both travel modes validate explicit item links, pickup precedence, per-stop physical weight/volume/pallet capacity, package fit, driver duty, DG qualifications, crew/equipment, exclusive service, vehicle custody, time windows, route work time and stop limits. Search is bounded and reports whether it exhausted its search budget; no feasible result means dispatcher review. Executing Routes cannot be silently rearranged. Release a planned Route before changing its assignments.

## Completion and evidence

Drivers record arrival and confirm actual quantities at every ordered visit. A short load or failed delivery is reported as an issue and cannot be treated as completed cargo. Receiver-present delivery requires a recipient name and signature; unattended delivery requires permission, safe placement and a photo. Required photos cannot be bypassed. Bounded PNG/JPEG evidence is stored in tenant-scoped PostgreSQL rows, served only through authorized downloads, and retained until server confirmation.

Offline clients retain action UUIDs, expected versions, generation, capture times, dependencies, and evidence until the server acknowledges them. Start Route requires an online request; saved execution actions can be replayed in order. End Duty defines the final allowed capture time; later uploads can contain only earlier samples. Logout and driver password reset close open duty sessions.

Valid completion records `COMPLETED` and the completion time. All required cargo movements, POD and issue resolution checks remain enforced. Dispatcher completion is still audited and explicitly marked on delivery proof. Completion does not reprice an Order or create financial documents. Migration `0028_remove_invoicing` maps existing `INVOICED` Orders to `COMPLETED`, archives old invoices and invoice email records privately, and retires their pending outbox requests. These archives are not available to the API runtime role. Migration `0029_remove_payment_terms` also archives and removes obsolete Shipper payment defaults. Back up the database before migration.

## Quote and delivery-update email

A dispatcher queues a priced, unexpired prospect Quote with `POST /quotes/{id}/send` and `{ "version": 1, "recipient": "buyer@example.com" }`. Explicit commands require an `Idempotency-Key` and return a delivery record with `PENDING` status. `GET /email-deliveries/{id}` reports `PENDING`, `SENDING`, `SENT`, `FAILED` or `UNKNOWN`. A resend is a new explicit command after the preceding attempt reaches a terminal state. Connected company mailboxes also queue allowed delivery notifications for Shippers with email updates enabled. Completion never queues an invoice email.

Configure the private server `SMTP_*` values from `.env.example`, or connect the company mailbox in Settings.

`SMTP_USERNAME` is the mailbox login; `SMTP_FROM` is the provider-authorized sender address and may differ when using a verified alias. `SMTP_FROM_NAME` optionally sets its display name. For the Dispatra Google alias, authenticate as `support@tingsapp.com` and send as `contact@dispatra.com` with display name `Dispatra`. Keep the app password only in private runtime configuration. Aliases share the authenticated mailbox's sending allowance. Company-connected mailboxes retain their own login, sender and company name. Restart the API and active email/verification workers after changing runtime settings.

Run the separate delivery worker:

```sh
.venv/bin/python -m app.operations.email_worker
```

`--once` processes eligible requests and exits. The worker commits a tenant-scoped lease before SMTP I/O. Temporary failures retry up to five times; rejection becomes `FAILED`, uncertain acceptance becomes `UNKNOWN` and is not automatically resent. Queueing is not proof of SMTP acceptance or inbox delivery. Delivery-status projections never contain passwords or email bodies.

## Order agent (email intake)

A dispatcher connects one company IMAP mailbox under Settings → Mailbox (host, port 993, username, app password, folder, optional default service). The password is checked by signing in, then stored encrypted with the server-only `MAILBOX_ENCRYPTION_KEY` (a Fernet key; see `.env.example`) and never returned. Mailbox hosts that resolve to private, loopback or other non-public addresses are refused. Run the agent worker alongside the API:

Instead of an app password, a dispatcher may **Sign in with Microsoft** or **Sign in with Google** (needed for most Microsoft 365 mailboxes, which refuse app passwords). The API then reads over IMAP and sends over SMTP with XOAUTH2, keeping the refresh token sealed in the mailbox secret and refreshing access tokens as needed. Set `MICROSOFT_MAIL_CLIENT_ID/SECRET` and/or `GOOGLE_MAIL_CLIENT_ID/SECRET` (see `.env.example`) and `CONNECTOR_PUBLIC_ORIGIN`; register `{origin}/api/v1/mailbox-oauth/callback` as the redirect URI. A revoked sign-in shows as a mailbox sign-in failure until the dispatcher signs in again.

```sh
.venv/bin/python -m app.intake.worker
```

Every minute (`--interval`, minimum 15 s; `--once` runs one cycle) it reads new mail read-only (messages stay unread; the first connection starts at the mailbox's current end, so earlier mail is never imported) and stores each Message-ID once. OpenAI (`OPENAI_API_KEY`, model `ORDER_AGENT_MODEL`, default `gpt-5.5`, `store=false`) extracts structured booking facts only; deterministic code then maps units to kg/cm, verifies addresses through Google Geocoding (`GOOGLE_GEOCODING_API_KEY`, falling back to `GOOGLE_ROUTES_API_KEY`; requires `ROUTING_PROVIDER=google` and the Geocoding API enabled) and validates the shared `Booking` schema. An Order is created automatically only when every required fact is present, the sender is an active Shipper's email and the receiving provider's topmost `Authentication-Results` shows DMARC or aligned DKIM pass; the agent then books through `orders.create_order` as that Shipper's own account, recorded as `AGENT`, with source `EMAIL`. Otherwise the email waits for a dispatcher as `NEEDS_REVIEW` (with the exact missing facts), `UNKNOWN_SENDER`, `NOT_AN_ORDER` or `FAILED` (AI errors retry up to three times). Emails that are not Orders yet appear as Draft rows in the dispatcher's Orders list, where they can complete a draft in the normal order form, link an unknown sender to a Shipper, ask the agent to read an email again, or discard it. Logs contain error class names only.

## Dispatch agent

For an unassigned, priced Order the agent lists every active driver: drivers that fail a hard check (no attached vehicle, off duty, another active or started Route, qualifications, equipment, capacity, windows, maximum work time) are excluded with the check's own message; the rest are feasible candidates with metrics (estimated extra fleet driving, distance to pickup from fresh GPS or the vehicle parking address, Orders already on the planned Route it would join, slack before the earliest deadline, Shipper-requested driver, booked vehicle type). Screening uses the built-in travel estimator, so it never calls a paid routing provider; the assignment command re-checks everything with road travel before saving. OpenAI (`OPENAI_API_KEY`, model `DISPATCH_AGENT_MODEL`, default `ORDER_AGENT_MODEL`, reasoning `DISPATCH_AGENT_REASONING`, `store=false`) only orders those candidates and writes a one-line reason; it sees metrics and Order counts, never addresses, contacts, prices or notes. It cannot add or drop a candidate, and any AI failure falls back to the rule score (`ranked_by: RULES` with an `error_code`). Every evaluation is stored in `dispatch_decisions`.

- `POST /companies/{slug}/orders/{id}/dispatch-suggestions` (dispatcher; `?refresh=true` re-evaluates, otherwise a suggestion under two minutes old is reused) and `GET .../dispatch-decisions` (history).
- `POST /companies/{slug}/dispatch-decisions/{id}/approve` (`version`, `driver_id`, Idempotency-Key) assigns a recommended driver through the shared `assign` command, joining that driver's planned Route when there is one.
- Feasible existing-route consolidation is preferred when adding the order requires no more driving than starting the best feasible new route. AI and estimated fleet proposals cannot override this preference; capacity, timing, duty and route safety checks still apply. Existing assigned orders are not moved automatically.

- Company settings `dispatch_mode` is `MANUAL` (default) or `AUTO`. In AUTO the worker assigns priced `NEW` Orders immediately after booking, including future-scheduled Orders to the best candidate as a system dispatcher; the audit row has no user and the event actor type is `AGENT`. When the command refuses a candidate, the next one is tried (up to three). With no driver the decision is `NO_CANDIDATE`, Monitor shows a `NO_DRIVER` Needs Attention item with the most common reason, dispatchers are notified once per Order version, and the Order is evaluated again every five minutes. Dispatchers are notified of each automatic assignment.

```sh
.venv/bin/python -m app.dispatch.worker
```

On this local workspace, install and enable the dedicated assignment worker with `bash scripts/local-dispatch install`; inspect, start or stop it with `status`, `start` or `stop`. The user-systemd service loads the existing private `.env`, restarts after failure, starts with the user session/API, and remains separate from `dispatra-local-operational.service`, which monitors orders without assigning them. AUTO only evaluates orders while the company is open in its configured timezone; driver duty, route feasibility and all assignment checks still apply.

`--interval` defaults to 30 s (minimum 10 s); `--once` runs one cycle. After AI ranking, the worker rechecks the dispatch mode under the company lock before saving, so switching to MANUAL stops an in-flight automatic assignment. Late-delivery re-planning and reassignment of already assigned Orders are not part of this agent yet.

## Driver push notifications

Native driver phones register their Firebase Cloud Messaging token with `PUT /api/v1/companies/{slug}/driver/push-device` after sign-in; the registration is deleted with its login session. Driver inbox notifications (assignment, route release, dispatcher duty changes) and chat messages from dispatch or a Shipper queue a push in the same transaction. Push text names the Order number or sender only. Set `FIREBASE_SERVICE_ACCOUNT_FILE` to the Firebase service-account JSON (Firebase console → Project settings → Service accounts; keep it out of the repository, readable only by the API user) and run the delivery worker:

```sh
.venv/bin/python -m app.push.worker
```

`--once` drains queued pushes and exits (cron-friendly). Failed deliveries retry with back-off when no phone received the push; tokens FCM reports as unregistered are removed.

## Events, sync and notifications

Audited company mutations append rows to `events` and create recipient `notifications` in the same transaction (`app/events`). The web client and updated native driver client prefer `WS /api/v1/companies/{slug}/ws?cursor=` (HTTPS uses WSS), streaming the same authorized sync snapshots and notification/chat counts. Browser authentication uses the existing secure session cookie and allowed Origin; native drivers use the bearer header. Streams revalidate access, send heartbeats every 15 seconds, and replay missed events from the last processed cursor. GPS uploads publish tracking invalidations, never coordinates. `WEBSOCKET_SYNC_SECONDS` defaults to 1 (bounded 0.25–5); short restricted-role reads of the durable shared event log work across API processes without holding a database connection across network waits. HTTP `GET /api/v1/companies/{slug}/sync?cursor=` remains the disconnected/older-client fallback and waits the returned `next_poll_ms`; `SYNC_POLL_MS` defaults to 15000 (bounded 1000–300000). The proxy must forward WebSocket upgrades; the current Caddy reverse proxy does so through the existing `/api/*` route. A worker or later agent reads the log with `app.events.feed.consume`/`advance` under its own consumer name. Events are not yet pruned. Firebase delivery uses the separate push worker; notification email uses the existing email outbox worker.

## Verification and contracts

```sh
.venv/bin/python -m app.export_openapi
cd ../client
npm run generate:api
npm run lint
```

For tests, migrate a disposable PostgreSQL database named `*_test`, set `TEST_OWNER_DATABASE_URL` and `TEST_DATABASE_URL` to its owner/restricted logins, and run `.venv/bin/python -m pytest -q`. Tests truncate that database. They use explicit demo travel or mocked Google responses; they make no billable provider calls. See [state.md](state.md) for verified scope and outstanding integrations.

The [operations module map](app/operations/README.md) describes command and query ownership and the automation boundary. Tenant-scoped outbox leases and retries support the email worker and the dispatch, intake, integration, connector and push workers. This local workspace runs the email worker separately; a deployed environment must start and supervise it explicitly. Order listing accepts tenant-scoped `date_from`, `date_to`, `status`, `service_id`, `pricing_status`, `search`, `after`, and `limit` filters. Archive commands require the current record `version` and an `Idempotency-Key`; they preserve historical Orders and block active dependencies. Normal Shipper/Driver/Vehicle lists omit archived rows; dispatcher reads can request `include_archived=true` for historical records. New Drivers receive a stable organization-unique number from the API.

## Web API contract

The original dispatcher UI and role portals now call these operational endpoints while retaining their established layouts. Booking actors can read `/booking-preferences` (currency, time zone, units, tax and fuel switches/rates, work hours and holidays); dispatcher quote history uses paginated `GET /quotes`; driver issue reports use `POST /driver/stops/{id}/issue`. Proof and reporting projections are typed in OpenAPI. See the [client state](../client/state.md).

## Native Android driver client

The [driver app](../driver/README.md) uses `POST /api/v1/auth/driver/login` with `{login_id, password}` and sends the returned opaque token as `Authorization: Bearer dm_…`, plus `X-Requested-With: Dispatra`. It does not send a browser session cookie or spoof an Origin. Browser CSRF rules are unchanged. `POST /api/v1/auth/driver/password` returns a replacement native session; logout and administrative revocation invalidate these same sessions.

Migration `0019_driver_notifications` stores private assignment/release inbox records. `GET /api/v1/companies/{slug}/driver/notifications` lists the driver’s newest messages; `POST /driver/notifications/{id}/read` requires version and idempotency key. The inbox is polled by the app; Firebase remote push is not configured.

## Google VM release (2026-10-12)

The deployed API and web client support WSS on the existing HTTPS port through Caddy. HTML responses at `/` and workspace routes use `Cache-Control: no-cache`; hashed `/assets/*` remain immutable. Refresh an already-open browser to load the new client. The Firebase service-account file is `/etc/dispatra/firebase-service-account.json`, owner `dispatra-app`, mode `0600`; `/etc/dispatra/api.env` points `FIREBASE_SERVICE_ACCOUNT_FILE` to it, and `dispatra-push.service` starts the delivery worker after reboot. A phone must sign in to the live server and allow notifications to register its FCM token.


### Operational agent

After migration `0040_order_watch`, run the operational monitoring worker separately with the same restricted runtime environment as the API:

```sh
.venv/bin/python -m app.order_watch.worker
```

`--once` runs one bounded review. The admin Monitor's **Review orders** action queues this worker; queue acceptance does not mean execution. It does not assign, reroute, change prices, alter tracking, or repair technical failures. Traffic-aware data uses the configured operational provider: Google road estimates or TomTom with explicit truck profiles. Missing provider data and demo mode never manufacture ETA/traffic evidence. Truck profiles improve routing but do not certify legal road access. Existing native automatic arrival rules remain unchanged. Stop service time comes from the booked plan; the agent asks for clarification rather than inventing a waiting cause. Driver progress replies are online-only; unsafe/damage/vehicle replies use the existing operational issue workflow.

## Public company trials

The homepage company identifier opens `/signup?company={slug}`. `POST /api/v1/auth/signup` accepts `{slug, name, full_name, email, phone, password}` and an `Idempotency-Key`, creates a new company plus its dispatcher and standard catalogues, and signs the user in. Role and trial dates are server-controlled. Trials last 30 days; access then becomes Suspended until the platform owner uses Activate. Activation preserves trial history, revokes old sessions and closes old duty. Existing companies are unaffected. Migration `0039_trial_signup` adds nullable trial dates. The effective organization active predicate enforces the cutoff for sessions, API keys, streaming, ingress and worker selection without requiring a new worker.

### Trial email verification

New trial companies remain inaccessible until the dispatcher confirms a six-digit email code at `/signup/verify`. Codes expire after 10 minutes, resends wait 60 seconds, and five incorrect codes require a new code. The 30-day trial begins on confirmation. Existing companies retain access. Configure the existing platform `SMTP_*` sender and `MAILBOX_ENCRYPTION_KEY`, apply migrations, and supervise this dedicated worker alongside the API:

```sh
.venv/bin/python -c "from dotenv import load_dotenv; load_dotenv('.env'); from app.verification_worker import main; main()"
```

This worker sends verification messages only. Temporary SMTP failures retry; unknown acceptance waits for an explicit resend. Delivery content is encrypted until sent, and codes are never printed or returned by the API. Signup/login return a verification challenge until confirmed; refresh uses the restricted HttpOnly cookie, while normal workspace authentication remains blocked.


## Named TMS connectors

The dispatcher launch list is Rose Rocket, CartonCloud, Truckbase, Tailwind TMS and AscendTMS. The first two have server-only authentication preparation defaults; the last three are Request setup until implemented. Complete reviewed import profiles, registered vendor credentials and sandbox acceptance remain required before live activation. See [setup and activation instructions](docs/tms-connectors.md). Existing saved legacy connections are preserved.


Owner connector administration is available at `/admin/integrations` after migration `0055_connector_management`. Apply the migration before restarting the API and named-connector worker. Admin Integrations is now a read-only connector card overview with connected-dispatcher counts and no tabs or control/request workflow. See [TMS connectors](docs/tms-connectors.md) for visibility, counts, Rose Rocket progress and vendor activation requirements.

### Samsara account connection

The dispatcher Samsara connector supports Test connection, then Connect using an API token with **Read Org Information** under **Setup & Administration**. Requests go server-side to the fixed `https://api.samsara.com/me` endpoint. Test does not save the token; Connect verifies again and encrypts it with `MAILBOX_ENCRYPTION_KEY`. Reconnecting cannot replace a different account until disconnect; disconnect clears stored credentials. The connected card can recheck saved account access. This is account verification only: no fleet imports, status writes, worker synchronization or External TMS AUTO eligibility are enabled. An explicit provider pause remains enforced. No provider profile or registered OAuth app is needed for this direct token flow.

### Order-email attachments

The Order agent reads new email bodies together with supported attachments: PDF (including scans), JPEG/PNG/WEBP photos, DOCX, XLSX, CSV/TSV and TXT. Attachments are encrypted at rest and submitted inline to the configured OpenAI Responses extractor with store=False; no public file URLs or downloadable attachment endpoints are created. The existing whole-message limit is 5 MB, with at most five attachments and 4 MB decoded file content. Legacy DOC/XLS, unsupported/corrupt files, Office documents containing embedded images, sheets exceeding 1,000 rows and ambiguous bookings go to Needs review. Valid extracted bookings still use the same sender/shipper checks, address validation, pricing and idempotent Order creation. Previously imported emails cannot recover files that were never stored; resend a new booking email to exercise the new path. Run the existing `python -m app.intake.worker` continuously alongside the API.

On this local workspace, the order-email agent is managed by `dispatra-local-intake.service` in the user systemd session. It loads the existing API `.env` and polls enabled mailboxes without sending test emails.


Multiple email bookings are extracted separately, with independent references, stops, cargo, validation, pricing and Order records. Each booking has its own intake/review result. Missing data on one booking does not block valid siblings. Split booking facts and source-message/index metadata are retained; retries validate only that booking and do not re-extract or duplicate already-created siblings. Attachments are stored once on the original intake.

### Technical agent recovery and AI diagnosis

Apply migration `0060_technical_recovery` before deploying the updated API/worker and generated clients. Run the existing `python -m app.agents.technical_worker` with restricted runtime credentials. Configure `OPENAI_API_KEY` and, when desired, `TECHNICAL_AGENT_MODEL` (default `gpt-6-astra`) and `TECHNICAL_AGENT_REASONING` (default `low`). Secrets remain server-side. The worker makes at most one compact AI assessment per cycle by default (`TECHNICAL_DIAGNOSIS_BUDGET=1`), has no provider retries, and falls back to explicit deterministic rules.

The model diagnoses and recommends; deterministic checks authorize recovery. Automatic actions are expired-session maintenance and verified read-only mailbox reconnection for known transient errors. Browser recovery retries selected safe reads. Risky code/deployment changes, credentials, business writes and uncertain deliveries escalate. Approved Order retries are only marked fixed after their saved terminal outcome is verified. Successful recoveries do not notify the admin. Unresolved company incidents use owner notifications; platform incidents use the admin bell's persistent attention count.

Measure server recovery using saved technical issue status/automatic/fixed_count and assessments. Browser READ_RECOVERED/READ_RECOVERY_FAILED counters are throttled samples and must not be presented as an exact resolution rate. No 90% result or universal self-repair is claimed. The optional code-repair worker below supports local development and an explicitly configured production installation.


### Local client/API code repairs

Apply migrations through `0062_repair_run_purpose` after backing up the local PostgreSQL database. Linux Bubblewrap, the existing API `.venv`, client `node_modules`, the bundled Node binary, and `api/.local/postgres-runtime` are required. Source repairs use `OPENAI_API_KEY`, `TECHNICAL_CODE_MODEL` (default `gpt-6-astra`) and `TECHNICAL_CODE_REASONING` (default `medium`). Only recurring API/web failures are eligible by default (`TECHNICAL_REPAIR_MIN_OCCURRENCES=2`); source selection is capped at five files/60,000 characters, and selection/proposal/review responses at 350/8,000/1,200 tokens. No provider credentials reach test processes.

Install and enable both local workers with `bash scripts/local-technical install`; restart, inspect or stop them with `start`, `status` or `stop`. Installed user-systemd services start with the user session and have memory, process and CPU limits. `start` without installation creates session-only transient services. They set `TECHNICAL_LOCAL_CODE_REPAIR=1` and load the existing `.env` privately. The application services must be the matching `dispatra-local-api`, `dispatra-local-client`, `dispatra-local-intake` and `dispatra-local-operational` units, with this checkout as their working directory. This local installer never changes production services. Production uses the separate configuration below.

The runner requires a failing-before/passing-after regression and the existing tests (plus web type/build checks), independent risk review and unchanged source before applying anything. It restarts only the matching local services, verifies health, observes new errors for 30 seconds, and rolls back a failed installation. Review source proposals, test logs, snapshot hashes and rollback journals under `.local/code-repairs/<report-id>/`. Do not delete an INSTALLING journal before resolving an interrupted repair. Successful fixes stay quiet; failed or risky work appears in admin notifications with the reason.

Verification commands: `python -m unittest tests/test_code_repair_unit.py`; `RUN_CODE_REPAIR_SANDBOX_TESTS=1 python -m unittest tests/test_code_repair_sandbox_unit.py` (explicit namespace/database acceptance); and `pytest tests/test_code_repair_queue.py` using the documented disposable test database variables.


### Production Technical monitoring and tested repair

The Technical scheduler remains a separate application worker, running health scans about once a minute. Browser/API diagnostics feed the bounded repair queue. An additional standard-library watchdog runs on the existing server every 30 seconds, independently of the API and database. It verifies application services, database readiness, website entry points, static assets, certificate validity and available disk space. Website checks use loopback TLS with the real hostname, avoiding recurring public asset downloads. It only starts inactive services; it never resets a database or forcibly restarts active business workers. Unresolved failures after three minutes email `TECHNICAL_ALERT_EMAIL` through the existing SMTP configuration, with durable deduplication and retry. Recovery before that deadline is quiet.

Production configuration templates are under `scripts/production-technical/`. Keep `TECHNICAL_PRODUCTION_CODE_REPAIR=0` until isolation and regression acceptance pass. The root-owned `production-control.py` helper permits only named service start/stop commands and UUID static-release activation. The code worker uses `ProductionInstaller`, a shared release lock, a bounded maintenance lease, source-change checks, durable rollback journals, post-release readiness checks, exact web entry verification and a 30-second new-error observation window. Web publication uses the exact artifact exported from the successful isolated test/build run and retains older assets for open tabs. Runtime credentials never reach generated tests. Test dependencies must match deployed runtime versions; PostgreSQL tests use a disposable database and the restricted tenant role.

Generated fixes cannot edit repair controls, existing tests, migrations, credentials, authorization or protected business commands. Each proposal must pass independent review, reproduce a failing assertion on the original code, pass on the candidate, pass the existing project suite and (for web) type/build checks. Unsafe, unreproducible, exhausted or failed repairs require admin attention. Disk-space and worker resource limits protect the running app. This is bounded automatic repair, not a guarantee of detecting every defect, preventing every regression or solving a fixed percentage of incidents. Native app binary changes require a separate release.

`GET /api/v1/availability` exposes only a fresh watchdog healthy/unavailable signal; stale or missing state returns 503. Availability probe failures do not become new application-code incidents. Google Cloud uptime checks and alerting are intentionally not configured, per the owner's no-additional-monitoring-service requirement. The watchdog adds no separate service subscription and uses the existing server; existing hosting and AI API costs continue. A complete server/network outage cannot send an alert without a separately hosted monitor.


### Transactional email presentation

Verification codes, delivery quotes, all Shipper order-update notifications, and watchdog service alerts share `app/email_templates.py`: a responsive table layout with a Dispatra logo header, message heading, structured content, and sender/context footer. Plain-text alternatives, saved quote amounts, notification preferences and delivery/retry boundaries are preserved. SMTP attaches `app/assets/dispatra-logo.png` as an inline CID image; ship this asset with the API (it is the existing web wordmark). Existing queued HTML without a CID reference remains readable without an added image. No remote image download is required.

Deploy the updated `scripts/production-watchdog.py` to its installed `/usr/local/libexec/dispatra-watchdog.py` location when releasing this design. It loads the dependency-free presentation module from `/opt/dispatra/api/app/email_templates.py` and retains its original plain-text alert if those application files are unavailable. No database migration or OpenAPI change is required.


### Public chat support tickets

For local development, `bash scripts/local-support install` enables a support-only user timer that polls every 30 seconds after each completed run using the existing private `.env`. Inspect it with `bash scripts/local-support status`; stop it with `bash scripts/local-support stop`. This uses the same durable delivery command without draining company transactional email queues. Apply migration 0065 first.

Apply migration `0065_public_support_tickets` before starting the updated API or email worker. Public text chat can classify an issue requiring team assistance, collect the visitor's follow-up email, and commit a ticket plus its pending notification before returning a `DSP-…` number. The public endpoint accepts random UUID `conversation_id` and `request_id`; preserve both on retries. There is one ticket per chat; New chat starts a separate issue. Ordinary questions do not create tickets. Voice directs visitors to text chat for this handoff.

The existing `python -m app.operations.email_worker` service now also drains support notifications through the platform `SMTP_*` account to the fixed address `contact@dispatra.com`. Configure those SMTP settings and supervise the worker alongside the API. No company mailbox is used for public support. Temporary failures retry up to five times; permanent failures are `FAILED`, and interrupted/uncertain SMTP acceptance is `UNKNOWN` and never automatically resent. Monitor worker errors and `Support email DSP-…: FAILED/UNKNOWN …` log entries; tickets remain saved. A receipt confirms persistence, not completed delivery or resolution.

Private operator recovery: inspect the ticket's delivery status with platform database context and check the receiving inbox before retrying an `UNKNOWN` delivery. Run `python -m app.support.worker --retry DSP-TICKET_NUMBER` using the restricted runtime environment to requeue a failed/uncertain notification and drain pending support mail. The stable Message-ID is preserved. The public API exposes no ticket-list or status endpoint; ticket rows contain the follow-up email and a concise issue summary, not the full conversation. Do not add credentials to issue summaries.

Vehicle registration requires a complete parking address. Address search supplies coordinates; manually entered addresses must resolve successfully before saving. Dispatch uses fresh accurate GPS or the vehicle parking point, never the driver residence. Older vehicles remain readable but need a parking address before planning without GPS. TMS vehicle maps optionally include parking.address, parking.city, parking.province and parking.postal_code; unmapped existing parking is preserved, while new vehicles without parking require review.
