# Optional context switching

Stock Gufo accepts `--context N` when it starts. It does not currently offer an
HTTP endpoint to change that value in a running process. The dashboard therefore
keeps context controls hidden unless you configure a separate controller that
can restart your Gufo service. Normal proxying and statistics work without one.

The controller is an adapter to **your process manager**, not a Gufo fork. This
repository includes [a loopback controller](../scripts/context_controller.py)
and [an example driver for a Linux systemd user service](../scripts/systemd/gufo_context_driver.sh).

## Linux systemd example

1. Make your existing Gufo user service read its context from an environment
   file. Keep its model path and other options as they are. For example:

   ```ini
   [Service]
   EnvironmentFile=%h/.config/gufo/context.env
   ExecStart=/absolute/path/to/gufo serve --host 127.0.0.1 --port 8080 llm --model /absolute/path/to/model.gguf --context ${GUFO_CONTEXT_TOKENS}
   ```

   Create `~/.config/gufo/context.env` with `GUFO_CONTEXT_TOKENS=131072` and
   reload the user service manager. Your existing unit may need additional Gufo
   options; the example only shows the context connection.

2. Run the controller as the same user that manages Gufo. Set the driver path
   and environment variables to match your service:

   ```bash
   export GUFO_CONTEXT_ENV="$HOME/.config/gufo/context.env"
   export GUFO_CONTEXT_UNIT=gufo.service
   python3 /absolute/path/to/gufo-dashboard/scripts/context_controller.py \
     --driver /absolute/path/to/gufo-dashboard/scripts/systemd/gufo_context_driver.sh \
     --profiles 32768,65536,131072
   ```

   `--profiles` is required: list the context sizes, in tokens, that your model
   and hardware can actually serve (512 to 16777216, at most 32 entries). The
   dashboard offers exactly this list in a dropdown, smallest first. The sizes
   above are only an example.

   The example driver rewrites only the `GUFO_CONTEXT_TOKENS` line, so the file
   may also hold other service variables. If a restart fails it restores the
   previous profile and restarts again; exit status 3 means that also failed and
   Gufo is stopped.

   Keep this process running with your service manager. The controller binds
   `127.0.0.1:8093` by default. The example driver must be executable. Stock
   Gufo may refuse a context above a model's native limit, and larger contexts
   need more memory for the KV cache; leave out sizes that fail to load.

3. Set `GUFO_CONTROL_URL=http://127.0.0.1:8093` in the dashboard environment
   and recreate the dashboard process or container. The standard Linux Compose
   deployment uses host networking, so the container can reach this loopback
   address. The context dropdown appears in Live operations once the controller
   responds.

### Network requirements

The controller can restart Gufo without authentication, so it listens only on
`127.0.0.1` and `GUFO_CONTROL_URL` must be a loopback `http://` address. The
dashboard therefore has to share the host's network namespace with the
controller:

- **Works:** the dashboard run directly on the host, or the default Linux
  Compose file (`network_mode: host`).
- **Does not work as shipped:** the [bridge-network deployment](deployment.md),
  Docker Desktop on macOS or Windows, or a dashboard on a different machine from
  Gufo. Inside those containers `127.0.0.1` is the container itself. Leave
  `GUFO_CONTROL_URL` empty there; everything else in the dashboard still works.

## Other process managers

The bundled driver targets a systemd user service. For Docker, a system-level
unit, launchd, supervisord, or a shell script, write a small executable with the
same two actions and pass it to `--driver`:

- `driver state` prints the context size the current process was started with
  and exits 0, or exits non-zero when it is unknown.
- `driver switch N` makes the next Gufo process start with `--context N`,
  restarts it, and exits 0 once the restart has been issued. Print a one-line
  reason to stderr and exit non-zero on failure; the dashboard shows that line.

The controller only passes values from `--profiles` to `switch`.

### Session counts

Add `--session-profiles 1,2,3,4` (and optionally `--memory-file PATH`) to let
the dashboard restart Gufo with a different `--sessions` as well. The driver
then needs:

- `driver state` prints `CONTEXT SESSIONS`, for example `131072 2`.
- `driver switch N S` starts Gufo with `--context N --sessions S`.
- `driver memory` prints, as JSON, the state memory the last Gufo start
  reported, or `{}` while it is loading:
  `{"outcome":"loaded","context_tokens":131072,"sessions":1,"per_session_bytes":4294967296,"capacity_bytes":34359738368}`.
  Use `"outcome":"refused"` with the figures from Gufo's "exceeds state
  capacity" error when the sessions did not fit.

From those figures the controller grades every context and session pair the
way Gufo admits them, and the dashboard labels each session count:

| Grade | Meaning |
| --- | --- |
| `fits` | every session holds its full context |
| `shared` | they do not all fit at full context, so the sessions share their K/V memory: long requests may wait, or the newest be stopped to free memory |
| `refused` | Gufo would not start; the controller rejects the switch with `422` |
| `unknown` | nothing measured yet; the switch is allowed |

One measured context is scaled to the others, which overstates larger
contexts. Each newly measured context refines the estimate, and a refusal
Gufo reports is remembered for that pair. A successful load that changes
capacity or memory use at an already measured context invalidates earlier
measurements and refusals. Refusal reports preserve successful measurements and
add the refused pair; their capacity or size figures do not replace a known
loaded budget.

