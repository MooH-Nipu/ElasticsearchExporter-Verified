# ElasticsearchExporter Verified

Export Elasticsearch documents to NDJSON or CSV from a local browser or from the existing CLI. Both use the same query builder, PIT pagination and output engine.

## Features

- Local browser workspace: connection form, index and field discovery, query builder, count preview, progress, and downloads
- Three-tab dark workspace (Export, Results, Filter a file) that stays usable at 390 px
- Elasticsearch index discovery with grouped wildcard choices such as `hids-*`
- Interactive WIB (`UTC+7`) time range converted to UTC for Elasticsearch
- Command-line date, output-name, document-filter, and source-field selection
- Optional Elasticsearch-side exact field filtering through `_field_caps`
- PIT + `search_after` pagination with configurable page size, timeout, and delay
- Per-page checkpointing so an interrupted export resumes instead of restarting
- One-line progress bar with percentage, count, throughput, and a windowed ETA
- NDJSON or flattened CSV output
- Exported timestamp conversion to a configured UTC offset
- Per-file SHA-1 checksum metadata for NDJSON and final count verification
- Standalone streaming filter for existing CSV and NDJSON exports

## Requirements

- Python 3.9+
- Direct access to the Elasticsearch REST API, normally port `9200` — **from the machine running the exporter**, not from your browser
- Elasticsearch credentials when authentication is enabled
- A modern browser for the web UI (no build step, no Node, no external CDN)

Do not point `ELASTICSEARCH_URL` at Kibana, normally port `5601`.

## Setup

### Windows PowerShell

```powershell
git clone https://github.com/MooH-Nipu/ElasticsearchExporter-Verified.git
cd ElasticsearchExporter-Verified
python -m venv .venv
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
notepad .env
```

### Linux or macOS

