# custom.ritsu draft (for Muse, #26)

Handed over through the repository because the Muse side cannot be reached directly. The connector
lives in the Muse workspace, not here; this folder is the source to copy from. No operational values
(addresses, tokens) belong in this folder.

Not part of the RITSU repository. Install by copying `custom.ritsu/` to `~/workspace/custom-connectors/`,
then in `bin/client.py` set `GATEWAY` (HTTPS, port 443, on a registered host name that points at the shared TLS front), and wire `platform_bearer()` in `bin/client.py` to the platform credential helper (register the RITSU token as a credential for the gateway host). Verified against the test VM (list/call for both servers, refusals,
token revoke -> 401, reissue -> recovered).
