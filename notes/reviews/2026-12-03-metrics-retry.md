# Metrics collector write recovery

The [December 3 collector](https://github.com/bpmcginley/InternshipFinder/actions/runs/47186644630) timed out during persistence. Bundle daily rows into bounded SQL writes and retry the collector's idempotent persistence statements once on timeout or a gateway failure. Leave permanent failures visible. The snapshot is still published only after the daily writes succeed, and retention is unchanged. No analytics write was made against production during verification.
