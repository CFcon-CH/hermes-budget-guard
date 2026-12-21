# Hermes Budget Guard

A Hermes Agent plugin that reads subscription quota from the core usage cache and sends new build work to the first configured runtime with quota to spare. It never moves a running job or a review. `budget_status` explains what the current process can see without requesting a refresh.

## Before you install

- Use Hermes Agent 1.0.6 and Python 3.11–3.14. Re-run the native probe before upgrading Hermes. The plugin targets the **in-process** runtime: it needs the dispatcher's own usage cache and board connection. We do not recommend relaxing plugin isolation for an entire profile without assessing the other plugins installed there.
- The plugin imports private `agent.account_usage_cache`, `hermes_cli.kanban_db` and `hermes_cli.kanban_db_connect` APIs. The validator reports these imports. That warning is expected for this local plugin, not a claim of public catalog compatibility.
- A dispatcher can read the authenticated usage slots available in **its own** profile/process, not the accounts of other agents. Use only accounts whose quotas actually apply to the profiles mapped to each runtime. Configure a single authoritative dispatcher per board, and use the same provider and quota policy settings in the dispatcher and workers. A provider slug does not verify that two profiles use the same account.

## Set it up

Place the plugin in the user-plugin directory of each profile whose tools you want to route, and in the dispatcher profile for board scanning. Enable `hermes-budget-guard` in `plugins.enabled`, set `plugins.isolation: in_process` if appropriate, and enable the `budget-guard` toolset where needed. If the host defers tools through tool search, search for `budget_status`. Start with one test board and verify the readings before enabling fallbacks more widely.

## Configuration

Settings go under `plugins.entries.hermes-budget-guard.settings`. All profile/advisor IDs below are placeholders; substitute real profile IDs and valid delegation option values. The Claude provider slug is the real DirectSDK provider identifier, not a credential.

```yaml
plugins:
  entries:
    hermes-budget-guard:
      settings:
        enabled_boards: [example-board]
        forecast_mode: warn
        credits_mode: {codex: never, claude: never}
        credits_reserve: 5000
        review_patterns: ['^\s*review\b', '^\s*zweitmeinung\b', '^\s*second opinion\b']
        profiles:
          example-builder-a: codex
          example-builder-b: claude
          example-local: local
          example-advisor-a: claude
          example-advisor-b: codex
        providers:
          codex: openai-codex
          claude: claude-subscription-directsdk-experimental
        fallback:
          codex: [example-builder-b, example-local]
          claude: [example-local]
        hub_profile: example-hub
        reserved_profiles: [example-reviewer]
        profile_models:
          example-advisor-a: fable
        advisor_parameter: option
        advisor_reroute:
          claude:
            example-advisor-a: example-advisor-b
```

`profiles`, `profile_models`, `fallback`, `reserved_profiles`, `advisor_reroute` and `enabled_boards` default to empty. An empty board list means all boards. The default hub is `default`; the default provider map only includes Codex. Advisor options must be recognized by the delegation backend. For Kanban routing, an advisor replacement must also be mapped to a healthy runtime, like any other fallback.

`thresholds` defaults to `watch: 60`, `warn: 75`, `critical: 90`, `exhausted: 100` percent used. Supply all four, strictly increasing. `hysteresis_percent` defaults to 2 points. `window_lengths` defaults to 18,000 seconds for `session` / `current session`, and 604,800 for `weekly` / `current week` / `week`; `… week` uses the `week` default if no exact key exists. `evaluate_every_seconds` defaults to 60 per board, `refresh_min_seconds` to 300 per provider. `notice_title` defaults to `Budget: {runtime} {state}, {left} % {window} left, reset {reset_local}`. Unknown values or invalid setting types use defaults where possible and appear in status warnings.

`forecast_mode` accepts `warn` (default) or `raise`. `review_patterns` is a list of case-insensitive regular expressions; the example shows the defaults. A custom list replaces those defaults, and an empty list disables text recognition only. An invalid mode or pattern list falls back to its default and is reported by `budget_status`.

`credits_mode` maps each runtime to `never` (default), `use`, or `reserve`. `credits_reserve` defaults to `5000` and accepts a finite, nonnegative number. Invalid values fall back to the defaults and produce a status warning. Only Codex supports credit-aware routing; Claude spend data is display-only in every mode.

## Behaviour

