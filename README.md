# Lidl Connect automatic 1 GB refill

[Official service](https://lidl-connect-autorefill.de) · [Source code](https://github.com/ava-sig/lidl-connect-autorefill)

[English](#english) · [Deutsch](#deutsch)

<a id="english"></a>

## English

An unofficial, lightweight Docker service for the German Lidl Connect
**Unlimited on Demand L** tariff. It monitors the refillable data bucket and
automatically requests another included 1 GB refill before the current bucket
runs out.

This project does not bypass Lidl's eligibility rules or grant additional
services. It automates the same refill action already available to an eligible
customer through the Lidl Connect account interface.

> [!IMPORTANT]
> This is an independent community project. It is not affiliated with,
> sponsored by, or supported by Lidl, Lidl Connect, or Vodafone.

## Who can use it

You need all of the following:

- An active German Lidl Connect **Unlimited on Demand L** tariff with its
  initial 100 GB allowance and included, repeatable 1 GB refills.
- A Lidl Connect account for the SIM. Lidl already requires this account for
  SIM activation.
- An account for which the Lidl Connect interface already offers and permits
  the 1 GB refill.
- Docker with Docker Compose.
- A device that remains online while the service runs.

The username is the Lidl Connect phone number in its German national format:

```text
01xxxxxxxxx
```

Do **not** use `+49`, `0049`, spaces, or punctuation.

## How it works

The service uses two endpoints also used by the Lidl Connect web interface:

```text
POST https://api.lidl-connect.de/api/token
POST https://api.lidl-connect.de/api/graphql
```

The control loop is deterministic:

1. Authenticate with the Lidl Connect account and receive a one-hour access
   token.
2. Query the GraphQL `consumptions` operation.
3. Find the bucket whose type is `REFILLABLE_DATA`.
4. Poll every minute while usage is quiet. An observed quota decrease starts
   10-second activity pulses; near depletion or a rate-based warning also
   increases polling frequency.
5. At the fixed threshold (0.05 GB by default), or an earlier rate-adjusted
   threshold during measured heavy use, execute `bookTariffOptionsDirect`
   with tariff option `CCS_92061`.
6. Query `consumptions` again to see whether the refillable bucket recovered.

### Account access and actions

The official service is operated at
[lidl-connect-autorefill.de](https://lidl-connect-autorefill.de). The public
[source repository](https://github.com/ava-sig/lidl-connect-autorefill) shows
the worker's complete request logic. Its client allows only `POST /token` and
`POST /graphql`, with two GraphQL operations:

- `consumptions` is a read-only query. It requests only `type`, `left`, and
  `max`, then uses the `REFILLABLE_DATA` entry. Lidl's response contains the
  consumption bucket list; the worker does not request profile, address,
  payment, or message data.
- `bookTariffOptionsDirect` is the only mutation. Its variables are restricted
  to tariff option `CCS_92061`, the included 1 GB refill described above.

The client rejects other API paths, GraphQL operations, queries, and mutation
variables before sending them. There is no code to change a password or tariff
plan. The password is sent only to `/token` to obtain an access token. This
describes requests made by this source revision; Lidl controls the permissions
granted to its access token. A deployment should identify the public source
revision used to build its image so users can compare the running release with
the code.

From the second observation onward, the daemon calculates a smoothed usage
rate and logs it in MB/min together with the estimated time remaining. Any
observed decrease in quota starts a polling pulse every 10 seconds for at least
two minutes after the latest observed use; further decreases extend the pulse.
This detects activity sooner and gives the rate estimate more frequent samples.
When a measured rate rounds to 0.0 MB/min, the worker omits the remaining-time
estimate instead of logging an unhelpfully large value.
When a refill is confirmed, the worker resets its usage baseline to the new
quota and keeps 10-second polling active for another two minutes. This captures
consumption immediately after the refill instead of waiting a full quiet-time
interval for the next sample. An external quota increase resets the rate
estimate and preserves a pulse that is already active.
The daemon projects whether the bucket can survive one normal polling interval
plus a configurable safety window. If that runway is risky, it uses the
10-second interval even when no activity pulse is active. The same projection
raises the refill trigger, so the worker can request a refill before the bucket
reaches the fixed threshold. When no recent use or rate-based warning exists,
polling returns to the one-minute interval; the fixed near-empty threshold
still enables 30-second polling.

A pulse reacts to quota use after Lidl reports it; it cannot predict an
unobserved download. Before activity is observed, the one-minute quiet interval
bounds the initial detection delay, plus request time. During a pulse, a drop
can still happen between 10-second readings. A burst that consumes the
remaining quota within one interval may exhaust it before the worker sees the
change.
Shortening `poll_interval_seconds` narrows this blind interval at the cost of
more Lidl requests. The defaults produce about 60 quota checks per quiet hour
and up to 360 checks per hour while a pulse or rate warning selects 10-second
polling. Lidl does not publish this API for third-party integrations, so the
request frequency should be monitored for service errors.

When quota reaches the active refill trigger (the fixed threshold or a higher
rate-adjusted threshold), the worker sends a refill request and checks quota
after `verification_delay_seconds`. If quota has not increased, it checks
again on the next low-quota cycle and sends another request if the active
trigger still applies. The next cycle starts immediately after a failed
verification; with the default 10-second verification delay, request attempts
are roughly 10 seconds apart plus API time. There is no local refill cooldown
or in-memory gate between requests. Lidl can take tens of seconds to expose a
refill, so several mutations may be sent before the first result appears. The
worker cannot distinguish a delayed accepted request from one that failed or
was lost. This keeps refill attempts going during heavy use, with the risk of
duplicate mutations and provider rate-limiting.
Each low-quota observation logs the elapsed time since the previous one and
the total time refill has been needed; recovery closes and reports that
interval. Old `refill_cooldown_seconds` settings are ignored with a warning;
non-default `verification_attempts` values are also ignored with a warning. A
failed immediate verification read returns to the next fast polling cycle.
Errors from ordinary polling cycles use
exponential backoff capped by `max_backoff_seconds`. Lidl may rate-limit or
change its unpublished API.

### Provider responses and recovery

#### Refill results

Lidl has been observed returning HTTP 500 with a generic GraphQL customer
service error after a refill request, including this response:

```json
{
  "errors": [
    {
      "message": "Ein Fehler ist aufgetreten. Bitte wende dich unter Angabe des Fehlers an die LIDL Connect Kundenbetreuung unter der Rufnummer 0172 222 20 22 (Als LIDL Connect Kunde nutzen deine Inklusiveinheiten, wenn vorhanden. Andernfalls zahlst du in Deutschland 0,09 €/Minute. Aus Fremdnetzen gilt der vom jew. Anbieter ausgewiesene Preis für einen Mobilfunkanruf ins deutsche Vodafone-Netz.)"
    }
  ]
}
```

This appears to be a backend or response-generation error after the refill
command is accepted; it is not reliable evidence that the booking failed. The
worker recognizes it only when the status is `500`, the response contains a
GraphQL `errors` array, and one error message begins with Lidl's known
customer-service text. It logs this match as a known, non-authoritative result
and starts the quota-verification window. Other HTTP 500 responses are logged
as unknown backend errors. Recognizing this response alone never counts as a
successful refill.

Lidl's explicit confirmation to the account holder is the SMS:

```text
Deine Unlimited Nachbuchoption ist jetzt gebucht. Dein Lidl Connect Team.
```

The worker cannot read SMS or correlate a quota change with a specific request.
It checks the bucket every ten seconds for up to five minutes after an attempt.
If the quota rises, it logs that an increase was observed after the attempt.
A manual SMS refill in that window produces the same signal, so the worker can
confirm that the bucket recovered but cannot attribute the refill to its own
mutation. If no increase appears, it backs off before trying again.

If `%` appears immediately after the JSON error in an interactive zsh terminal,
it is zsh's prompt marker and is not part of Lidl's response.

#### HTTP 503 and maintenance

HTTP 503 means the API is currently unavailable. The worker treats it as a
retryable service error, remains active, and backs off between retries up to the
configured maximum. It does not interpret 503 as a password rejection or emit a
terminal credential-rejection event. If a refill request receives 503, its
outcome may be ambiguous, so the worker checks the quota before another refill
attempt.

Lidl's error body is not always a JSON object. It may be a JSON string or
non-JSON content such as a maintenance page. The worker records the status,
endpoint, `Content-Type`, body length, and response type. It does not log the
full body. Set `LOG_LEVEL=DEBUG` for a single diagnostic run to see a bounded,
best-effort redacted text preview; treat that preview as potentially sensitive
and return to `INFO` afterward. Internally, non-object responses become a small
`raw_error` marker so the normal handlers can classify the response safely
instead of assuming every body supports object operations. Such a response is
not treated as token or quota data; if it follows a refill request, quota
verification still determines whether the bucket recovered.

A read-only `--check` on 15 December 2026 received HTTP 503 with
`Content-Type: application/json` and a 13-character body from `POST /token`:

```json
"Maintenance"
```

This is a JSON string, not an object. The diagnostic logged its response type
and, at DEBUG level, the preview. It returned
`reason="lidl_check_failed"` with `retryable=true`. Because the check is
read-only, it did not request a refill. In daemon mode, the worker remains
active and retries after a backoff delay.

## Run directly from Docker Hub (no clone)

No repository checkout, Compose file, or YAML configuration is required when
the default settings are suitable. Pull and run the published image:

```sh
docker pull ava2016/lidl-connect-autorefill:latest

docker run -d \
  --name lidl-connect-autorefill \
  -e LIDL_USERNAME='01xxxxxxxxx' \
  -e LIDL_PASSWORD='YOUR_LIDL_ACCOUNT_PASSWORD' \
  -e LIDL_FAST_POLL_SAFETY_SECONDS=60 \
  ava2016/lidl-connect-autorefill:latest
```

`docker run` also pulls the image automatically when it is not present, so this
can be reduced to the second command alone.

Follow its logs:

```sh
docker logs -f lidl-connect-autorefill
```

Update it later:

```sh
docker pull ava2016/lidl-connect-autorefill:latest
docker rm -f lidl-connect-autorefill

docker run -d \
  --name lidl-connect-autorefill \
  -e LIDL_USERNAME='01xxxxxxxxx' \
  -e LIDL_PASSWORD='YOUR_LIDL_ACCOUNT_PASSWORD' \
  -e LIDL_FAST_POLL_SAFETY_SECONDS=60 \
  ava2016/lidl-connect-autorefill:latest
```

This simplest form exposes the password through the container environment and
may also save it in shell history. For better secret hygiene and configurable
thresholds, use the Compose setup below.

## Quick start from source

Clone or download the project, enter its directory, and create the local
configuration:

```sh
cp config.example.yaml config.yaml
mkdir -p secrets
printf '%s' 'YOUR_LIDL_ACCOUNT_PASSWORD' > secrets/lidl_password
chmod 600 secrets/lidl_password
export LIDL_USERNAME='01xxxxxxxxx'
```

Build and start it:

```sh
docker compose up --build -d
docker compose logs -f
```

Pressing `Ctrl+C` while following logs stops only the log viewer. The container
continues running in the background.

Check its status:

```sh
docker compose ps
```

Stop and remove the container:

```sh
docker compose down
```

## Safe first run

Before allowing a refill, run one read-only cycle:

```sh
docker compose run --rm autorefill --once --dry-run
```

This authenticates and reads the refillable bucket but never books anything. If
the threshold has already been reached, the log reports that a refill would be
requested.

Run one real cycle:

```sh
docker compose run --rm autorefill --once
```

Then start continuous operation:

```sh
docker compose up -d
```

## Provisioning integration

Use `--check` for a read-only readiness check. It succeeds only after the
container has authenticated and used its token to retrieve the
`REFILLABLE_DATA` quota with finite values and a positive maximum:

```sh
docker compose run --rm autorefill --check
```

The command emits one machine-readable event on stdout. A running daemon emits
the same readiness event after its first successful quota query. Events use the
`LIDL_AUTOFILL_EVENT ` prefix so a provisioner can distinguish them from normal
logs. The JSON event schema is versioned with `schema_version`:

```text
LIDL_AUTOFILL_EVENT {"schema_version":1,"event":"readiness","status":"ready","authenticated":true,"quota_read":true}
```

If Lidl rejects authentication, the initial event reports
`reason="credentials_rejected"` and `retryable=false`, and the process exits
with code `20`. If authentication succeeded previously and is rejected during
a later token refresh or quota verification, the process emits a `lifecycle`
event with `status="stopped"` and exits with code `20`. The provisioner should
stop and sunset that instance and ask the user to enter the password again. Other
readiness failures use `reason="lidl_check_failed"`,
`retryable=true`, and exit code `21` in `--check` mode; the daemon keeps
retrying those failures. Invalid configuration emits
`reason="invalid_configuration"` and exits with code `2`.

In `--once` mode, a completed refill cycle exits with code `21` if the worker
does not observe a quota increase during verification. A successful read or
verified recovery exits with code `0`; credential rejection during refill
verification is terminal and exits with code `20`.

The event contains no phone number, password, access token, or quota values.
The worker keeps the password in process memory for token refreshes but does
not write it to disk. The provisioning service must not retain the password;
if the process or container must be recreated, the user must enter it again.
If the password changes, the worker stops when Lidl next rejects an
authentication or token refresh; an existing token may remain valid until
then.

An explicit stop emits a `lifecycle` event with
`reason="requested_stop"`. Authentication rejection and explicit user stop
are terminal worker states. The provisioning service owns payment and
entitlement records; stopping or losing authentication does not prorate or
refund the paid amount. Do not configure an automatic container restart policy:
the daemon retries transient API failures itself, while terminal credential
rejection must leave the worker stopped.

## Credentials and secrets

The default configuration deliberately separates credentials:

- The phone number is supplied through `LIDL_USERNAME`.
- The password is mounted read-only at `/run/secrets/lidl_password`.
- The access token is retained only in process memory.

The password file is preferable to a normal environment variable because
container environments are easy to display with diagnostic and inspection
tools. A local Compose secret is not a remote secret vault, but it reduces
accidental disclosure through shell history, environment dumps, and container
metadata. This self-hosted example keeps the source password file on the host;
a provisioning service should avoid putting the password in its database and
should inject it only for the lifetime of the worker instance.

The following are excluded from both Git and the Docker build context:

```text
.env
config.yaml
secrets/
```

Environment variables are supported if that trade-off is preferable for a
private installation. Change `config.yaml` to:

```yaml
username_env: LIDL_USERNAME
password_env: LIDL_PASSWORD
```

and add `LIDL_PASSWORD` to the service's `environment` section. Never bake
credentials into the image or commit them to a repository.

## Configuration

The supplied `config.example.yaml` documents every setting:

```yaml
username_env: LIDL_USERNAME
password_file: /run/secrets/lidl_password

refill_threshold_gb: 0.05
near_empty_threshold_gb: 0.10

poll_interval_seconds: 60
near_empty_poll_interval_seconds: 30
activity_poll_interval_seconds: 10
activity_pulse_duration_seconds: 120
fast_poll_safety_seconds: 60
usage_rate_smoothing: 0.5
verification_delay_seconds: 10
max_backoff_seconds: 1800
token_refresh_margin_seconds: 120
request_timeout_seconds: 30
```

Lidl permits `CCS_92061` during the lifetime of the active refill bucket,
including after it reaches zero. The fixed refill threshold is 0.05 GB; the
rate-adjusted refill trigger can request earlier when measured usage could
consume the safety runway before the next refill is observed. An early refill
can replace a bucket that still contains data.

`poll_interval_seconds` sets the quiet-time check interval. After any observed
quota decrease, the worker polls every `activity_poll_interval_seconds` for at
least `activity_pulse_duration_seconds`; continued use extends the pulse. A
rate-based runway warning also selects that faster interval and raises the
refill trigger above its fixed 0.05 GB floor. With the defaults, the worker
checks every 60 seconds while quiet and every 10 seconds during an activity
pulse. These readings cannot reveal a download before the next check, so
reduce the quiet interval if a one-minute detection window is too long. More
frequent polling means more requests to Lidl's unpublished API; rate-based
refills can also consume leftover quota earlier.

The configuration format is intentionally limited to a flat YAML mapping of
scalar values.

`fast_poll_safety_seconds` is added to the normal polling interval when
projecting future consumption for fast polling and early refill decisions.
Increase it for bursty or very fast data use. A larger safety window requests
refill earlier and can leave more unused data in the old bucket.
`usage_rate_smoothing` controls the exponential moving average: `1.0` follows
only the latest observation, while lower values reduce short-lived spikes. The
same values can be overridden without YAML:

```sh
-e LIDL_FAST_POLL_SAFETY_SECONDS=120
-e LIDL_USAGE_RATE_SMOOTHING=0.5
```

Polling intervals, pulse duration, verification delay, backoff limit, and
request timeout must be positive integers.
The fast-poll safety margin and token-refresh margin may be zero but not
negative. The near-empty polling interval cannot exceed the normal interval,
and the activity pulse interval must be shorter than the normal interval.
Thresholds must be finite, the refill threshold cannot be negative, the
near-empty threshold must be at least as large, and smoothing must be in
`(0, 1]`. Invalid settings emit `reason="invalid_configuration"` and exit with
code `2` before the worker starts.

## Logs and privacy

Typical output:

```text
INFO Authenticated; token valid for approximately 60 minutes
INFO Refill bucket: 0.600 GB left of 1.000 GB
INFO Usage rate: 32.8 MB/min (smoothed); estimated 4.0 minutes remaining
INFO Fast polling active: 0.130 GB left is within the rate-adjusted 0.247 GB threshold
```

The service does not log the password, access token, phone number, or complete
API bodies. Backend failures are reduced to non-sensitive process and error-code
metadata.

## Docker Hub

Build the image for the current machine:

```sh
docker build -t ava2016/lidl-connect-autorefill:latest .
```

Test the image locally before publishing:

```sh
docker compose run --rm autorefill --once --dry-run
```

Authenticate and publish:

```sh
docker login
docker push ava2016/lidl-connect-autorefill:latest
```

For a multi-platform Apple Silicon and Intel/AMD image:

```sh
docker buildx create --use --name lidl-builder
docker buildx build \
  --platform linux/amd64,linux/arm64 \
  --tag ava2016/lidl-connect-autorefill:latest \
  --push .
```

Create the builder only once. On subsequent releases, reuse it and run only the
`docker buildx build` command.

The repository's `compose.yaml` contains both:

```yaml
image: ava2016/lidl-connect-autorefill:latest
build: .
```

This gives the locally built image its Docker Hub identity. `docker compose
pull` can therefore retrieve the published image, while `docker compose up
--build` explicitly rebuilds it from the local source. Consumers who download
only the deployment files may omit `build: .`.

Pinning a numbered release rather than `latest` is recommended for unattended
deployments.

### Running the published image

A consumer needs four local files. None of them are part of the image:

```text
lidl-connect-autorefill/
├── compose.yaml
├── config.yaml
├── .env
└── secrets/
    └── lidl_password
```

Use a `compose.yaml` that points to the published image:

```yaml
services:
  autorefill:
    image: ava2016/lidl-connect-autorefill:latest
    environment:
      LIDL_USERNAME: "${LIDL_USERNAME:?Set LIDL_USERNAME}"
      LOG_LEVEL: INFO
    volumes:
      - ./config.yaml:/config/config.yaml:ro
    secrets:
      - lidl_password

secrets:
  lidl_password:
    file: ./secrets/lidl_password
```

Copy `config.example.yaml` to `config.yaml` without changing its two credential
references. Create `.env`:

```dotenv
LIDL_USERNAME=01xxxxxxxxx
```

Create the password file without a trailing newline:

```sh
mkdir -p secrets
printf '%s' 'YOUR_LIDL_ACCOUNT_PASSWORD' > secrets/lidl_password
chmod 600 secrets/lidl_password
```

Compose automatically reads `.env` from its project directory and substitutes
`LIDL_USERNAME` while creating the container. Do not use `docker compose up -e`;
`up` has no equivalent of `docker run -e`. Alternatively, export
`LIDL_USERNAME` in the shell or use:

```sh
docker compose --env-file .env up -d
```

Start or update the service:

```sh
docker compose pull
docker compose up -d
docker compose logs -f
```

After publishing a newer image under the configured tag, the same `pull` and
`up -d` commands download it and recreate the service when necessary.

## Development and tests

The service uses only the Python standard library at runtime.

```sh
python3 -m unittest discover -s tests -v
```

Tests use a fake API client and never contact Lidl.

## Limitations

- Lidl Connect does not publish this web API for third-party integrations.
  Endpoint behavior or GraphQL schemas may change without notice.
- The service must still have Internet access when the refill threshold is
  reached. Running it on the affected mobile connection cannot guarantee a
  seamless refill if that connection is cut off before the next poll.
- Authentication may fail if Lidl introduces an interactive CAPTCHA or requires
  multifactor authentication for the account.
- The daemon supports one Lidl Connect account per container.

Use it only with an account you control and in accordance with the applicable
tariff and account terms.

---

<a id="deutsch"></a>

## Deutsch

Ein inoffizieller, leichtgewichtiger Docker-Dienst für den deutschen Tarif
**Lidl Connect Unlimited on Demand L**. Er überwacht den nachladbaren
Daten-Pool und fordert automatisch ein weiteres enthaltenes 1-GB-Paket an,
bevor das aktuelle Paket verbraucht ist.

Dieses Projekt umgeht keine Berechtigungsregeln von Lidl und schaltet keine
zusätzlichen Leistungen frei. Es automatisiert dieselbe Nachladefunktion, die
berechtigten Kunden bereits im Lidl-Connect-Kundenkonto angeboten wird.

> [!IMPORTANT]
> Dies ist ein unabhängiges Community-Projekt. Es steht in keiner Verbindung
> zu Lidl, Lidl Connect oder Vodafone und wird von diesen Unternehmen weder
> unterstützt noch gesponsert.

### Voraussetzungen

Du benötigst:

- Einen aktiven deutschen Tarif **Lidl Connect Unlimited on Demand L** mit dem
  anfänglichen Datenvolumen von 100 GB und den enthaltenen, wiederholbaren
  1-GB-Nachladungen.
- Ein Lidl-Connect-Kundenkonto für die SIM-Karte. Dieses Konto wird von Lidl
  bereits zur Aktivierung der SIM-Karte vorausgesetzt.
- Ein Kundenkonto, in dessen Lidl-Connect-Oberfläche die 1-GB-Nachladung bereits
  angeboten und zugelassen wird.
- Docker mit Docker Compose.
- Ein Gerät, das während der Ausführung des Dienstes online bleibt.

Als Benutzername wird die Lidl-Connect-Rufnummer im deutschen nationalen Format
verwendet:

```text
01xxxxxxxxx
```

Verwende **nicht** `+49`, `0049`, Leerzeichen oder Satzzeichen.

### Funktionsweise

Der Dienst verwendet zwei Endpunkte, die auch von der
Lidl-Connect-Weboberfläche genutzt werden:

```text
POST https://api.lidl-connect.de/api/token
POST https://api.lidl-connect.de/api/graphql
```

Der Ablauf ist vollständig deterministisch:

1. Der Dienst meldet sich am Lidl-Connect-Konto an und erhält ein eine Stunde
   gültiges Zugriffstoken.
2. Er fragt über GraphQL die Operation `consumptions` ab.
3. Er sucht den Daten-Pool vom Typ `REFILLABLE_DATA`.
4. Bei ruhigem Daten-Pool wird einmal pro Minute geprüft. Sobald ein Rückgang
   beobachtet wird, startet eine zehnsekündige Abfragephase; kurz vor Verbrauch
   wird ebenfalls häufiger geprüft.
5. Sobald der konfigurierbare Grenzwert erreicht oder unterschritten wird
   (standardmäßig 0,05 GB), führt der Dienst `bookTariffOptionsDirect` mit der
   Tarifoption `CCS_92061` aus.
6. Danach fragt er `consumptions` erneut ab, um zu prüfen, ob sich der
   nachladbare Daten-Pool erholt hat.

### Kontozugriff und Aktionen

Der offizielle Dienst wird unter
[lidl-connect-autorefill.de](https://lidl-connect-autorefill.de) betrieben.
Das öffentliche [Quellcode-Repository](https://github.com/ava-sig/lidl-connect-autorefill)
zeigt die vollständige Request-Logik des Workers. Sein Client erlaubt nur
`POST /token` und `POST /graphql` sowie zwei GraphQL-Operationen:

- `consumptions` ist eine reine Leseabfrage. Sie fordert nur `type`, `left` und
  `max` an und verwendet anschließend den Eintrag `REFILLABLE_DATA`. Die
  Antwort von Lidl enthält die Liste der Verbrauchs-Pools; der Worker fordert
  keine Profil-, Adress-, Zahlungs- oder Nachrichtendaten an.
- `bookTariffOptionsDirect` ist die einzige Mutation. Ihre Variablen sind auf
  die Tarifoption `CCS_92061` beschränkt, die oben beschriebene enthaltene
  1-GB-Nachladung.

Der Client weist andere API-Pfade, GraphQL-Operationen, Abfragen und
Mutationsvariablen zurück, bevor er sie sendet. Es gibt keinen Code zum Ändern
des Passworts oder des Tarifplans. Das Passwort wird nur an `/token` gesendet,
um ein Zugriffstoken zu erhalten. Dies beschreibt die Requests dieser
Quellcode-Version; Lidl bestimmt die Berechtigungen des Zugriffstokens. Eine
Bereitstellung sollte die öffentliche Quellcode-Version angeben, aus der ihr
Image gebaut wurde, damit Nutzer das laufende Release mit dem Code vergleichen
können.

Ab der zweiten Beobachtung berechnet der Dienst eine geglättete
Verbrauchsrate. Er protokolliert sie in MB/min zusammen mit der geschätzten
Restlaufzeit. Jeder beobachtete Rückgang des Datenvolumens startet eine
Abfragephase im Abstand von zehn Sekunden, die mindestens zwei Minuten nach dem
letzten beobachteten Verbrauch andauert. Weitere Rückgänge verlängern diese
Phase und liefern der Verbrauchsschätzung häufigere Messwerte. Rundet die Rate
auf 0,0 MB/min, lässt der Worker die Restzeitschätzung weg, statt einen
unbrauchbar großen Wert auszugeben. Zusätzlich wird
hochgerechnet, ob der Daten-Pool noch ein normales Abfrageintervall zuzüglich
eines konfigurierbaren Sicherheitspuffers übersteht. Bei einem zu knappen
Zeitfenster nutzt der Dienst ebenfalls die zehnsekündige Abfrage, auch ohne
aktive Abfragephase. Wenn weder Verbrauch noch ein risikoreicher Verlauf
beobachtet wird, kehrt er zum einminütigen Intervall zurück. Der feste
Grenzwert für fast leere Pools aktiviert weiterhin die 30-Sekunden-Abfrage.
Steigt das Datenvolumen nach einer Nachladung oder einer Providerkorrektur,
löscht der Worker die vorherige Verbrauchsschätzung und beendet die aktive
Abfragephase. Der neue Daten-Pool beginnt dadurch mit einem frischen
Beobachtungszeitraum.

Eine Abfragephase reagiert auf einen Rückgang, sobald Lidl ihn in der Antwort
meldet; sie kann einen noch nicht beobachteten Download nicht vorhersagen. Das
einminütige Ruheintervall begrenzt bei erfolgreichen Abfragen die erste
Erkennungslücke zuzüglich Anfragezeit. Vorübergehende API-Fehler können sie
verlängern, weil der Worker vor dem nächsten Versuch wartet. Wird der Daten-Pool
schneller als das Ruheintervall geleert, kann er vor der nächsten Beobachtung
erschöpft sein. Ein kürzeres
`poll_interval_seconds` verkleinert diese Lücke, erhöht aber die Zahl der
Lidl-Anfragen. Mit den Standardwerten entstehen etwa 60 Abfragen pro ruhiger
Stunde und bis zu 360 Abfragen pro Stunde während einer aktiven zehnsekündigen
Phase. Lidl veröffentlicht diese API nicht für Drittanbieter; daher sollte die
Anfragefrequenz auf Servicefehler überwacht werden.

### Antworten des Anbieters und Wiederherstellung

#### Ergebnis der Nachbuchung

Lidl hat nach einer Nachbuchungsanfrage bereits HTTP 500 mit einem allgemeinen
GraphQL-Kundenservicefehler zurückgegeben, zum Beispiel diese Antwort:

```json
{
  "errors": [
    {
      "message": "Ein Fehler ist aufgetreten. Bitte wende dich unter Angabe des Fehlers an die LIDL Connect Kundenbetreuung unter der Rufnummer 0172 222 20 22 (Als LIDL Connect Kunde nutzen deine Inklusiveinheiten, wenn vorhanden. Andernfalls zahlst du in Deutschland 0,09 €/Minute. Aus Fremdnetzen gilt der vom jew. Anbieter ausgewiesene Preis für einen Mobilfunkanruf ins deutsche Vodafone-Netz.)"
    }
  ]
}
```

Das deutet auf einen Backend- oder Antwortfehler hin, nachdem der
Nachladebefehl angenommen wurde. Es ist kein verlässlicher Beleg dafür, dass
die Buchung fehlgeschlagen ist. Der Worker erkennt die Antwort nur bei HTTP
500, einem GraphQL-Array `errors` und einer Fehlermeldung, die mit Lidls
bekanntem Kundenservice-Text beginnt. Er protokolliert den Treffer als bekanntes,
nicht maßgebliches Ergebnis und prüft anschließend das Datenvolumen. Andere
HTTP-500-Antworten werden als unbekannte Backend-Fehler protokolliert. Das
Erkennen dieser Antwort allein gilt nie als erfolgreiche Nachbuchung.

Lidls ausdrückliche Bestätigung an den Kontoinhaber ist diese SMS:

```text
Deine Unlimited Nachbuchoption ist jetzt gebucht. Dein Lidl Connect Team.
```

Der Worker kann keine SMS lesen und eine Änderung des Datenvolumens keiner
bestimmten Anfrage zuordnen. Nach einem Versuch prüft er den Daten-Pool bis zu
fünf Minuten lang alle zehn Sekunden. Steigt das Volumen, protokolliert er, dass
nach dem Versuch ein Anstieg beobachtet wurde. Eine manuelle SMS-Nachbuchung im
gleichen Zeitraum erzeugt dasselbe Signal. Der Worker kann also die Erholung
des Daten-Pools feststellen, aber nicht belegen, dass seine Mutation die
Nachbuchung ausgelöst hat. Bleibt der Anstieg aus, wartet der Worker mit einem
Backoff, bevor er es erneut versucht.

Erscheint in einem interaktiven zsh-Terminal direkt hinter dem JSON-Fehler ein
`%`, gehört dieses Zeichen zur zsh-Eingabeaufforderung und nicht zur
Lidl-Antwort.

### HTTP 503 und Wartungsantworten

HTTP 503 bedeutet, dass die API derzeit nicht verfügbar ist. Der Worker
behandelt ihn als vorübergehenden Fehler, bleibt aktiv und wartet zwischen
erneuten Versuchen immer länger, höchstens bis zur konfigurierten Obergrenze.
Der Status wird nicht als abgelehnte Anmeldung gewertet und löst kein endgültiges
Ereignis wegen ungültiger Zugangsdaten aus. Bei HTTP 503 auf eine
Nachbuchungsanfrage kann das Ergebnis unklar sein; daher prüft der Worker das
Datenvolumen, bevor er einen weiteren Versuch zulässt.

Eine Fehlerantwort kann ein JSON-Objekt, eine JSON-Zeichenkette oder ein
Nicht-JSON-Inhalt wie eine Wartungsseite sein. Der Worker protokolliert
HTTP-Status, Endpunkt, `Content-Type`, Länge und erkannten Antworttyp, aber nicht
den vollständigen Antworttext. Für einen einzelnen Diagnose-Durchlauf kann
`LOG_LEVEL=DEBUG` gesetzt werden. Dann erscheint eine begrenzte, nach bestem
Bemühen bereinigte Textvorschau. Auch diese Vorschau sollte als möglicherweise
vertraulich behandelt werden; anschließend sollte wieder `INFO` verwendet
werden. Intern ersetzt der Worker Nicht-Objekt-Antworten durch einen kleinen
`raw_error`-Marker. So können die normalen Handler die Antwort sicher
klassifizieren, ohne vorauszusetzen, dass jeder Body Objektzugriffe unterstützt.
Eine solche Antwort gilt nicht als Token- oder Datenvolumen-Antwort; nach einer
Nachbuchungsanfrage entscheidet weiterhin die Prüfung des Daten-Pools, ob er
sich erholt hat.

Ein schreibgeschützter `--check` erhielt am 15. Dezember 2026 für `POST /token`
HTTP 503 mit `Content-Type: application/json` und einem 13 Zeichen langen Body
(einschließlich Anführungszeichen):

```json
"Maintenance"
```

Der Body ist eine JSON-Zeichenkette statt eines Objekts. Bei `DEBUG` protokollierte
die Diagnose den Antworttyp und eine bereinigte Vorschau. Sie meldete
`reason="lidl_check_failed"` mit `retryable=true`. Da `--check` nur liest,
wurde keine Nachbuchung angefordert. Im Daemon-Modus bleibt der Worker bei
demselben vorübergehenden API-Fehler aktiv und versucht es nach einer Wartezeit
erneut.

### Direkt von Docker Hub starten (ohne Klonen)

Wenn die Standardeinstellungen ausreichen, werden weder ein ausgechecktes
Repository noch eine Compose-Datei oder YAML-Konfiguration benötigt. Das
veröffentlichte Image kann direkt geladen und gestartet werden:

```sh
docker pull ava2016/lidl-connect-autorefill:latest

docker run -d \
  --name lidl-connect-autorefill \
  -e LIDL_USERNAME='01xxxxxxxxx' \
  -e LIDL_PASSWORD='DEIN_LIDL_KONTOPASSWORT' \
  -e LIDL_FAST_POLL_SAFETY_SECONDS=60 \
  ava2016/lidl-connect-autorefill:latest
```

`docker run` lädt ein noch nicht vorhandenes Image automatisch. Deshalb genügt
auch der zweite Befehl allein.

Protokolle anzeigen:

```sh
docker logs -f lidl-connect-autorefill
```

Später aktualisieren:

```sh
docker pull ava2016/lidl-connect-autorefill:latest
docker rm -f lidl-connect-autorefill

docker run -d \
  --name lidl-connect-autorefill \
  -e LIDL_USERNAME='01xxxxxxxxx' \
  -e LIDL_PASSWORD='DEIN_LIDL_KONTOPASSWORT' \
  -e LIDL_FAST_POLL_SAFETY_SECONDS=60 \
  ava2016/lidl-connect-autorefill:latest
```

Bei dieser einfachsten Variante ist das Passwort über die Container-Umgebung
sichtbar und kann außerdem im Shell-Verlauf gespeichert werden. Für einen
besseren Umgang mit Secrets und konfigurierbare Grenzwerte empfiehlt sich die
nachfolgende Compose-Einrichtung.

### Schnellstart aus dem Quellcode

Klone oder lade das Projekt herunter, wechsle in das Projektverzeichnis und
erstelle die lokale Konfiguration:

```sh
cp config.example.yaml config.yaml
mkdir -p secrets
printf '%s' 'DEIN_LIDL_KONTOPASSWORT' > secrets/lidl_password
chmod 600 secrets/lidl_password
export LIDL_USERNAME='01xxxxxxxxx'
```

Baue und starte den Dienst:

```sh
docker compose up --build -d
docker compose logs -f
```

`Ctrl+C` beendet beim Anzeigen der Protokolle nur die Protokollansicht. Der
Container läuft im Hintergrund weiter.

Status prüfen:

```sh
docker compose ps
```

Container anhalten und entfernen:

```sh
docker compose down
```

### Sicherer erster Test

Führe zunächst einen einmaligen, nur lesenden Test aus:

```sh
docker compose run --rm autorefill --once --dry-run
```

Der Dienst meldet sich an und liest den nachladbaren Daten-Pool, nimmt aber
keine Buchung vor. Wurde der Grenzwert bereits erreicht, meldet das Protokoll
lediglich, dass jetzt eine Nachladung angefordert würde.

Einmaligen echten Durchlauf ausführen:

```sh
docker compose run --rm autorefill --once
```

Anschließend dauerhaft im Hintergrund starten:

```sh
docker compose up -d
```

### Integration in eine Bereitstellung

Mit `--check` kann die Bereitstellung den Zugang vor einer Aktivierung
nichtschreibend prüfen. Der Befehl ist erst erfolgreich, wenn sich der
Container angemeldet und mit seinem Token den `REFILLABLE_DATA`-Daten-Pool mit
endlichen Werten und einem positiven Maximum abgerufen hat:

```sh
docker compose run --rm autorefill --check
```

Der Befehl gibt ein maschinenlesbares Ereignis auf stdout aus. Ein dauerhaft
laufender Dienst gibt dasselbe Bereitschaftsereignis nach seiner ersten
erfolgreichen Quota-Abfrage aus. Das Präfix `LIDL_AUTOFILL_EVENT ` trennt diese
Ereignisse von normalen Protokollzeilen. Das Ereignisschema ist über
`schema_version` versioniert:

```text
LIDL_AUTOFILL_EVENT {"schema_version":1,"event":"readiness","status":"ready","authenticated":true,"quota_read":true}
```

Lehnt Lidl die Anmeldung ab, enthält das erste Ereignis
`reason="credentials_rejected"` und `retryable=false`; der Prozess endet mit
Exit-Code `20`. Wird die Anmeldung bei einer späteren Token-Erneuerung oder
Quota-Überprüfung abgelehnt, gibt der Prozess ein `lifecycle`-Ereignis mit
`status="stopped"` aus und endet ebenfalls mit Exit-Code `20`. Die
Bereitstellung sollte diese Instanz beenden und den Benutzer zur erneuten
Eingabe des Passworts auffordern.
Andere Bereitschaftsfehler verwenden `reason="lidl_check_failed"`,
`retryable=true` und im `--check`-Modus Exit-Code `21`; der Daemon versucht es
bei solchen Fehlern erneut. Eine ungültige Konfiguration wird mit
`reason="invalid_configuration"` und Exit-Code `2` gemeldet.

Im `--once`-Modus endet ein abgeschlossener Nachladeversuch mit Exit-Code `21`,
wenn der Worker während der Überprüfung keinen Anstieg des Datenvolumens
feststellt. Eine erfolgreiche Abfrage oder bestätigte Erholung endet mit
Exit-Code `0`; eine Ablehnung der Zugangsdaten während der Überprüfung ist
endgültig und endet mit Exit-Code `20`.

Das Ereignis enthält weder Rufnummer noch Passwort, Zugriffstoken oder
Quota-Werte. Der Worker hält das Passwort für Token-Erneuerungen im
Arbeitsspeicher, schreibt es aber nicht auf die Festplatte. Der
Bereitstellungsdienst darf das Passwort nicht speichern. Muss der Prozess oder
Container neu erstellt werden, muss der Benutzer es erneut eingeben.
Wird das Passwort geändert, stoppt der Worker, sobald Lidl eine erneute
Anmeldung oder Token-Erneuerung ablehnt; ein bestehendes Token kann bis dahin
gültig bleiben.

Ein ausdrückliches Stoppen gibt ein `lifecycle`-Ereignis mit
`reason="requested_stop"` aus. Eine abgelehnte Anmeldung und ein ausdrücklicher
Stopp sind endgültige Worker-Zustände. Die Bereitstellung verwaltet Zahlung
und Berechtigungszeitraum; bei einem Stopp oder einer abgelehnten Anmeldung
wird der bezahlte Betrag weder anteilig erstattet noch verrechnet. Es darf
keine automatische Container-Neustartregel konfiguriert werden: Der Daemon
versucht vorübergehende API-Fehler selbst erneut, während eine abgelehnte
Anmeldung den Worker beendet lassen muss.

### Zugangsdaten und Secrets

Die Standardkonfiguration trennt die Zugangsdaten bewusst:

- Die Rufnummer wird über `LIDL_USERNAME` übergeben.
- Das Passwort wird schreibgeschützt unter
  `/run/secrets/lidl_password` eingebunden.
- Das Zugriffstoken wird ausschließlich im Arbeitsspeicher des Prozesses
  gehalten.

Die Passwortdatei ist einer normalen Umgebungsvariable vorzuziehen, weil sich
Container-Umgebungen leicht über Diagnose- und Inspektionswerkzeuge anzeigen
lassen. Ein lokales Compose-Secret ist kein externer Secret-Tresor, verringert
aber das Risiko einer unbeabsichtigten Offenlegung durch Shell-Verlauf,
Umgebungs-Dumps und Container-Metadaten. Dieses selbst gehostete Beispiel hält
die Quelldatei des Passworts auf dem Host vor. Ein Bereitstellungsdienst sollte
das Passwort nicht in seiner Datenbank speichern und es nur für die Laufzeit
der Worker-Instanz bereitstellen.

Folgende Dateien und Verzeichnisse werden sowohl von Git als auch vom
Docker-Build-Kontext ausgeschlossen:

```text
.env
config.yaml
secrets/
```

Falls du bei einer privaten Installation bewusst die einfachere Variante
bevorzugst, werden auch Umgebungsvariablen unterstützt. Ändere `config.yaml`:

```yaml
username_env: LIDL_USERNAME
password_env: LIDL_PASSWORD
```

Füge anschließend `LIDL_PASSWORD` im Abschnitt `environment` des Dienstes
hinzu. Zugangsdaten dürfen niemals in das Image eingebaut oder in ein
Repository eingecheckt werden.

### Konfiguration

Die mitgelieferte Datei `config.example.yaml` dokumentiert sämtliche
Einstellungen:

```yaml
username_env: LIDL_USERNAME
password_file: /run/secrets/lidl_password

refill_threshold_gb: 0.05
near_empty_threshold_gb: 0.10

poll_interval_seconds: 60
near_empty_poll_interval_seconds: 30
activity_poll_interval_seconds: 10
activity_pulse_duration_seconds: 120
fast_poll_safety_seconds: 60
usage_rate_smoothing: 0.5
verification_delay_seconds: 10
max_backoff_seconds: 1800
token_refresh_margin_seconds: 120
request_timeout_seconds: 30
```

Lidl erlaubt `CCS_92061` während der gesamten Laufzeit des aktiven
1-GB-Daten-Pools, auch nachdem dieser null erreicht hat. Der feste
Nachladegrenzwert liegt bei 0,05 GB. Der ratenabhängige Auslöser kann früher
nachladen, wenn der gemessene Verbrauch das Sicherheitsfenster voraussichtlich
vor der nächsten sichtbaren Nachladung aufbraucht. Dadurch kann eine Nachladung
erfolgen, obwohl im bisherigen Daten-Pool noch Volumen vorhanden ist.

`poll_interval_seconds` bestimmt das Abfrageintervall bei ruhigem Daten-Pool.
Nach jedem beobachteten Rückgang fragt der Worker mindestens
`activity_pulse_duration_seconds` lang alle
`activity_poll_interval_seconds` den Daten-Pool ab; weiterer Verbrauch
verlängert die Abfragephase. Eine Warnung aus der Verbrauchsprognose aktiviert
dieselbe schnellere Abfrage und erhöht den Nachladegrenzwert über den festen
Wert von 0,05 GB. Nach bestätigter Nachladung setzt der Worker die
Quota-Messbasis neu und fragt weitere zwei Minuten alle 10 Sekunden ab. Mit den
Standardwerten wird bei Ruhe alle 60 Sekunden und während einer Abfragephase
alle 10 Sekunden geprüft. Ein Download kann erst erkannt werden, nachdem sich
das gemeldete Datenvolumen geändert hat.
Wenn einminütige Erkennungslücken zu lang sind, kann das Ruheintervall verkürzt
werden. Häufigere Abfragen erzeugen mehr Anfragen an Lidls unveröffentlichte
API.

Sobald das Volumen den aktiven Nachladeauslöser erreicht (den festen oder einen
höheren ratenabhängigen Grenzwert), sendet der Worker eine Nachladeanfrage und
prüft das Volumen nach `verification_delay_seconds`. Ist keine Erhöhung sichtbar,
prüft er im nächsten Zyklus erneut und sendet eine weitere Anfrage, sofern der
aktive Auslöser weiterhin gilt. Nach einer erfolglosen Prüfung startet der
nächste Zyklus sofort; mit der standardmäßigen Überprüfungsverzögerung von 10
Sekunden liegen Anfragen ungefähr 10 Sekunden plus API-Zeit auseinander. Es
gibt keine lokale Abkühlzeit und keine Sperre zwischen Anfragen. Lidl kann eine
Nachladung erst nach mehreren zehn Sekunden anzeigen;
dadurch kann der Worker mehrere Mutationsanfragen senden, bevor das Ergebnis der
ersten sichtbar wird. Er kann nicht erkennen, ob eine Anfrage angenommen wurde
und nur verspätet sichtbar ist oder fehlgeschlagen ist. Dieses Verhalten hält
Nachladeversuche bei starkem Verbrauch aufrecht, birgt aber das Risiko doppelter
Mutationen und einer Begrenzung durch den Provider.
Jede Beobachtung mit niedrigem Quota-Wert protokolliert die Zeit seit der
vorherigen Beobachtung und die Gesamtdauer des Nachladebedarfs. Bei Erholung
wird dieser Zeitraum abgeschlossen. Alte Einstellungen
`refill_cooldown_seconds` werden mit einer Warnung ignoriert; abweichende Werte
für `verification_attempts` ebenfalls. Eine fehlgeschlagene direkte Prüfung
führt zum nächsten schnellen Abfragezyklus. Fehler regulärer Abfragezyklen verwenden exponentielles Backoff
bis zu `max_backoff_seconds`. Lidl kann die unveröffentlichte API begrenzen
oder ändern.

Das Konfigurationsformat ist bewusst auf eine flache YAML-Zuordnung mit
einfachen Werten beschränkt.

`fast_poll_safety_seconds` wird bei der Verbrauchsprognose zum normalen
Abfrageintervall addiert und beeinflusst sowohl schnelles Abfragen als auch
frühe Nachladeentscheidungen. Bei stark schwankendem oder sehr hohem Verbrauch
kann der Wert erhöht werden. Ein größerer Sicherheitspuffer lädt früher nach
und kann mehr Restvolumen im alten Daten-Pool übriglassen.
`usage_rate_smoothing` steuert den exponentiell
geglätteten Mittelwert: `1.0` folgt nur der neuesten Beobachtung, kleinere Werte
dämpfen kurzfristige Spitzen. Beide Werte lassen sich auch ohne YAML
überschreiben:

```sh
-e LIDL_FAST_POLL_SAFETY_SECONDS=120
-e LIDL_USAGE_RATE_SMOOTHING=0.5
```

Abfrageintervalle, Dauer der Abfragephase, Überprüfungsverzögerung, maximale
Backoff-Zeit und Anfrage-Timeout müssen positive Ganzzahlen sein. Der
Sicherheitspuffer und der Token-Erneuerungspuffer
dürfen null, aber nicht negativ sein. Das Intervall für fast leere Pools darf
nicht größer als das normale Intervall sein; das Aktivitätsintervall muss
kürzer als das normale Intervall sein. Grenzwerte müssen endlich sein, der
Nachladegrenzwert darf nicht negativ und der Grenzwert für fast leere Pools
nicht kleiner sein. Die Glättung muss in `(0, 1]` liegen. Ungültige Werte
erzeugen `reason="invalid_configuration"` und Exit-Code `2`, bevor der Worker
startet.

### Protokolle und Datenschutz

Typische Ausgabe:

```text
INFO Authenticated; token valid for approximately 60 minutes
INFO Refill bucket: 0.600 GB left of 1.000 GB
INFO Usage rate: 32.8 MB/min (smoothed); estimated 4.0 minutes remaining
INFO Fast polling active: 0.130 GB left is within the rate-adjusted 0.247 GB threshold
```

Der Dienst protokolliert weder Passwort noch Zugriffstoken, Rufnummer oder
vollständige API-Antworten. Backend-Fehler werden auf nicht sensible Prozess-
und Fehlercode-Metadaten reduziert.

### Docker Hub

Image für den aktuellen Rechner bauen:

```sh
docker build -t ava2016/lidl-connect-autorefill:latest .
```

Image vor der Veröffentlichung lokal testen:

```sh
docker compose run --rm autorefill --once --dry-run
```

Anmelden und veröffentlichen:

```sh
docker login
docker push ava2016/lidl-connect-autorefill:latest
```

Multi-Plattform-Image für Apple Silicon sowie Intel/AMD erstellen:

```sh
docker buildx create --use --name lidl-builder
docker buildx build \
  --platform linux/amd64,linux/arm64 \
  --tag ava2016/lidl-connect-autorefill:latest \
  --push .
```

Der Builder muss nur einmal erstellt werden. Bei späteren Veröffentlichungen
reicht der Befehl `docker buildx build`.

Die `compose.yaml` des Repositorys enthält beides:

```yaml
image: ava2016/lidl-connect-autorefill:latest
build: .
```

Dadurch erhält das lokal gebaute Image zugleich seine Docker-Hub-Identität.
`docker compose pull` kann das veröffentlichte Image laden, während
`docker compose up --build` es ausdrücklich aus dem lokalen Quellcode neu
erstellt. Nutzer, die ausschließlich die Bereitstellungsdateien herunterladen,
können `build: .` weglassen.

Für unbeaufsichtigte Installationen empfiehlt sich eine nummerierte Version
anstelle von `latest`.

### Veröffentlichtes Image ausführen

Ein Nutzer benötigt vier lokale Dateien. Keine davon ist Bestandteil des
Images:

```text
lidl-connect-autorefill/
├── compose.yaml
├── config.yaml
├── .env
└── secrets/
    └── lidl_password
```

Die `compose.yaml` verweist auf das veröffentlichte Image:

```yaml
services:
  autorefill:
    image: ava2016/lidl-connect-autorefill:latest
    environment:
      LIDL_USERNAME: "${LIDL_USERNAME:?Set LIDL_USERNAME}"
      LOG_LEVEL: INFO
    volumes:
      - ./config.yaml:/config/config.yaml:ro
    secrets:
      - lidl_password

secrets:
  lidl_password:
    file: ./secrets/lidl_password
```

Kopiere `config.example.yaml` als `config.yaml`, ohne die beiden Verweise auf
die Zugangsdaten zu ändern. Erstelle `.env`:

```dotenv
LIDL_USERNAME=01xxxxxxxxx
```

Erstelle die Passwortdatei ohne abschließenden Zeilenumbruch:

```sh
mkdir -p secrets
printf '%s' 'DEIN_LIDL_KONTOPASSWORT' > secrets/lidl_password
chmod 600 secrets/lidl_password
```

Compose liest `.env` automatisch aus dem Projektverzeichnis und setzt
`LIDL_USERNAME` beim Erstellen des Containers ein. Verwende nicht
`docker compose up -e`; `up` besitzt keine Entsprechung zu `docker run -e`.
Alternativ kannst du `LIDL_USERNAME` in der Shell exportieren oder Folgendes
verwenden:

```sh
docker compose --env-file .env up -d
```

Dienst starten oder aktualisieren:

```sh
docker compose pull
docker compose up -d
docker compose logs -f
```

Wird unter dem konfigurierten Tag ein neueres Image veröffentlicht, laden
dieselben Befehle `pull` und `up -d` das Image herunter und erstellen den Dienst
bei Bedarf neu.

### Entwicklung und Tests

Zur Laufzeit verwendet der Dienst ausschließlich die Python-Standardbibliothek.

```sh
python3 -m unittest discover -s tests -v
```

Die Tests verwenden einen simulierten API-Client und kontaktieren Lidl nicht.

### Einschränkungen

- Lidl Connect veröffentlicht diese Web-API nicht als Schnittstelle für
  Drittanbieter. Endpunktverhalten und GraphQL-Schema können sich ohne
  Vorankündigung ändern.
- Beim Erreichen des Grenzwerts benötigt der Dienst weiterhin Internetzugang.
  Läuft er über genau die betroffene Mobilfunkverbindung, kann eine
  unterbrechungsfreie Nachladung nicht garantiert werden, falls die Verbindung
  vor der nächsten Prüfung getrennt wird.
- Die Anmeldung kann fehlschlagen, falls Lidl ein interaktives CAPTCHA einführt
  oder für das Konto eine Mehrfaktor-Authentifizierung verlangt.
- Pro Container wird ein Lidl-Connect-Konto unterstützt.

Verwende den Dienst ausschließlich für ein eigenes Konto und im Einklang mit
den jeweils geltenden Tarif- und Kontobedingungen.
