# Threat Model

## Assets

SIMpylify handles access-controlled or personal card data, including ICCIDs,
names, telephone numbers, SMS text, multimedia objects, and generic EF payloads.
The main security assets are the confidentiality of those exports and the
integrity of the CSV files and SQLite databases used by downstream tools.

## Trust boundaries

- **PC/SC reader and card:** The reader and card are the hardware trust boundary.
  Cards, sessions, and card profiles vary; successful reads from an earlier
  session do not guarantee later access.
- **Osmocom pySim:** The project depends on upstream parsing and filesystem
  behavior. It intentionally disables pySim's payload logging and treats
  exception text as potentially sensitive.
- **Local process and filesystem:** A running process can access the connected
  card and the selected output directory. CSV files contain sensitive data even
  after decoding or error detection.
- **SQLite database:** The database (see `DATABASE.md`) stores every
  extracted value, including raw payloads, ICCIDs, and labels. Databases are
  opened with foreign keys enforced and `trusted_schema` disabled; files from
  other programs or with unexpected schemas are rejected unchanged.
- **CSV consumers:** Spreadsheet and analytics applications are outside the
  process boundary and must not be assumed to be safe merely because a CSV was
  generated locally.

## Intended protections

- Card access is read-only. SIMpylify does not enter PINs, authenticate,
  bypass security status, or issue write commands.
- Diagnostic logs contain counts and exception types rather than card payloads,
  ICCIDs, or user-supplied labels.
- CSV exports are created or appended with owner-only `0600` permissions.
- Existing exports are checked for exact schemas, complete final lines, valid
  rows, and provenance before appending. A directory lock coordinates
  participating SIMpylify processes; CSV replacement is atomic.
- By default, exports prefix potentially formula-like text with an apostrophe.
  `--raw-csv` preserves text but must be treated as potentially dangerous in
  spreadsheet applications.
- SQLite access uses parameterized statements for every value. New database
  files are `0600` (journals inherit this mode), writable opens reject existing
  files with group or other permissions, new parent directories are
  `0700`, symlinked or non-regular paths are refused, and temporary SQLite
  data is kept in memory. WAL sidecar files are not used.
- Each category is stored in one transaction; failures roll back without
  changing earlier sessions. Triggers make stored history append-only
  (no updates or deletes of stored records, errors, cards, or finished results).
- The card-ID optimization prevents category duplication but is not an identity
  attestation when `--card-id` supplies a label.

## Known risks and limitations

- A malicious card or malformed upstream parser can cause unexpected data,
  crashes, high memory use, or parsing failures. Reads are bounded where the
  project knows a structure's limits, but upstream behavior remains untrusted.
- Exports on shared or compromised systems can be read or modified by another
  process or user. OS access controls and disk encryption are outside
  SIMpylify's control.
- Spreadsheet mitigation is not guaranteed across consumers, changes exported
  text, and does not replace disabling formula evaluation or importer
  validation. Spreadsheet software may alter data when saving.
- The directory lock is advisory and does not stop non-SIMpylify processes or
  malicious users with directory access from changing files.
- No persistent cache stores card payloads, but the process, page cache,
  spreadsheet applications, backups, shell history, and process listings may
  retain sensitive values. Manual `--card-id` labels are command-line visible.
- Failed extraction rows are stored in separate sensitive CSVs. A process
  interrupted between provenance and CSV updates leaves a pending transaction
  requiring review and a new output directory; it is not assumed complete.

- SQLite databases are not encrypted at rest. Deleted rows and rollback
  journals may persist on disk, in snapshots, or in backups; `secure_delete`
  is not secure erasure. Restrictive permissions do not protect against
  root, the same user, or compromised systems.
- A path check race remains if an untrusted user can write the database
  directory; the inode is re-verified after SQLite opens the path, but such
  directories are unsupported.

## Reporter guidance

Do not attach real exports or card identifiers to issues or pull requests.
Report hardware, pySim, and security compatibility concerns privately. Use
synthetic data that exercises schema, formula-injection, malformed-row,
partial-write, and read-denial behavior.
