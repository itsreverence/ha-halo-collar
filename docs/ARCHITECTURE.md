# Architecture

## Purpose

`ha-halo-collar` is a telemetry-first Home Assistant custom integration for Halo Collar cloud data, with narrowly scoped physical controls that are disabled by default. It is built on Halo's unofficial mobile/cloud API and is not affiliated with or supported by the vendor.

## Runtime shape

```text
Home Assistant config entry (email, tokens, expiry, OAuth client settings; no password)
  -> HaloApiClient
     -> OAuth password grant on first login (auth.halocollar.com/connect/token)
     -> serialize access-token refresh within each client
     -> synchronously submit validated token rotations to the config entry before continuing
     -> required GET /pet/my, /collar/my, /subscription/my
     -> optional GET /walk/my?page=1&pageSize=30, then /system/server-date-time
     -> 30s request timeout; GET retries selected transient statuses and request failures
  -> DataUpdateCoordinator polls every 300 seconds (60-3600s via options flow)
     -> raises ConfigEntryAuthFailed to trigger reauth when credentials fail
  -> platforms expose telemetry entities plus disabled-by-default controls
     -> fence mode: one PUT /pet/{id}/instant-mode with {modePatch: {fencesOn: bool}}
     -> Find collar: one bodyless PUT /collar/{id}/find; requests sound and light
     -> Recall whistle: one GET /configuration, then one POST /pet/{id}/run-instant-correction
        whose correctionType is always "returnwhistle"
     -> Recall registration: one POST /account/mobile-data, only from the confirmed options flow
     -> all physical commands serialized per config entry across option-triggered reloads
     -> redirects disabled; no write replay after an ambiguous HTTP/network result, including 401
     -> fresh preflight and dispatch-boundary revalidation for exact identity, options, and telemetry
     -> fence writes reconcile reported state; Find collar and Recall have no durable confirmation state and retain a cooldown after every dispatch
```

## Platforms

- `sensor`: battery, battery status, remaining battery lifetime, connection type, Wi-Fi and cellular status and signal, GPS accuracy, location status, safety status, firmware, telemetry timestamps, activity metrics, current fence, fence configuration, average connectivity, active-walk metrics, recent-walk metrics, and an account-level subscription summary.
- `binary_sensor`: connectivity (staleness threshold configurable via options), fence breach, fence mode, fence synchronization, GPS calibration required, compass calibration required, active walk/paused state, diagnostic-reporting reliability, a fail-closed hardware issue summary with bounded allowlisted labels, and firmware update availability.
- `device_tracker`: provider GPS coordinates with an indoor Home state override. When `gpsAccuracyStatus` is `indoors` and `currentAdapter` is `wifi`, the tracker forces Home zone membership through `in_zones`, or `location_name` on older Home Assistant versions. These indicators do not verify the SSID or physical home location. Latitude and longitude remain the provider coordinates.
- `event`: fence breach event entity for automation triggers.
- `button`: fail-safe idempotent fence enable after the fence-control opt-in; separately opted-in Find collar physical sound-and-light command after fresh identity/telemetry/entitlement checks and subject to a post-dispatch cooldown; separately opted-in Recall whistle per dog, placed on the dog's collar device.
- `switch`: full fence mode including disable, available only after the separate high-risk opt-in.
- `diagnostics`: redacted config-entry diagnostics (tokens, serials, coordinates, names removed).

Opted-in actions also add enum status sensors in the diagnostic category. A pure classifier derives advisory reasons from cached state, current options, the shared freshness cap, and the existing cooldown map. Status sensors remain available through cloud and mapping failures. Their values never authorize dispatch or confirm physical execution. The Recall whistle status uses `classify_recall`, the same function its press runs on fresh state, so the advice and the gate cannot drift apart.

The Find status sensor owns one local expiry timer, independently of the button. An entry-and-collar-scoped dispatcher notification reaches the current sensor when an older button transaction finishes after a reload. Timer expiry and status evaluation make no Halo requests. Report-age changes appear on the next state update rather than through a dedicated expiry timer.

### Recent-walk history

The integration requests `/walk/my?page=1&pageSize=30` and retains at most thirty returned records, the Halo app's own page size. One request per poll reduces crowding on multi-dog accounts without paging. An unordered response, or 30 walks from one dog, can still leave another dog's latest walk out. It selects the newest matching completed walk by valid `endedAt`, then exposes end time, duration, distance, and locally derived average speed. The request has no completed-only filter and the integration does not guarantee provider ordering.

