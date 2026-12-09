# Odoo modules for calmo.cloud

Odoo 18.0 modules that let an Odoo manage the hosting platform [calmo.cloud](https://calmo.cloud) (formerly hav.sh) through its REST API.

| Module | Depends on | Purpose |
|---|---|---|
| `calmo_base` | `mail` | Mirrors the projects, servers, Odoo services, provisioning templates and provisionings of a calmo.cloud team, matched by uuid. Starts, stops, restarts and backs up services, creates services, requests their deletion and orders servers from provisioning templates. |
| `calmo_crm` | `calmo_base`, `crm` | Links services to leads and opportunities. Imports the lead links of the legacy `hav_hav_sh` module while it is installed. |
| `calmo_subscription` | `calmo_base`, `sale_subscription` (Enterprise) | Links every server to the subscription line that pays for it and lists the mismatches. Prepares server orders for new subscriptions, or orders them automatically for products marked so by a manager; never stops or deletes anything by itself. |

They replace the earlier `hav_sh_base`, `hav_sh_crm` and `hav_sh_subscription` modules (removed; see the git history) and the `hav_hav_sh` module in `havmedia/hav-media`.

## How it works

- **The platform is the source of truth.** A scheduled action reads the whole inventory every 15 minutes. Records that disappear from the platform are archived (services are marked deleted).
- **Webhooks are only a hint.** Connect registers two webhooks on calmo.cloud by itself (see [Instant updates](#instant-updates-webhooks)). A valid webhook call triggers the synchronization early; its payload is never applied, so replayed or reordered deliveries cannot change data.
- **The forms show what running the hosting business needs.** Technical details are in developer mode (`?debug=1`): uuids and raw platform values, the SSH and component details of servers, and the account's connection (API URL, TLS verification, team slug, panel URL, authentication method), sign-in expiry dates, requested scopes and webhooks.
- **Nothing costs money without a person's decision.** Server orders are prepared as drafts and ordered by a manager with a confirmation, unless a manager marked the product "Order automatically" (see below): then the confirmation of the subscription is that decision. A server order whose outcome is unknown (timeout) is marked failed and cannot be ordered again from the same record.

## Setup

1. Install `calmo_base` (and `calmo_crm` / `calmo_subscription` as needed).
2. **Calmo Cloud → Configuration → Accounts → New**: name; save. The API URL (default `https://calmo.cloud`) is changed in developer mode.
3. **Connect to calmo.cloud** (see [Signing in with calmo.cloud](#signing-in-with-calmocloud)), or, in developer mode, choose **Authentication: API Token** and enter a token of the team. Only Settings administrators sign in, see and change the token, the API URL, the authentication, TLS verification, the webhooks, their secrets and the webhook URL.
4. **Synchronize Now** (Connect runs **Test Connection** by itself, which also registers the webhooks; with a token, click it first).
5. Set **Demo Server** and **Demo Odoo Version** on the account; they are used for demo services created without them.
6. Give users one of the groups below.

### Signing in with calmo.cloud

The recommended way, and the default for new accounts (**Authentication: Sign in with calmo.cloud**). Nobody copies a secret: calmo.cloud's OAuth device flow, the one its command line uses.

1. An administrator clicks **Connect to calmo.cloud** on the saved account. An account that uses an API token can do this too: it keeps working with its token until the code is approved, then switches to the sign-in and forgets the token (revoke it on calmo.cloud's **API Tokens** page afterwards). Odoo registers itself on calmo.cloud as an application named `Odoo <company>, <account> (<web.base.url host>)` (once per account) and shows a code such as `BCDF-GHJK`, valid 10 minutes.
2. **Open calmo.cloud** opens the approval page with the code filled in. An **owner or admin** of the team signs in (with two-factor authentication if they use it), checks that the code matches, picks the **team** (only teams whose plan includes the API, Agency or above, can be picked) and what Odoo may do, and clicks **Approve**.
3. Back in Odoo, **I Have Approved, Finish** fetches the tokens and runs **Test Connection**. Clicked too early, it says so and the dialog stays open; a denied or expired code is started again with **Start Again**. A **Finish** that Odoo runs a second time (after a concurrent update, or a double click) finds the sign-in the first run stored and completes it, although calmo.cloud gives the tokens for a code only once.

**Pick the account's team.** Once an account mirrors a team (it shows the team's name; the **Team UUID** is in developer mode), a sign-in approved for another team is refused before anything is stored: the synchronization would otherwise treat the whole inventory of the account as gone and archive it. The account keeps its previous sign-in, and the dialog names both teams; revoke the application under Connected applications of the wrong team and start again. To mirror another team, create another account. **Reconnect** on an account whose sign-in needs a reconnection keeps showing **Reconnection Needed** until a new sign-in is approved.

What to approve: calmo.cloud's approval page starts on exactly the permissions Odoo asks for (below) and lists them; the approver can narrow them, and gets a warning before granting more. Odoo shows what was actually granted as **Granted Scopes**, read from calmo.cloud's token answer, which also reports a later narrowing under **Edit access** at the next renewal. Odoo asks for, and needs, the following; leave out a feature's scope and only that feature fails (with calmo.cloud's 403 message). Limiting the application to projects, Odoo services or servers is optional, but a limit to projects or Odoo services stops Odoo from creating services and ordering servers, and a limit to servers stops it from ordering servers; records outside the limit are treated as gone (archived) by the synchronization. **Test Connection** works with any scope.

| Feature | Scope |
|---|---|
| Synchronization (read-only mirror) | `services:read`, `servers:read` |
| Create and delete services | `services:write` |
| Start, stop, restart | `services:operate` |
| Back up | `backups:create` |
| Order servers | `servers:write` |
| Instant updates (webhooks) | `webhooks:write`, with `services:read` and `servers:read` |

After **Test Connection** the account shows the **Granted Scopes** as calmo.cloud reports them for the token (`GET /api/team`), and in developer mode the requested scopes.

**Connected applications.** Each approved Odoo is listed under **Connected applications** on the team's **API Tokens** page on calmo.cloud, where an admin changes its access (effective at once, for the tokens in use too) or revokes it on its own. **Reconnect** reuses the same application.

**Lifetimes.** An access token is valid 1 hour; Odoo renews it with the refresh token when it has less than 5 minutes left. Each renewal gives a new refresh token valid **90 days** and revokes the old one, so the 15-minute synchronization keeps the sign-in alive indefinitely; an account left inactive for 90 days has to reconnect. The account shows **Access Token Expires** and **Sign-in Expires** to administrators in developer mode.

**Renewal is safe under concurrency and rollbacks.** Because calmo.cloud revokes the refresh token it is given, the renewal runs in a short transaction of its own that locks the sign-in, renews, stores the new tokens and commits at once, whatever happens to the transaction that needed the token. A worker that waited for the lock uses the tokens the other one stored. A transaction of the sign-in waits for the lock 60 seconds at most and then fails with "try again", so a script that changes the sign-in and uses it in one transaction cannot block a worker forever; changing the API URL forgets the sign-in through such a transaction too. The tokens live in a record of their own (`calmo.account.oauth`, administrators only) rather than on the account row, so a transaction that started before a renewal can still write its account (last synchronization, team) under PostgreSQL's repeatable read. An API call answered `401` (the token was rotated by another worker or revoked) gets one renewal and is sent once more.

**When the sign-in stops working** (application revoked on calmo.cloud, refresh token unused for 90 days or lost): the renewal answers `invalid_grant`, or a freshly issued token is refused (unless another worker renewed it meanwhile: that call fails with "try again" and the sign-in stays). The account then shows **Reconnection Needed** with a banner, the administrators get one notification on the account, every call fails with "click Reconnect", and the synchronization records that as its last error until an administrator clicks **Reconnect**. A renewal that fails otherwise (calmo.cloud unreachable, rate limit) changes nothing and is tried again with the next call. If calmo.cloud renewed but its answer was lost, the old refresh token is revoked all the same and a reconnection is needed.

**Disconnect** deletes the webhooks Odoo registered on calmo.cloud (see [Instant updates](#instant-updates-webhooks)), then forgets the tokens in Odoo. calmo.cloud offers no endpoint to revoke an application, so revoke it under Connected applications as well (the notification links to the API Tokens page when the panel URL is set). Changing the API URL also forgets the sign-in.

### API token (alternative)

**Authentication: API Token** uses a token created on calmo.cloud's **API Tokens** page, for setups that prefer one, e.g. a personal access token. It is chosen in developer mode; an account that uses a token shows its method, and the token to administrators, without it. Accounts that existed before the sign-in was added keep this method on upgrade. The token needs the REST surface, the scopes in the table above, and the team's plan must include API access. Tokens created before December 2026 (legacy, Sanctum) are deprecated by calmo.cloud: they keep working until revoked or expired, but replace them with a new token or, better, sign in.

### Links to calmo.cloud

Templates, servers, services and projects have an **Open on calmo.cloud** button, and the product form has one next to its provisioning template. It opens the record's list in the calmo.cloud admin panel, searched by the record's name, in a new tab: the panel addresses records by a numeric id that the API does not expose.

The links use the account's **calmo.cloud Panel URL**, e.g. `https://calmo.cloud/admin/<team-slug>`. calmo.cloud returns it with the team's `slug` in `GET /api/team`, built by the panel itself; **Test Connection** and every synchronization read it and store it (an `https://` address only), replacing a value entered by hand. They are display values: the team is recognized by its uuid, and the values of another team's token are not taken over. A platform that does not return `panel_url` yet leaves the stored value; an empty one is then filled in from the platform hostnames, which contain the slug (`<service>.<server>.<team-slug>.<zone>`, e.g. `hav-portal.hav-portal.hav-media.hav.sh`): Odoo takes the slug that follows the server's slug in the hostnames of the team's own services. Managers may change it in developer mode (it must start with `https://`). Without it the buttons are hidden.

A link has the form `<panel URL>/<resource>?search=<name>`, with the resources `provisioning-templates`, `servers`, `service-odoos` and `projects` (Filament 5 list pages, whose search is bound to the `search` query parameter).

### Instant updates (webhooks)

Without webhooks, a change on calmo.cloud reaches Odoo with the synchronization every 15 minutes. With them, every change of a server or an Odoo service triggers the synchronization at once.

**Connect registers the webhooks itself.** After a successful **Connect** or **Test Connection**, Odoo registers two webhooks on calmo.cloud (`POST /api/webhooks`), one for the source `ServiceOdoo` and one for `Server`, named `Odoo <host>`, with the events `created`, `updated` and `deleted` (a restore announces an update too) and the data option `summary` (the record's id and timestamps: Odoo never applies the payload). calmo.cloud generates each webhook's secret (`whsec_…`) and returns it once; Odoo keeps it in `calmo.account.webhook`, which only administrators can read. It does so when:

- the access includes **Manage webhooks** (`webhooks:write`), which Odoo requests; creating a webhook also needs the read scope of its source (`services:read`, `servers:read`). An access approved before Odoo asked for it lacks it: **Reconnect** and approve it;
- the access is not limited to projects, Odoo services or servers: calmo.cloud refuses webhooks to such an access, since a webhook hears about the whole team;
- this Odoo's address (`web.base.url`) is a public `https://` address on port 443, 8443 or 1024–65535: calmo.cloud sends to nothing else, and checks the URL on every delivery.

Registering is idempotent. A registered webhook that still exists is kept, and moved to the current URL when that changed; one deleted in the panel is registered again. A webhook of the team with the same URL and source (set up by hand, or registered by a transaction that was rolled back) is taken over: its secret is unknown, so it is rotated with a grace period of 24 hours, during which calmo.cloud also signs with the old secret for whoever still checks it, while Odoo checks the new one at once. A webhook with another URL is never taken over. Two registrations of an account at once cannot create webhooks twice: the account is locked, and a registration that started before another one committed is run again by Odoo and finds its webhooks.

**Webhooks are optional.** A missing scope, a limited access, a private address or a refusal of calmo.cloud never stops Connect or the synchronization: the account shows the reason under **Instant Updates** ("Instant updates are off: …"), and Test Connection shows a failed registration in its notification.

**Status, test, removal.** Managers see **Instant Updates** on the account: **On**, **Partly On** (one of the two failed, the reason is shown), **Set Up by Hand** (webhooks created in the panel, see below) or **Off**, and the result of the last test. Administrators also have **Register Webhooks**, **Send Test Event** (`POST /api/webhooks/{uuid}/ping`; calmo.cloud sends a test event while Odoo waits, so this Odoo needs a second worker free to receive it; at most 5 a minute per webhook) and **Unregister**. In developer mode administrators see the registered webhooks (uuid, URL, last test). Odoo deletes its webhooks on calmo.cloud on **Unregister** and **Disconnect**, when the API URL changes (on the platform at the old address) and when the account is archived or deleted. Only a user who may make the change is let through to calmo.cloud, and the webhooks are deleted there only once the change is made in Odoo: an archiving, change of the API URL or deletion that fails (e.g. deleting an account that still has synchronized records) deletes nothing. That is best effort: a webhook that could not be deleted is named on the account (delete it in the panel under **Developer → Webhooks**), or, when the account was deleted, in a notification to the user who deleted it and in the server log; the action goes on. **New Webhook URL** moves the registered webhooks to the new URL (`PATCH`), rather than deleting and creating them.

**Verification.** `/calmo/webhook/<key>` accepts a delivery when its Standard Webhooks headers verify against the secret of one of the account's registered webhooks: `webhook-signature` lists `v1,<base64 HMAC-SHA256 of "{webhook-id}.{webhook-timestamp}.{raw body}">` entries (two during a rotation's grace period, any may match, compared in constant time), the key is the base64-decoded part after `whsec_`, and `webhook-timestamp` must be within 5 minutes. A missing or malformed header, a stale timestamp or a changed body is refused with 403; an unknown key or an archived account gets 404, a body over 1 MB 413. Event ids are not remembered: a replay within the 5 minutes can at most trigger one more synchronization, and the payload is never applied.

**Set up by hand (fallback).** Webhooks created in the panel (**Developer → Webhooks**), e.g. for an Odoo whose access may not manage webhooks, still work: URL the account's **Webhook URL** (`<web.base.url>/calmo/webhook/<key>`), sources Server and Odoo service, events created, updated and deleted, and their secret entered as the account's **Webhook Secret** (developer mode, administrators). Those deliveries are verified with the legacy `Signature` header, the hex HMAC-SHA256 of the raw body keyed with the secret as it is (`whsec_` included), as before. "New Webhook URL" replaces the key; such webhooks must then be changed in the panel.

The webhooks need no hardening for the sign-in: their URL key and signature only decide whether a synchronization is triggered early, their payload is never applied, and the synchronization reads the platform with the account's own credentials, so a forged or replayed call can at most cause an extra synchronization.

### Scheduled actions

| Name | Interval | What |
|---|---|---|
| Calmo: sync inventory | 15 min | Synchronizes all active accounts with a token or a connected sign-in, which also keeps the sign-in alive. A failing account records `last_sync_error`, an account whose sign-in needs a reconnection says so there; the others continue. |
| Calmo: poll provisionings | 2 min | Follows server orders in progress. |
| Calmo: order queued servers | 5 min, and triggered when a draft is queued | Orders the drafts marked **Order Automatically** (see below). |

### Access rights (category "Calmo Cloud")

| Group | Can |
|---|---|
| User | Read the inventory. |
| Operator | Start, stop, restart, back up, refresh, synchronize; create demo and test services; edit customer links; suggest subscriptions. |
| Manager | Create live services, delete services (by typing the name), order and cancel server orders, configure accounts and their panel URL, mark products "Order automatically", import legacy links. Sees whether an account is connected, since when and with which scopes, and whether its instant updates are on, but no secret. |

Settings administrators are managers; only they connect, reconnect and disconnect accounts and register, test and unregister webhooks. Portal and public users have no access. Multi-company record rules apply to every model.

### Copies of the database

`calmo_base` ships `data/neutralize.sql`: a neutralized copy has its accounts deactivated and token, secret and webhook key removed, the uuids and secrets of the webhooks the production registered blanked, its sign-ins disconnected with their tokens and client id removed, and the sign-ins being approved (device codes) deleted, so it can never act on the production platform, delete, move or rotate the production's webhooks, nor change the production's connected application.

A copy that someone connects gets a new webhook URL and registers webhooks of its own (it never takes over the production's, whose URL differs). Those stay on calmo.cloud after the copy is deleted, unless they were removed first: **Disconnect** (or **Unregister**, or archiving the account) removes them; otherwise delete them in the panel under **Developer → Webhooks**. calmo.cloud allows 50 webhooks per team.

## Ordering servers automatically

By default, confirming a new subscription whose product has a provisioning template only **prepares** a draft server order and gives the salesperson a "Confirm server order" to-do; a manager then clicks **Order Server**.

A product can instead be marked **Order automatically** (product form, Hosting section, visible once a provisioning template is set). Only Calmo Cloud managers may turn it on or change the template of such a product: it lets every salesperson who confirms a subscription order a **paid server without a second click**. Clearing the template clears the option. Turning the option off also stops the orders that are queued but not placed yet: each is left to a person (see below).

For such a product, confirming a new subscription (not a renewal or an upsell; one server order per line, as before):

1. prepares the draft as usual, marked **Order Automatically** (`calmo.provisioning.auto_order`), with no "Confirm server order" to-do, and triggers the scheduled action **Calmo: order queued servers**. If the account of the template is archived or not connected (no API token, or no working sign-in), the draft is prepared for a manual order instead, with the to-do. A line selling more than one server gets one server order and an "Order the remaining servers" to-do, as for manual orders;
2. the scheduled action orders each queued draft after the confirmation is committed: it locks the draft (a draft being ordered elsewhere is skipped), checks that it is still a queued draft, that its subscription still runs and that its line has no server yet, and places the order exactly like **Order Server**. Before sending the order it records the sending (`ordered_at`, `ordered_by` = the user who confirmed the subscription) and commits; it then sends the order and records the answer in a second transaction. A draft found with that record but without answer was sent by a run that was killed (time limit, restart): it is failed with "may have gone through", never sent again, and cannot be ordered or cancelled by hand;
3. from there everything is as for a manual order: the polling follows the order, and when it completes the server is linked to the subscription line and the customer to the project.

Outcomes:

| What happens | Result |
|---|---|
| The platform accepted the order | The draft becomes running, with the note "Ordered automatically." |
| No answer, or a server error (timeout, 5xx except 503) | Failed with "may have gone through, check the platform"; never ordered again. |
| The platform refused (plan limit 403, validation 422, …) or the draft is invalid (customer name, project, deleted template) | Failed with the message. |
| The request did not reach the platform (no connection, 503, 429) | Stays queued with the error in `last_error`; tried again at the next run, and the other drafts of the account wait for the next run too. An hour after the draft was queued it is left to a person. |
| The account was archived or lost its token or sign-in, or the product's option was turned off, after the draft was queued | Left to a person; nothing sent. |
| The subscription was cancelled or closed (or renewed without the line) before the run, or the line got a server meanwhile | Draft cancelled, with a note on the draft and on the subscription; nothing sent. |

A failed order schedules a "Server order failed" activity for the salesperson on the subscription. A draft left to a person stays a draft without **Order Automatically**, with the reason in `last_error` and a "Server not ordered automatically" activity on the subscription; a manager orders or cancels it. A failed or cancelled order does not block the line: a new server order can be prepared by hand.

## Creating demo systems from an automation rule

The modules ship no demo-creation code. A database automation rule that executes Python code can create a demo service for a lead like this (`new_lead` is the lead, `unique_apps` a list of Odoo module names):

```python
account = env['calmo.account'].sudo()._default_account()
if account:
    allowed = 'abcdefghijklmnopqrstuvwxyz0123456789_'
    modules = [name for name in unique_apps if name and all(char in allowed for char in name)]
    service = env['calmo.service'].sudo().create({
        'account_id': account.id,
        'name': new_lead.partner_name or new_lead.contact_name or new_lead.name,
        'type': 'demo',
        'lead_id': new_lead.id,
        'initial_modules': ','.join(modules),
    })
    try:
        if not service.action_create_on_platform():
            log("Calmo Cloud: demo for lead %s not created: %s" % (new_lead.id, service.last_error), level='warning')
    except Exception as error:
        log("Calmo Cloud: demo for lead %s not created: %s" % (new_lead.id, error), level='error')
else:
    log("Calmo Cloud: no active account, no demo created for lead %s" % new_lead.id, level='warning')
```

`lead_id` needs `calmo_crm`. Run as superuser, a platform failure is recorded on the service (`last_error` and a chatter note, state stays draft) and the call returns `False` instead of raising.

## Tests

Every module has `TransactionCase` tests with all HTTP mocked at `CalmoClient._request` and `CalmoOAuthClient._request`. The renewal's own transaction is a `TestCursor` there (the registry's test mode, as in Odoo's own tests), whose commit only releases a savepoint. `calmo_base/tests/test_oauth_transactions.py` checks the rollback and concurrency safety with real transactions and two threads instead, and `test_webhook_transactions.py` two registrations of webhooks at once: they commit a test account and delete it afterwards. `calmo_subscription` needs Odoo Enterprise.

```
odoo-bin -d <db> -i calmo_base,calmo_crm,calmo_subscription --test-enable --test-tags /calmo_base,/calmo_crm,/calmo_subscription --stop-after-init
```
