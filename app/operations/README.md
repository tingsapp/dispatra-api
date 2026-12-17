# Operational API modules

`routes_*.py` (orders, driver, directory) and `reporting.py` are HTTP adapters. They authenticate, validate request schemas, and delegate to the application services below. Business rules do not belong in routes or client components.

| Module | Responsibility |
| --- | --- |
| `schemas.py`, `models.py` | Versioned request/response shapes and tenant-owned PostgreSQL rows |
| `common.py` | Tenant-scoped record access, optimistic versions, transactional idempotency and audit hooks |
| `directory.py`, `archive.py`, `seeding.py` | Company configuration, profiles/accounts, reversible retirement and demo pricing |
| `orders.py`, `pricing.py`, `quotes.py` | Booking, authoritative price snapshots, Quotes and immutable completed Order prices |
| `dispatch.py`, `routing.py`, `travel.py` | Hard checks, the shared `assign()` command, bounded route optimization and the travel provider boundary (ranking and AUTO live in `app/dispatch`) |
| `execution.py`, `issues.py`, `next_stop.py`, `live_dispatch.py`, `stop_reasons.py` | Driver duty, stops, evidence, completion, exceptions, the driver's next-stop choice and validated live insertion into executing Routes |
| `calendar.py`, `same_day.py`, `dispatch_mode.py` | Fixed 06:00–19:00 pickup/AUTO hours and off-day charges, Same-Day suggested times, AUTO eligibility in External TMS mode |
| `tomtom.py`, `openrouteservice.py`, `truck_profile.py`, `road_profiles.py`, `route_cache.py`, `route_cache_store.py` | Truck road providers (TomTom in production, ORS in development) and their private derived-route cache |
| `road_display.py`, `driver_route_path.py`, `route_approach.py`, `tracking.py`, `tracking_map.py` | Map geometry, Order tracking projection (milestones, ETA, live position) and the static tracking image |
| `queries.py`, `attention.py`, `alerts.py`, `monitor_day.py`, `reporting.py` | Tenant-scoped Orders/Monitor/Analytics projections, derived Needs Attention and its hidden warnings, and date-filtered exports |
| `outbox.py` | Internal tenant-scoped event leases, retry backoff and acknowledgement for workers |
| `mail.py`, `smtp_transport.py`, `email_worker.py` | Quote and Shipper order-update emails, TLS SMTP transport and a separate delivery worker |
| `identifiers.py`, `tms_pricing.py` | Company-scoped public references and the TMS pricing default |
| `app/events` (`publish.py`, `rules.py`, `feed.py`, `routes.py`) | Commit-time company events from `audit`, notification rules, gap-free client/consumer cursors, `/sync` and the notification inbox |

New integrations and automation must call these application commands with an authenticated, organization-scoped actor and stable idempotency key. They may request a preview or propose a command, but must not write operational tables directly. Each accepted mutation records audit and outbox events in the same database transaction. Workers claim events through `outbox.py` using a tenant context, commit the lease, perform the side effect with a stable event identity when the provider supports idempotency, then acknowledge or schedule retry. Gmail SMTP has no such provider guarantee, so this worker stops automatic resend when acceptance is uncertain. An event or claim is not proof of email delivery or agent completion. Verified completion retains the booked price and evidence. The email worker handles explicit Quote sends and Shipper order-update emails; it never sends financial documents. Other event consumers can be added without changing domain commands. Dispatch mode, email intake (`app/intake`) and TMS intake (`app/integrations`) are separate policies; each calls these commands without duplicating pricing, assignment or route rules.

Migrations are append-only in `migrations/versions`. Directory retirement uses `archived_at` so the editable Inactive status remains distinct from removal. Browser demo stores are never imported implicitly. Existing Rate Cards, booking snapshots, pricing revisions remain readable after profile or catalogue retirement.