History is optional enrichment, not live tracking. Unknown can mean no valid matching record in that window or an optional history timeout or error. It does not prove that no historical walk exists. Recent-walk entities never expose route, location, user, walk-ID, feedback, or correction fields. The sanitized records also keep the scalar `feedbacksCount`, which no entity uses yet. Diagnostics include only each dog's duration, distance, and feedback count per record, without IDs, timestamps, or routes, so these fields can be checked against live data. A `walk_history_status` of `ok`, `unavailable`, or `unexpected_response` separates an empty history from a failed or unrecognized request. This is not anonymized: matching durations and distances can link records to the active-walk snapshot elsewhere in diagnostics, so treat it as household history.

### Last reported activity

The sensor reads only `pet.telemetry.activityType` through the existing exact pet relationship. Known integer codes map to stable translated enum states. Missing, malformed, zero, and unknown codes produce unknown. Booleans, floats, and strings are rejected. The sensor reports unknown whenever the Connectivity rule finds the collar report older than the configured report age limit, and recovers on the next fresh report. A failed required refresh makes telemetry unavailable. No extra requests or timers are added.

The code map comes from the Halo app. A live cloud response confirmed the field path and its integer type. The meaning of each code has not been checked against observed behavior.

## Authentication

The config flow first asks how the user signs in. The password path collects the user's Halo email and password and exchanges them for OAuth tokens via the password grant. The bundled `client_id`/`client_secret` are static, app-level credentials extracted from the official Halo app (shared by all installs, not user data); users can override them in the advanced fields during password setup or with Reconfigure. The entry saves only values that differ from the bundled ones, so an entry without overrides uses the bundled values of the installed version. Reauthentication uses the saved OAuth settings and exposes only email and password. Options cannot change OAuth settings. See [account recovery](../SUPPORT.md#recover-authentication) for existing-entry precautions.

### Browser sign-in (experimental)

Accounts without a password, such as Sign in with Apple accounts, use the authorization-code grant with PKCE (S256) from `oidc.py`. Halo registers only `haloapp://callback` as a redirect URI for the bundled mobile client, so the user pastes that callback address into the config flow.

1. The flow creates one sign-in page with a new `state`, `nonce`, and PKCE verifier. They live only on the flow object, never in the entry or logs.
2. The pasted address must be exactly `haloapp://callback` with a query, no fragment, no repeated parameters, and the page's `state`. A provider `error` is reported without its text.
3. The flow drops the sign-in page before it redeems the code, so each page is redeemed at most once. Any later failure shows a new page.
4. The client reads `/.well-known/openid-configuration`, requires `issuer` to equal the auth base, and fetches `jwks_uri` only from that same HTTPS origin. Neither request follows redirects, and each document is capped at 64 KiB.
5. PyJWT verifies the RS256 signature with the one key whose `kid` matches. The token must carry `iss`, `sub`, `aud`, `exp`, `iat`, and the page's `nonce`. `azp` must equal the client ID when present or when there are several audiences.
6. The unique ID is `oidc:` plus the SHA-256 of issuer, client ID, and subject. A verified email that matches a password entry aborts as already configured.

The entry stores `auth_method: sso_pkce`, the issuer, the subject, and the tokens, plus the email only when the ID token marks it verified. Token refresh and persistence are the same as for password entries. Reauthentication repeats the sign-in, requires the same issuer, subject, and unique ID, and rechecks the live entry before it saves tokens. Reconfigure is unavailable for these entries and aborts before any Halo request. Diagnostics redact the subject.

### Token persistence

Refreshed tokens and expiry-only renewals are written back to the config entry so they survive restarts. OAuth and API reads disable redirects. Successful token payloads are validated completely before the access token, refresh token, or expiry is changed, so malformed responses cannot partially rotate credentials. When the API reports an authentication failure, the coordinator raises `ConfigEntryAuthFailed`, which starts Home Assistant's reauth flow.

The client submits each validated rotation to Home Assistant's config-entry storage mechanism before another await. Later polling failures, cancellation, and command vetoes therefore do not discard that update. This schedules storage through Home Assistant; it does not guarantee a disk flush. The historical `expires_at` field stores the refresh deadline, already 60 seconds before provider expiry. The refresh check compares that deadline directly. OAuth 429 responses are temporary failures, classified before reading their bodies, and are not retried.