- The worst account window sets the runtime state. A model window can raise severity only for matching configured profiles or advisors. The runtime entry shows account state, with effective profile states under `profiles`. `profile_details` gives each profile's effective model (`null` without a `profile_models` entry) and `resets_at`: the latest reset of the profile's relevant `critical` or `exhausted` windows, or `null` when none limits it or one of their resets is unknown. Local runtimes always read `ok`.
- A window projected to fill by reset adds a UTC warning to `budget_status`, affected build cards and the runtime's notice, even when the measured state is `ok`. In `warn` mode it never raises the state; `raise` restores the one-level increase in reported severity. A reset at or before the current time cannot trigger a forecast. Forecast-only changes can refresh a notice without starting a new move episode.
- Only measured consumption at or above the `critical` threshold (90% by default, `exhausted` at 100%) permits a reroute, even in `raise` mode. Hysteresis affects reported severity, not that routing threshold. Unmapped or protected profiles do not move. Unknown usage or no healthy fallback leaves the original assignment and adds an explanation to new cards. Neither caller-supplied model/provider pins nor card overrides are rewritten: a pin can still force the original runtime despite the assignee change.
- Credit routing requires a fresh, measured 100% subscription window, `has_credits` and no overage stop. An unlimited balance qualifies; a finite balance must be **strictly above** the reserve. `never` displays credits without changing any routing. `use` reports `on_credits`, keeps work on the source and makes it eligible as a normal fallback target. `reserve` tries healthy alternatives first. If none qualifies, it keeps the source when it has usable reserved credits, or takes the first otherwise-eligible reserved-credit target. In `reserve`, status still shows subscription exhaustion; the routing choice depends on which alternatives are available for the card.
- Credit figures are separate for each runtime in `budget_status` and on its notice at creation time. Codex shows credit flags, a decimal balance string, and approximate local and cloud message ranges when supplied. Claude shows only structured extra usage or spend fields retained by its provider; spend amounts carry minor units and an exponent. Nothing is summed across runtimes. Missing or malformed credit data produces a warning and never enables credit routing.
- `kanban_request_review` and native `review` cards are never changed. For a separate review card, a title matching `review_patterns` is sufficient. With a parent dependency, a matching body also qualifies. The assignee is never changed. On create, the guard adds `review work, not rerouted` only for mapped, unprotected profiles at a measured routing limit. The board scan can also add this comment when it checks a forecast-warned profile. For any linked build card, all known parent-assignee runtimes are excluded from fallback targets. Include the parent in `kanban_create.parents` or use a matching title at creation: a later `kanban_link` is visible on the next board scan but cannot protect an earlier create call retroactively.
- The tool hook supports `kanban_create` and the configured Claude advisor option on `delegate_task`. CLI and Dashboard create/assign actions bypass the tool hook. The board scan only moves cards still `ready` with their original assignee and no claim; it rereads review signals and dependencies under the same write lock as the assignment. The tick runs **after** the dispatcher spawns work, so a card started in that tick runs to completion. Move comments prevent duplicate moves per episode and returns to previously visited profiles.
- The board keeps one managed notice per runtime for the highest relevant severity and retires it on recovery if its initial block still holds. New notices are assigned to the hub with a native sticky `blocked` status: neither triage specification nor automatic dispatch can start them, even with a dispatcher default assignee. **Do not unblock or promote these notices.** The guard leaves notices with a later status change, reassignment or run alone, even if they return to `blocked`. Comments alone do not affect retirement. Future transitions still produce their own notices. When upgrading from a version that created triage notices, manually archive those old notices before resuming automatic triage; the new plugin does not relabel existing cards. No subscriptions or Desktop notifications are created.
- A missing, stale or unavailable snapshot is immediately `unknown` for routing. The last known notice episode is held for less than 15 minutes from its last known evaluation, even across dispatcher restarts. At or after that deadline, the next tick retires the managed notice and opens one `unknown` notice. Unusable data (for example, an invalid percentage) can cause this transition immediately, without a grace period.

## Privacy and data flow

No plugin-owned network calls, secret configuration or credential-store reads. Only a tick can schedule the **Hermes Core** asynchronous refresh: when a reading is missing or unavailable, or when its age reaches `refresh_min_seconds`, subject to the same minimum interval between attempts. Keep that interval and the tick cadence below the core's 15-minute staleness limit to allow room for proactive refresh. Core handles credentials, provider calls and backoff; Claude's provider may run its CLI. The plugin does not reset quota; provider-reported resets are timestamps only.

Each board stores the latest evaluated runtime/window readings, allowlisted credit fields and notice episodes. Tool hooks read the selected board in read-only mode with no SQLite lock wait and ignore board evaluations or usable source windows older than 15 minutes. If a matching reading is missing, the hook uses its process-local cache or reports `unknown`. `budget_status` remains a view of the process-local cache. The board and status output omit credentials, raw payloads, identities, provider detail text and endpoints.

## Troubleshooting

- **Unknown:** Check the provider slug, operator profile, cache process, staleness and `budget_status` warnings. Allow a tick for refresh and another for evaluation. A `cached_account_usage` call in a CLI process does not warm a gateway's cache.
- **Claude DirectSDK:** Some releases omit structured provenance from the snapshot. When present, `limits[].kind=weekly_scoped` and the model identify scoped windows. With no raw payload, native model scope or a DirectSDK `<Model> week` label supplies that boundary. Explicitly identifiable legacy fallback and out-of-range percentages return `unknown`; no percentages are rescaled. When the provider omits provenance, its modern and legacy account-wide readings cannot always be distinguished. Verify an unexpected 100% against the provider UI before using the reading for operational decisions.
- **No reroute:** Check `enabled_boards`, whether the target is mapped and healthy, whether the source is protected or pinned, and whether the dispatcher already claimed the card.

## Tests and license

```shell
python -m pip install coverage==7.18.0
python -B -m coverage run -m unittest discover -s tests -v
python -B -m coverage report
python -B -m coverage xml -o coverage.xml
```

The unit suite requires only the standard library. `tests/native_hermes_106.py --hermes-src PATH` is a separate offline probe for a prepared Hermes 1.0.6 interpreter. Pass `--site-packages PATH` when using the Windows Store payload with a separate matching interpreter. See [M0](docs/m0.md) for the evidence and its limits.

MIT, see [LICENSE](LICENSE). Not affiliated with or endorsed by Nous Research.