```bash
git clone https://github.com/MooH-Nipu/ElasticsearchExporter-Verified.git
cd ElasticsearchExporter-Verified
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

## Configuration

Both interfaces read the same `.env`. The CLI needs one; the web UI does not, because its first screen asks for the cluster URL and credentials. A `.env` is still the fastest way in when it is already filled.

Copy `.env.example` to `.env`, then edit it:

```dotenv
ELASTICSEARCH_URL=https://192.168.31.1:9200
ELASTICSEARCH_USERNAME=elastic
ELASTICSEARCH_PASSWORD=change-me
ELASTICSEARCH_INDEX=
PROMPT_FIELD_FILTER=false
BACKUP_FOLDER=exported
OUTPUT_FORMAT=json
OUTPUT_NAME=
PROMPT_TIME_RANGE=true
LOCAL_UTC_OFFSET=7
EXPORT_UTC_OFFSET=7
PAGE_SIZE=2000
REQUEST_TIMEOUT=120
PAGE_DELAY=0.05
RESUME=true
PIT_KEEPALIVE=5m
```

`.env` is ignored by Git. Never commit real credentials.

| Variable | Default | Purpose |
| --- | --- | --- |
| `ELASTICSEARCH_URL` | required | Elasticsearch REST URL |
| `ELASTICSEARCH_USERNAME` | empty | Basic-auth username; set with password |
| `ELASTICSEARCH_PASSWORD` | empty | Basic-auth password; set with username |
| `ELASTICSEARCH_INDEX` | empty | Fixed index or wildcard; empty opens index selection |
| `PROMPT_FIELD_FILTER` | `false` | Enable interactive Elasticsearch-side field filtering |
| `BACKUP_FOLDER` | `exported` | Local export root |
| `OUTPUT_FORMAT` | `json` | `json` for NDJSON or `csv` |
| `OUTPUT_NAME` | empty | Output basename; empty prompts at runtime |
| `PROMPT_TIME_RANGE` | `true` | Prompt for start and end times |
| `LOCAL_UTC_OFFSET` | `7` | Local offset shown by time prompts |
| `EXPORT_UTC_OFFSET` | `7` | Offset applied to exported `TIMESTAMP_FIELD` values |
| `PAGE_SIZE` | `2000` | Documents per request; accepted range `100`–`10000` |
| `REQUEST_TIMEOUT` | `120` | Elasticsearch request timeout in seconds |
| `PAGE_DELAY` | `0.05` | Delay between pages in seconds |
| `RESUME` | `true` | Keep partial exports and continue from the last checkpoint |
| `PIT_KEEPALIVE` | `5m` | Point-in-time lifetime; raise it if a page takes longer |
| `TIMESTAMP_FIELD` | `@timestamp` | Field used for time range, sorting, and conversion |
| `TIME_SERIES` | `true` | Set `false` for indexes without a time-series field |
| `DEBUG` | `false` | Print loaded settings and query details |

### HTTPS certificate verification

For HTTPS, the exporter uses `ELASTICSEARCH_CERT_FINGERPRINT` when configured. Otherwise it downloads the server certificate and trusts its SHA-256 fingerprint on first use (TOFU).

TOFU is convenient but cannot detect interception of the first connection. Prefer a fingerprint obtained through a trusted channel:

```dotenv
ELASTICSEARCH_CERT_FINGERPRINT=AA:BB:CC:DD
```

## Run the web UI

```bash
python ElasticExporterWeb.py
```

Options:

```text
--port <number>   Port to listen on (default 8765)
--host <address>  127.0.0.1 (default) or 0.0.0.0 for access from another PC
```

Open <http://127.0.0.1:8765/>.

**Connecting.** The first screen asks for the cluster URL plus username and password, tests the connection with a real `GET /`, and only then reveals the workspace. No `.env` is required; if one is filled in, the exporter connects with it automatically and skips the form. Credentials stay in the server process memory for that session: never written to disk, and Disconnect or a restart clears them. The password is never sent back to the browser.

**Workspace.** Three tabs: Export, Results, and Filter a file. The index dropdown dynamically groups rolling indices with the same base name and a trailing number/date (for example, `aria-archives-213123` and `aria-archives-213124` become `aria-archives-*`, while `aria-waf-*` stays separate). Groups replace their individual entries. If a wildcard would also match a different family or standalone name (such as `logs-*` reaching `logs-audit-*`), the broader family stays as exact indices. Other singleton and non-rolling names remain exact. CLI and web use the same grouping rule. Selecting a group automatically lists its searchable fields and mapped date fields across the wildcard. Refresh discovery or enter a custom exact index/wildcard when needed. The field browser inserts a query clause or adds an output field. Choose All dates, a relative range (15 minutes through 7 days), Today, Yesterday, or native custom date/time pickers, then select the timestamp field. Time controls use the configured input UTC offset, not the browser timezone; relative windows are fixed when you count matches. Custom end times are inclusive and preserve fractional seconds. Yesterday ends exclusively at the following midnight so date_nanos records at the day boundary are not dropped.

Paste a query such as `waf.scr: "192.168.31.1" and waf.desti:"192.168.31.2"`. This is a **small field/boolean syntax, not full Kibana KQL or Lucene**: `field:value`, quoted phrases, unquoted `*`/`?` patterns on text/keyword fields, `field:*` existence, `AND`, `OR`, `NOT`, and parentheses. Operators are case-insensitive; NOT binds before AND, then OR. Quote boolean words, spaces, colons, or punctuation in literal values; escape a quote as `\"` and a backslash as `\\`. Quoted wildcards are literal, not patterns. Keyword/IP/number/date values use `term`; text uses `match_phrase`, preferring a mapped `.keyword` sibling. Unknown fields and unsupported syntax produce an error before counting; names such as `waf.scr` are never silently changed to `waf.src`. Query/time validation requires field metadata access.

Additional include/exclude filters combine with the pasted query using AND; their existing AND/OR and exact-source options remain available. Output controls support field projection, NDJSON or CSV, advanced paging and timezone settings, a match count before writing, and a review panel showing the generated Elasticsearch DSL. Count matches only checks the query; Start export stays visible but disabled until a successful count. Editing options invalidates that count. Invalid settings open their disclosure and show the validation error; counting while index metadata loads reports a wait message rather than losing the result. Results shows live progress, per-index counts, resume state, checksums, and downloads. Resumable time-series exports have Pause export / Resume export controls: pause finishes the in-flight page, retains the NDJSON/checkpoint, and closes the PIT; no partial file is published as verified. Resume opens a fresh PIT and continues the same job after validating its count. If that check fails or the cluster is unreachable, the job fails without deleting its partial files; fix the connection and count/start the same options to recover. Non-time-series exports or disabled checkpoint resume cannot pause. Only one unfinished export is allowed; resume it before starting another or switching/disconnecting the cluster. Pause is process-local; after restarting the server, count/start the identical query and output options to recover its disk checkpoint. Filter a file runs the streaming post-filter on an uploaded CSV or NDJSON without touching Elasticsearch.