Each setup client has a private token writer seeded from its starting access token, refresh token, and expiry. Before saving a rotation, the writer synchronously checks that the same entry is still registered and its saved credential triple matches the writer's last saved triple. A mismatch permanently retires that writer. Successful unload and incomplete or cancelled setup also retire it. A failed unload alone retains persistence authority. Already committed rotations survive setup failure and cancellation.

If reauth returns an identical credential triple, a rotation arriving before successful unload may still be saved. Replacement setup then starts from that saved triple. After retirement, the old callback cannot save. After reauth changes the credentials and unload fails, the retained old runtime cannot overwrite the accepted credentials. Home Assistant still owns recovery from that failed unload. These checks make no claim about provider token validity.

The repository must not contain real user access/refresh tokens, account credentials, serial-specific payloads, or real location data.

### Same-account reauthentication

1. Normalize the saved email by trimming whitespace and lowercasing. Any stored unique ID must agree. Legacy entries without a unique ID use the saved email without backfilling the ID.
2. Abort before login if saved identity is missing or conflicting. Reject a different submitted account with an email field error before constructing a client.
3. Resolve the live entry at submission, then recheck saved identity and effective OAuth settings after login.
4. Merge validated credential fields into current entry data, preserving unrelated concurrent data and options. Replace the saved OAuth fields with only the values that differ from the bundled ones. Runtime token persistence separately checks saved credential lineage and client lifetime.

Reconfigure runs the same steps with the same abort rules. It also reads OAuth client settings from its form and signs in with them, so Halo checks them before they are saved.

Successful reauth updates the entry, requests a reload, and returns its successful
abort before reload dispatch. It uses public APIs available in Home Assistant
2024.12, including when credentials are unchanged or no runtime exists. It does
not use the deprecated flow helper that combines an update listener with reload.

### Reload ownership

Reauth, control-option changes, and new-collar discovery share one transient
reload owner per entry. Queued requests coalesce. Setup absorbs outstanding
requests immediately before its credential snapshot. Requests after that snapshot
can require another pass. There is at most one pending intent, not a fixed limit
on passes when requests continue. The worker belongs to Home Assistant so unloading
the entry cannot cancel its own reload. The owner cancels scheduled setup retries and
checks that the same entry is registered before accepting work and before dispatch.

Token renewals, polling intervals, and staleness options continue to apply in
place. Each runtime requests an inventory reload only once, including after a
failed unload. Failed unload retains the runtime, token writer, control lock, and
cooldowns. The reload owner clears its transient bookkeeping on exit, but does
not make Home Assistant's nonrecoverable `FAILED_UNLOAD` state recoverable.

## Control transactions

The default installation is telemetry-only. Fence controls and Find collar require separate explicit option tiers. Entity availability alone never authorizes a command.

1. Acquire the domain-level config-entry transaction lock, which survives option-triggered reloads.
2. Force a non-debounced cloud refresh, and require that it fetched a new snapshot on the entry's live runtime. A press that waited on the lock across a reload holds the replaced runtime, whose coordinator Home Assistant shut down; its refresh returns without fetching and keeps the old snapshot and success flag, so the press refuses. Validate current options, required entitlement, snapshot-wide one-to-one pet/collar mapping, and telemetry. Controls use the shorter of **Collar report age limit** and 900 seconds.
3. After any token refresh and immediately before transport dispatch, recheck that the runtime is still live, then revalidate options, telemetry freshness, command-specific safety state, and the exact pet/collar IDs captured by preflight. Concurrent token refreshes are serialized and double-checked.
4. Dispatch at most one request with redirects disabled. Never replay an ambiguous HTTP or network outcome, including 401.
5. Retain the lock through read-only post-dispatch reconciliation. Cancellation before the synchronous dispatch boundary cancels the inner task and sends nothing. Cancellation after dispatch waits for reconciliation before propagating.

Fence changes require fresh synchronized reported-state confirmation from a refresh that fetched after dispatch. Fence-off additionally requires both fence-control opt-ins and rejects active or unknown walks.