An optional `"identity":"opaque-runtime-fingerprint"` in `driver memory`
identifies the model, quantization, device and runtime options (at most 128
characters). Change it whenever those change, even when capacity stays the same.
Invalid optional identities are ignored while valid numeric figures are still
used. Known config changes also invalidate measurements. Failed or empty config
discovery and polls during a restart do not clear history. A pre-namespace memory
file is adopted by the first known config on upgrade. Use a distinct memory file
for unrelated controllers. Old reports without an identity still work, with
successful capacity and measured-size changes used to invalidate their history.

## Model configurations

Model configurations are optional and independent of multiple-backend routing.
Run the controller with `--configs` to enable the model-config dropdown and add
these driver actions:

- `driver configs`: print `NAME<TAB>LABEL` per line. Names must be at most 64
  characters using letters, digits, hyphens or underscores. Order only determines
  display order, not which config supports context switching. An optional third
  tab-separated field lists comma-separated served model IDs. These appear as
  `models` on the config record, allowing the UI to distinguish expected models
  from stopped standby backends when reporting partial availability. IDs must be
  1–128 alphanumeric characters or `_.:/-`; whitespace around comma-separated
  IDs is trimmed. If any nonempty ID is invalid, the entire `models` field is
  omitted while the config name and label remain usable.
- `driver config`: print the active config name, or an empty string if none is
  running.
- `driver load NAME`: stop the current servers, load the named config, and return
  non-zero with a short stderr reason on failure.
- `driver capabilities`: print JSON for the active config, for example
  `{"context":true,"sessions":true}`. Return false for unsupported controls.
  An optional `model_sessions` object maps served model IDs to actual session
  counts. For unequal per-model counts, return `"sessions":false` to hide the
  shared session picker while displaying each actual count; context switches
  must preserve the independent counts. Likewise, an optional `model_contexts`
  object reports each model's context size. With unequal contexts, return
  `"context":false` to hide the shared context picker; session-only changes
  must preserve those context sizes.
  A legacy driver without this action keeps context control available even when
  stopped; its `state` response enables session control when a count is known.
  Explicit capabilities let a config offer controls even while its server is
  stopped. Session controls still require `--session-profiles`. With that flag the driver
  always receives `switch N S`; when session control is disabled, the controller
  preserves the running count (or the first configured count if unknown).

The driver's `switch` action operates on the active config. The operator-supplied
profiles must be valid for each config that advertises those controls; leave them
disabled for configs that cannot use those profiles. Drivers should reject unknown
actions without changing the running service. Config names automatically scope
memory measurements; switching configs clears the previous config's estimates.

`GET /state` adds `config`, `configs`, `context_control` and `session_control`.
For context-incapable configs, `fit` and `memory` are omitted: estimates from a
different model or an incompatible shared context must not constrain their
session-only changes. Such changes may retain an unlisted running context;
changing that context remains forbidden. Session-only control is unavailable
until the driver reports a running context.
`POST /load` with `{"config":"model-a"}` returns `202` while loading, or `200`
with `"restarted":false` if already active. Unknown names return `422`; a load
or switch already in progress returns `409`. Context switches on a config that
reports `"context":false` return `409`, regardless of its position in the list.
A config may still advertise `"sessions":true`; session-only switches must keep
the current context value. Such configs do not reuse another model's memory-fit
estimates. For a multi-model config, the driver applies the selected context
and sessions to each model and restores both settings if loading fails.
Loads and context/session switches share one lock. The dashboard forwards loads
through `POST /api/model-config`. Leave `GUFO_CONTROL_URL` empty to hide all
restart controls; normal proxying and statistics continue to work.

## What a switch interrupts

The restart interrupts active Gufo requests while the model reloads. Dashboard
history is stored separately and remains available. The controller has no
authentication; anyone who can reach the dashboard can restart Gufo at any of
the listed sizes.

## Controller contract

Another supervisor can use the same API without the bundled controller:

| Request | Response |
| --- | --- |
| `GET /state` | `{"context_tokens":65536,"profiles":[32768,65536,131072],"switching":false,"last_error":null}` |
| `GET /state` with session profiles | adds `"sessions":1,"session_profiles":[1,2,4],"fit":{"65536":{"1":"fits","2":"fits","4":"shared"}},"memory":{"capacity_bytes":…,"per_session_bytes":{"65536":…},"measured":[131072]}` |
| `POST /switch` with `{"context_tokens":32768}` | `202 {"context_tokens":32768,"switching":true}` once the switch has started, or `200 {"context_tokens":32768,"restarted":false}` when already at that size; add `"sessions":2` to change the session count too (without it the running count is kept) |

`context_tokens` is the configured context for the new or current process; it
may be `null` when no process is present. The bundled controller runs the
driver's `switch` action in the background and reports `"switching":true` until
it exits, so a slow model load is never cut short (`--switch-timeout`, default
1200 seconds, is the upper bound). When a switch fails, `last_error` carries a
short reason (the driver's last stderr line) until the next switch starts.
The dashboard checks Gufo's own readiness and model context before reporting
the selected size as active.

Return `422` with `{"detail":"..."}` for a size that is not in `profiles`, and
another non-2xx status with a `detail` when a switch is refused. The dashboard
passes `409` and `422` through and reports any other failure as `502`. It only
offers the sizes in `profiles`, and itself rejects anything outside 512 to
16777216 tokens before contacting the controller.