**Reaching it from another PC** (testing only):

```bash
python ElasticExporterWeb.py --host 0.0.0.0
```

It prints a link containing a one-time `?key=...`. Opening that link sets an HttpOnly, `SameSite=Strict` cookie and redirects to the clean URL, so the key does not stay in the address bar or history. In LAN mode, requests without that cookie get `403`, write requests additionally need the `X-Export-Token` header plus a matching `Origin`, and accepted `Host` headers are limited to loopback and private IP ranges. This is plain HTTP for testing from another desk on your own network — not a deployment, because the password crosses the network unencrypted.

**Large exports: save on disk first.** Set **Destination folder on exporter machine** to an existing writable absolute folder (for example `D:\elastic-exports` on Windows), then press **Save folder**. The path is on the machine running `ElasticExporterWeb.py`, which is not necessarily the machine running your browser. The exporter writes there directly; if that is your PC, no download is needed. Count shows the planned directories and free space without writing an export. Results shows exact paths, **Copy path**, sizes and optional download links. A draft folder edit is not applied until you save it.

Only this non-secret folder preference is stored in `web-settings.json` beside the web server. A saved folder that disappears blocks new exports and file filtering until you select a valid destination; the app does not silently switch disks. Folder changes are blocked during running or paused jobs, invalidate old counts, and do not break downloads of earlier results. Default location remains `BACKUP_FOLDER/web/<folder>/<name>/<query fingerprint>/` until you save an override.

At durable page boundaries the exporter estimates remaining disk space from actual written records and checks available space again before CSV conversion. These are estimates, not a promise that arbitrary records fit: document sizes and CSV expansion vary, and another process can consume disk space. NDJSON avoids CSV conversion's extra working space. Low-space failures retain partial data and any resumable checkpoint; after correcting the problem, count/start the same query, output options and destination to recover.

**Save to this device** copies a completed file into a browser-selected folder using streaming writes and HTTP byte ranges. It does not load the whole file into memory. Network interruptions retry from acknowledged bytes within the current tab; close or reload the tab and a new copy is required. Files use unique names, existing-name collisions are rejected, and success appears only after the browser closes its writable stream. Browsers may stage a temporary file, so the destination still needs working disk space. Exporter-side originals remain available if copying fails. This option requires the native directory-picker API in a supported browser and a secure context (HTTPS or loopback/localhost); plain-HTTP LAN pages use the regular download link instead. This app does not set up HTTPS for you.

**Security posture.** The server binds `127.0.0.1` unless `--host` says otherwise, rejects foreign `Host` and `Origin` headers, and serves only registered files and fixed web assets. Keep the export directory private. Passwords are never returned to the browser; output paths are intentionally shown to the authenticated single operator. All generated output stays under the selected root with path/symlink/hard-link checks. A new query uses a different fingerprint rather than another query's checkpoint.

### `Cannot use <host>: unreachable from this machine`

The exporter, not your browser, opens the connection. That message means the machine running `ElasticExporterWeb.py` cannot reach the cluster, even though your PC may be able to.

```bash
ip route get 172.20.250.43     # which interface is chosen
nc -vz 172.20.250.43 9200      # TCP reachability from this host
```

Common causes:

- The cluster sits on a VPN or office segment this host has no route to.
- The target range collides with a Docker bridge network, so packets go to a local bridge instead of the gateway. Compare `docker network inspect <name>` subnets against the cluster IP.
- A firewall allows your PC but not this server.

Fix the route, or run the exporter on a host that can already reach the cluster and open its UI from your PC.

## Run exporter

```powershell
python .\ElasticExporterCLI.py
```

Typical flow:

```text
Available index groups:
1) hids-*
2) logs-single
Select number: 1
Start date/time local UTC+7 (blank for no start): 2026-07-01 00:00:00
End date/time local UTC+7 (blank for no end): 2026-07-01 23:59:59
Output file name (without extension, blank for hids-all): incident-july
Query matched 1,234 documents
Continue export? [y/N]: y
Progress: [##############################] 100.0% | 1,234/1,234 | ETA 00:00 | 412/s
VERIFIED: exported 1,234 of 1,234 matched documents
```

If that run dies part-way, execute the same command again; see [Resume a failed export](#resume-a-failed-export).

Both time values are required when either is supplied. Timezone-less input is treated as WIB (`UTC+7`) and converted to UTC. Explicit offsets and `Z` are respected.

Only `y` or `yes` starts export. Blank input or any other answer cancels before PIT creation or file output.

### CLI overrides

```powershell
python .\ElasticExporterCLI.py `
  --index="another-index" `
  --backup-folder="another-export" `
  --start="2026-07-01 00:00:00" `
  --end="2026-07-01 23:59:59" `
  --output-name="incident-july"
```

Available options:

```text
--index=<indexname>             Override ELASTICSEARCH_INDEX
--multiple-indexes             Resolve a wildcard and export each concrete index
--backup-folder=<folder>       Override BACKUP_FOLDER
--export-csv                   Force CSV conversion
--start=<datetime>             Start local date/time; requires --end
--end=<datetime>               End local date/time; requires --start
--output-name=<name>           Override OUTPUT_NAME
--filter=<field=value>         Filter documents; repeatable
--exclude-filter=<field=value> Exclude matching documents; repeatable
--filter-logic=<and|or>        Combine repeated filters (default: and)
--fields=<all|field1,field2>   Select source fields to write
```

For a fully non-interactive query, combine the date, output, document filter, and field selection options:

```powershell
python .\ElasticExporterCLI.py `
  --index="logs-*" `
  --start="2026-07-01 00:00:00" `
  --end="2026-07-01 23:59:59" `
  --output-name="incident-july" `
  --filter="agent.name=HOST-*" `
  --filter="event.kind=alert" `
  --filter-logic=and `
  --fields="@timestamp,agent.name,event.kind,message" `
  --export-csv
```

Dates without an offset use `LOCAL_UTC_OFFSET` (WIB by default); explicit offsets stay explicit. Omit both date flags to use the `PROMPT_TIME_RANGE` setting. For the filename, `--output-name` wins over `OUTPUT_NAME`. With neither set, the CLI asks for a name.

`--filter` selects documents. Repeat it for multiple field/value pairs and use `--filter-logic=or` when any pair may match. `--exclude-filter` removes documents matching any supplied exclusion clause. Values containing `*` or `?` use an Elasticsearch wildcard query; other values use an exact keyword term when available and otherwise `match_phrase`. When command filters are supplied, the interactive `PROMPT_FIELD_FILTER` prompt is skipped.

`--fields` selects data written after filtering. `--fields=all` writes the complete `_source` object without Elasticsearch hit metadata. A comma-separated list writes only those nested source paths, keeping nested JSON in NDJSON and dotted column names in CSV. Missing fields are blank in CSV and omitted from that NDJSON object. Without `--fields`, the legacy full hit format is retained.

### Contoh: ekspor Kaspersky

Contoh berikut mengekspor data tanggal **19 Agustus 2026 pukul 00:00 sampai 18:00 WIB** dari index `kaspersky*` ke CSV dengan field yang dipilih:

```powershell
python .\ElasticExporterCLI.py `
  --index="kaspersky*" `
  --start="2026-08-19 00:00:00" `
  --end="2026-08-19 18:00:00" `
  --output-name="kaspersky-2026-08-19-00-18" `
  --fields="@timestamp,host,kaspersky.meta_data.hdn,kaspersky.meta_data.gn,kaspersky.details.Component,kaspersky.meta_data.etdn,kaspersky.meta_data.kscfqdn,kaspersky.meta_data.tdn" `
  --export-csv
```

Field waktu pada data Kaspersky menggunakan `@timestamp`, bukan `Time`. Karena rentang waktu ditulis tanpa offset, aplikasi memperlakukannya sebagai WIB (`UTC+7`). Setelah query selesai, periksa jumlah dokumen lalu jawab `y` pada prompt `Continue export? [y/N]:` untuk memulai ekspor. File CSV tersimpan di:

```text
exported/kaspersky-all/kaspersky-2026-08-19-00-18/kaspersky-2026-08-19-00-18.csv
```

Jika index yang tersedia bernama persis `kaspersky`, ganti `--index="kaspersky*"` menjadi `--index="kaspersky"`.

Multiple concrete indexes:

```powershell
python .\ElasticExporterCLI.py --index="filebeat-*" --multiple-indexes
```

## Output

For index `logs-*`, output name `incident-july`, and `BACKUP_FOLDER=exported`:

```text
exported/
└── logs-all/
    └── incident-july/
        ├── incident-july.ndjson
        ├── incident-july.checksums
        └── all.checksums
```

While a run is in progress the folder also holds `incident-july.ndjson.checkpoint`; it is removed as soon as that group completes. After a crash the folder looks like this, and the next run continues from it:

```text
exported/
└── aria-waf-all/
    └── waf-sultra-policy/
        ├── waf-sultra-policy.ndjson              # 1,240,000 lines, kept
        └── waf-sultra-policy.ndjson.checkpoint   # resume anchor
```

`OUTPUT_FORMAT=csv` creates `incident-july.csv` and removes the temporary NDJSON after successful conversion. Nested objects become dotted CSV columns. Lists are stored as JSON text. CLI checksum metadata describes the temporary NDJSON, not the resulting CSV; the web app instead checksums the final downloadable file.

Existing `all.checksums` marks a completed run and causes that output directory to be skipped. Use a different `OUTPUT_NAME` for a distinct query or remove the old output directory deliberately before rerunning it.

`BACKUP_FOLDER` is local file storage, not an Elasticsearch snapshot repository.

## Resume a failed export

Timestamp-based exports can resume from a saved checkpoint. This requires `RESUME=true` and `TIME_SERIES=true`; without a usable checkpoint, that group must restart.

Each completed page updates `<group>.ndjson.checkpoint`. After an interruption, leave the partial NDJSON and checkpoint together, then rerun the same command:

```text
Exporting : waf-sultra-policy for index aria-waf-*
Resuming waf-sultra-policy at 1,240,000 lines (2026-11-07T16:59:59.103Z)
Total items to export : 1,300,000
```

For example, this run dies at 1,240,000 of 1,300,000 documents:

```bash
python ElasticExporterCLI.py --index="aria-waf-*" --filter="waf.policy=Sultra-Policy" \
  --start="2026-11-01 00:00:00" --end="2026-11-08 23:59:59" --output-name="waf-sultra-policy"
```

Run the exact same command again. It re-reads `waf-sultra-policy.ndjson.checkpoint`, keeps the 1,240,000 lines already on disk, and exports only the remaining 60,000.

A restart cannot reuse the old `search_after` cursor, because the point-in-time is gone. Instead the exporter re-enters at the last completed `@timestamp` and excludes the `_id`s already on disk, so each document is written exactly once.

Notes:

- The file is truncated back to the last checkpointed line first, so a half-written page is discarded rather than duplicated.
- If the `.ndjson` is missing or shorter than the checkpoint claims, that group starts over instead of failing.
- The checkpoint is deleted when the group finishes; `.checksums` and `all.checksums` still gate completed runs.
- Set `RESUME=false` to discard partial output and start clean. That is also the only mode for `TIME_SERIES=false` indexes, which have no timestamp to resume from.
- A failed group is no longer deleted, so `--export-csv` only runs on a finished group.
- Documents indexed after the first attempt raise the count, so a resumed run can end in `MISMATCH`. Keep the same `--start`/`--end` window to avoid it.
- Delete `<group>.ndjson.checkpoint` by hand if you deliberately changed `--filter` or the time window under the same `--output-name`; the old anchor does not apply to a different query.

## Optional interactive Elasticsearch-side field filter

Set:

```dotenv
PROMPT_FIELD_FILTER=true
```

When no command-line `--filter` is supplied, the CLI can discover searchable fields with `_field_caps`, let you search and select one, then add:

- `term` for a `.keyword` field
- `match_phrase` when no keyword field exists

The selected value is checked against each returned `_source` before writing, too. Field prompting is off by default: some client/server combinations reject `_field_caps`, so enable it only after checking discovery against your cluster.

For the more compatible option, export first and use `FilterExport.py`.

### Troubleshooting `_field_caps` pada Elasticsearch 7.17

Jika muncul:

```text
BadRequestError(400, 'illegal_argument_exception', "specified fields can't be null or empty")
```

CLI akan mencoba ulang `_field_caps` menggunakan format GET query-string (`?fields=*`) yang kompatibel dengan server Elasticsearch lama. Pada koneksi normal hanya satu request yang dilakukan; fallback hanya menambah satu request saat format pertama ditolak. Fallback tidak dijalankan untuk error permission, index, atau koneksi.

Client `elasticsearch` versi 9.x sebaiknya dipasangkan dengan server Elasticsearch versi yang kompatibel. Fallback ini mempertahankan client yang terpasang dan membantu deployment dengan server 7.17 tanpa mengubah alur ekspor.

### Troubleshooting Unicode/encoding pada Windows

Semua file NDJSON, CSV, dan checksum yang dibuat exporter sekarang ditulis dan dibaca sebagai UTF-8 tanpa BOM. Jika muncul error seperti:

```text
UnicodeEncodeError: 'charmap' codec can't encode character
```

versi exporter yang dijalankan kemungkinan masih membuka file dengan encoding default Windows (`cp1252`). Tidak perlu menambahkan opsi CLI atau mengubah konfigurasi `.env`; gunakan versi terbaru lalu jalankan command export yang sama. Output yang gagal atau rusak dari versi lama sebaiknya dihapus atau gunakan `OUTPUT_NAME` baru, kemudian ekspor ulang. File lama yang sudah tersimpan dalam `cp1252` tidak dikonversi otomatis.

## Filter an existing export

`FilterExport.py` streams CSV or newline-delimited JSON without contacting Elasticsearch. It never overwrites the input file.

CSV:

```powershell
python .\FilterExport.py `
  ".\exported\hids-all\incident\incident.csv" `
  --field "agent.name" `
  --value "wanted-agent" `
  --output ".\incident-wanted-agent.csv"
```

NDJSON:

```powershell
python .\FilterExport.py `
  ".\exported\hids-all\incident\incident.ndjson" `
  --field "agent.name" `
  --value "wanted-agent" `
  --output ".\incident-wanted-agent.ndjson"
```

Interactive mode:

```powershell
python .\FilterExport.py
```

Values are case-sensitive. Exact values, `*`, and `?` patterns are supported. Repeat `--value` or comma-separate values:

```powershell
python .\FilterExport.py ".\incident.csv" `
  --field "agent.name" `
  --value "TESTAGENT-*" `
  --value "SPECIAL-AGENT"
```

CSV uses flattened fields such as `agent.name`. NDJSON resolves nested paths under `_source`, also using `agent.name` syntax.

Supported input extensions: `.csv`, `.ndjson`, `.jsonl`, and newline-delimited `.json`.

## Tests

```powershell
python -m unittest -v
```

Tests use mocks and temporary files. They do not require a live Elasticsearch cluster, network access, or a `.env`. Optional UI regression check: `node test_web_ui.js` (Node is for this check only; running the web UI still needs no Node/build step).

| File | Covers |
| --- | --- |
| `test_exporter.py` | Paging, checksums, CSV conversion, settings and certificate handling |
| `test_filter_export.py` | Streaming post-export filter |
| `test_web.py` | Web job state, connect/disconnect session handling, upload validation, output verification |

## Project files

```text
ElasticExporterWeb.py      Local browser interface (stdlib HTTP server)
WebExports.py              Web job state, connection session, validation, and output verification
web/index.html             Workspace markup: connect gate, three tabs, all forms
web/app.js                 Browser logic: API calls, query builder, job polling, uploads
web/app.css                Dark theme, responsive layout, focus and status styles
ElasticExporterCLI.py      Interactive CLI and query construction
ElasticExporterSettings.py  .env loading, TLS, and client settings
ElasticExporter.py          PIT export, progress, output, checksum, and CSV logic
FilterExport.py             Streaming post-export filter
test_exporter.py            Exporter and configuration tests
test_filter_export.py       Post-filter tests
test_web.py                 Web job, connection, checksum, and validation regressions
.env.example                Configuration template
```

Original project: https://github.com/DisorganizedWizardry/ElasticsearchExporter
