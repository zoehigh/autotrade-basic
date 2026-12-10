# KIS Demo account transition controls

## State isolation

KIS Demo uses `KIS_STATE_EPOCH` to select `state-v<epoch>-kis-demo-<run_id>` cache keys. The epoch must be an explicit decimal integer from 1 through 99. Missing or malformed values stop the workflow before cache restore. Restore prefixes are restricted to the selected epoch; legacy `state-kis-demo-*` and `state-demo-*` keys are never restored by the trading workflow. KIS Demo state initialization is `required`, so a cache miss, missing symbol record, or invalid record cannot silently mint a new order-capable T=0 state.

The state guard reuses `pipeline._broker_identity()` and its HMAC account fingerprint. Do not copy account numbers, API keys, or secrets into state metadata or logs. Setting the epoch and switching credentials are separate operational actions; this code change does not activate an account or authorize LIVE.

## Legacy backup path

`backup_state.yml` has an opt-in `kis_cache_key` manual-dispatch input restricted to one exact `state-kis-demo-<numeric run id>` cache key. The job restores only that exact key, refuses cache miss, validates JSON, encrypts with GPG AES-256, verifies a decrypt round-trip, and uploads only ciphertext plus SHA-256 manifests. It performs no broker calls or state installation. Do not dispatch it until separately authorized; artifact expiry and any source-evidence retention deadline must be checked before execution.

## Read-only first reconciliation and FC-2 evidence plan (not executed)

The first new-account observation should be combined with the account-transition reconciliation; do not make a separate FC-2 probe. The narrow request set is one balance inquiry per required exchange: `NASD` for TQQQ and `AMEX` for SOXL, using the mock endpoint and the documented balance inquiry route/TR ID. Do not request holdings one symbol at a time, fetch quotes, or place/cancel orders. Before any call, separately verify the credential-to-Demo-host binding and an explicit send budget, including token acquisition. Disable retries and redirects; cap response bytes and redact account/token/order identifiers before retaining evidence. No raw request, response, token, or account identifier belongs in logs/artifacts.

For each exchange record only: HTTP/transport outcome; `rt_cd`, `msg_cd`, and `msg1` presence/type and sanitized values; `output1`/`output2` presence, JSON type, and row count; continuation header presence distinct from explicit empty value; continuation body keys presence and whitespace/padding classification; page count and whether terminal completion was positively established. If a page is nonterminal, continue only using the broker-provided continuation fields and within the approved send budget. Missing/null/malformed structures, unknown continuation state, or incomplete pagination remain unavailable—not “no holdings.” Do not infer a normal no-holdings response from public samples or from an empty filtered symbol result.

The local KIS balance adapter currently is not sufficient evidence by itself: its permissive defaults and lack of demonstrated complete pagination do not establish the actual Demo empty-account contract. A standalone, opt-in read-only probe should be designed and reviewed before use; implementation/dispatch and the API call require separate authorization. This transition branch contains no such call.