Find collar requests the physical find sound and light command. It is not the trained Recall whistle; that is the separate Recall tier. It may confuse a pet wearing the collar. It requires its own opt-in, enabled `findcollar` entitlement, fresh exact mapping, and no active or unknown walk. A reload-stable per-collar **60-second cooldown** starts immediately before every attempted dispatch, including failed or ambiguous outcomes. The endpoint exposes no durable sound/light confirmation state. An unambiguous provider success means command acceptance, not verified physical execution. A 404 or ambiguous result remains an error and is never retried.

Each write (PUT or POST) owns a fresh session and connector that refuses a second connection lease. This blocks aiohttp's disconnected-request replay path on the dependency versions covered by the socket tests. Write sessions preserve Home Assistant's verified TLS context, default headers, and `trust_env` policy, but use the system threaded resolver instead of Home Assistant's shared DNS cache and connection pool. Resource preparation precedes the dispatch callback; all write resources close with the request. The shared telemetry session is unchanged.

### Recall whistle

The Recall whistle plays a dog's trained Recall sound through Halo's instant-correction endpoint. That endpoint also delivers warnings and static, so the type is fixed in structure. `api.py` holds `"returnwhistle"` as one private constant, `HaloRecallCommand` has no type field, and no option, argument, or service field can choose another type. Tests pin the exact four-key body, and a control mutant proves the explorer catches any other value.

One `RecallOwner` per config entry, kept across reloads like the control lock, owns all Recall state:

- **Registration.** Halo accepts the command only from a registered mobile device. The options flow shows a separate confirmation step; only that step calls `async_register`. It saves an intent marker, sends one `POST /account/mobile-data` describing Home Assistant (platform and idiom `unknown`, no phone model), and saves the returned `mobileId`. A failure known to precede dispatch clears the marker. An ambiguous outcome, a lost result, or a marker found after a restart leaves registration needing recovery, and no further request is ever sent for that entry. Halo has no route to remove a registration.
- **Command numbers.** Halo keys its sequence by mobile ID and collar serial and rejects reused or lower numbers. The owner saves `next = n + 1` for the target serial before sending `n`, so a number is never sent twice, even after an ambiguous result. A skipped number is harmless. An `OldCommandNumber` reply raises the saved floor to Halo's number plus one and is not retried.
- **Storage.** One versioned private file per entry under Home Assistant's storage directory, written atomically in the executor with write errors propagated. It is bound to a hash of the account email. An unreadable, foreign, or malformed file, including one that holds anything but a JSON object, fails closed and never becomes a fresh registration. Only a missing file means nothing was saved. Removing the entry deletes it under the control lock.
- **Cooldown.** A per-serial 60-second monotonic cooldown starts at the dispatch boundary for every attempted send. Loading an existing registration after a restart starts a 60-second hold for every collar, because a dispatch just before the restart left no cooldown in memory.

A press, under the shared control lock, checks the opt-in, the registration, and that the entry's runtime is still live, reads `correction.runPositiveCorrectionExpiration` from `GET /configuration` (a .NET TimeSpan or seconds; missing or malformed refuses), forces a refresh that must fetch a new snapshot on the entry's live runtime, and classifies the fresh snapshot. It requires the exact pet, its collar, and a unique serial that all name each other; a fresh report; an explicitly inactive walk in both payloads; firmware feature `CorrectionMethodsWithIdAndExpiration`; an unexhausted counter; and no cooldown. The expiry is the server time from that refresh plus the shorter of Halo's window and 30 seconds, floored to the second. The press then saves the spent number and, immediately before the one POST, rechecks that the runtime is still live, reclassifies the current snapshot, requires the same pet, collar, and serial, requires at least two seconds of remaining lifetime measured from when the server-time request started, and commits the cooldown. Only a well-formed 2xx `Success` returns normally; `OldCommandNumber`, `CommandExpired`, and every ambiguous outcome raise. Cancellation after dispatch waits for the reply and any resync save.

The button stays available whenever it is loaded. Home Assistant skips unavailable entities in a `button.press` call without an error, so a gated button would make an automation's whistle vanish silently. Every refusal raises a `HomeAssistantError` with its reason instead. The status sensor is the readiness preview. Both are keyed by pet ID, so an automation keeps targeting the same dog after a collar swap. Each dog that wears a collar exactly gets both, on that collar's device. When a refresh shows a dog wearing a different collar, or none, the entry reloads once, so the entities move to the device of the collar the dog now wears and a device target presses the dog wearing that collar. A dog that already has a Recall button keeps both through a reload while Halo reports no collar for it; they then sit on no device and a press raises the mapping reason. A dog that never wore a collar gets neither, so no automation can target it. While the entry itself is not loaded, for example during setup retry, no entity exists and Home Assistant skips a press without an error; the integration cannot change that.

Do not add other correction types, fence geometry writes, other collar wake/control actions, bind/unbind, other account mutation, or proprietary BLE walk-start behavior without a separate explicit review.

## Error handling

`HaloAuthError`, a subclass of `HaloApiError`, means credentials or tokens were rejected and triggers reauthentication. Transient failures, including token-endpoint 5xx, raise `HaloApiError` and become temporary `UpdateFailed` errors without prompting for credentials.

Each GET retry loop allows two retries after the first attempt, with 1- and 3-second backoffs. It retries HTTP 429, 500, 502, 503, and 504, timeouts, `aiohttp.ClientError`, and invalid JSON (`ValueError`). Optional-read budgets can end the loop earlier. Raised and logged errors retain status and operation context but omit provider response bodies and resource-bearing write paths so account data and pet/collar IDs are not echoed into Home Assistant logs.

Required pets, collars, and subscription responses are fetched and validated before
optional reads. Walk history is read before server time, so a slow walk-history read
does not shorten a Recall command's lifetime, which is measured from the start of the
server-time request. Server time has a five-second total budget, including token
refresh, GET retries, and response-body reads. A timeout or any non-authentication
`HaloApiError`, including permanent HTTP errors and malformed JSON, leaves
`server_time` as `None` and keeps the walk history already read. Successful strings
are retained; other successful payload types also become `None`. Authentication
failures, external cancellation, and unexpected programming errors propagate.
Cancellation during a response-body read releases the response. Walk history has its
own five-second optional budget. Downloading diagnostics reads the cached
coordinator snapshot and makes no network request.

Coordinator failures mark telemetry and controls unavailable until a successful
refresh. The provider boundary rejects pet/collar lists with missing, non-string,
or duplicate IDs before platforms construct entities. Selected optional mapping
envelopes are copied and normalized to empty mappings when malformed. These are
pet `collarInfo`, `metrics`, and `telemetry`; collar `diagnostics`, `firmware`,
`issues`, and `telemetry`; and collar `petInfo` with its `lastLocation`, `location`,
and `telemetry` mappings. This prevents mapping-access errors at those boundaries.
The resulting value depends on the extractor's existing fallback semantics;
an empty mapping does not universally mean unknown telemetry. Newly discovered collars trigger one
config-entry reload so every platform creates the new entity set. Removed collars
remain in the entity registry but become unavailable; restoring them reuses the
same entity IDs.

## Privacy boundary

Config-entry diagnostics recursively redact generic provider IDs, names,
serials, hardware UUIDs, reporting-collar and current-fence IDs, signed pet icon and report URLs, coordinates, credentials, and account fields. Redaction also matches the words in a key, so a new field such as `ownerEmail`, `nextFenceId`, or `homeCoordinates` is redacted without a list update. The public app-level OAuth `client_id` stays readable. Diagnostics report only the Recall registration state name; the mobile ID, collar serials, and command numbers stay in the private Recall file. Stable collar IDs and
the local display name remain in Home Assistant's private device/entity
registries because they provide durable identity and usable household labels;
those local registries and backups must be protected as household data and are
not release/support artifacts.

## Telemetry semantics

GPS and compass calibration flags report on or off only for actual provider booleans. Missing, null, and other values report unknown.

Connectivity evaluates the report timestamp when Home Assistant reads or publishes state. Old, missing, invalid, or excessively future-dated timestamps report off. There is no dedicated expiry timer, and a successful poll can leave old report data available. Missing optional values can be unknown without failing the refresh.

Activity values are provider daily/current-period readings. Location, current-fence, and active-walk state are cloud-polled supplemental telemetry, not real-time containment proof. Present-tense values (reported activity, safety status, current fence, active walk, walk paused, active-walk duration and distance, and fence breach) report unknown whenever the Connectivity rule finds the collar report older than the configured report age limit. Other readings keep their last values. The next-telemetry sensor is a timestamp calculated from the last report and provider interval; it is not a local countdown. Recent-walk average speed is calculated locally from the already-sanitized distance and duration and causes no additional Halo request. Hardware issue details are emitted only when diagnostics reporting is explicitly reliable and every allowlisted status is structurally valid; otherwise the entity is unknown.
