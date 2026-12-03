# TODO

- [ ] **Move the Google integration to Google's MCP servers — before 2027-02-01.**
  Calendar is currently read through `googleapiclient` behind the calendar
  Protocol (`integrations/protocols.py`), so the swap should stay inside the
  adapter. Keep the existing behaviour: `shows_as_free` events kept for travel
  detection, the ±3-week read window, and local-naive time normalisation.
  Guide: https://developers.google.com/workspace/guides/configure-mcp-servers
  (Calendar specifics: https://developers.google.com/workspace/calendar/api/guides/configure-mcp-server)

  Deadline source: not found in either guide (no deprecation mentioned as of
  2026-11-30). Link the announcement here once found.

  **Today's setup (the current client, for reference):** a *Desktop app* OAuth
  client saved as `credentials.json`, signed in once via `InstalledAppFlow` to
  write `token.json`, scope `calendar.readonly` only. Leave both untouched until
  the MCP path works — the live runner depends on them.

  **Cloud console steps** (new project `extreme-arch-516404-v5`; the old client
  is in `monica-agent-511105`):
  - [x] Enable the Calendar MCP API `calendarmcp.googleapis.com` and the
        Calendar API `calendar-json.googleapis.com` in the new project.
  - [x] Create a **new** OAuth client rather than modifying the existing one —
        the guide says to keep a separate client when the old one still serves
        non-agent use, which it does until the switch. Done 2026-11-30:
        Desktop app via personal-mode quick setup, which created the new
        project above.
        - Prefer **Desktop app** via the guide's "personal mode" quick setup:
          Monica is its own local MCP client, not one of the listed hosts, and
          runs unattended. A *Web application* client needs a redirect URI per
          host and `access_type=offline` or it re-prompts hourly.
  - [x] Tick **"Use this client for an AI-powered agent"** on the new client
        (Google Auth Platform → Clients). Required for any client calling MCP.
  - [x] Consent screen (manual path only; quick setup skips it): Audience
        Internal if available, else External + add yourself as a test user.
        External + *Testing* is what makes refresh tokens die after 7 days —
        publish the app to avoid that. Confirmed 2026-11-30 in the new project:
        both APIs on, agent setting ticked, app not in Testing.
  - [ ] Scopes the guide lists: `calendar.calendarlist.readonly`,
        `calendar.events.readonly`, `calendar.events.freebusy`, `calendar.events`.
        The last is read-write; Monica only reads, so try without it first.
  - [x] Download the new client JSON as `credentials-mcp.json` (gitignored via
        `credentials*.json`; tokens via `token*.json`).

  **Probe results, 2026-11-30** (read-only, raw JSON-RPC over httpx, scopes
  `calendar.calendarlist.readonly` + `calendar.events.readonly`, token in
  `token-mcp.json`; window 2026-11-09 → 2026-12-28, compared with the REST API):
  - Auth works: Desktop client + `InstalledAppFlow` sign-in, plain bearer token.
  - **`Trips` (the TripIt ICS subscription) returns 0 events vs 9 via REST —
    no error.** Same with every `eventType` requested. Travel detection would
    silently see no trips. **Blocker.**
  - **Events are withheld pending human approval.** `Family Shared Events`: 19
    of 25 returned; the 6 missing (a medical visit, social plans, opaque and
    transparent alike) are dropped from `list_events` without any signal.
    `get_event` on one says it "requires user confirmation… Use a client that
    supports form elicitation". An unattended runner can't answer that.
    `/mcp/v1self` exists for Calendar but returns the same 19. **Blocker.**
  - `list_calendars` omits shared (`Finn`, writer access) and subscribed
    (`Trips`) calendars; reading by ID works for `Finn` (75/75 events). Name →
    ID resolution would need another source.
  - `transparency` is returned when set, so `shows_as_free` could still be
    computed for events that come back.
  - Next: find out whether elicitation approvals can be saved for an
    unattended client (the overview says saved approvals expire after 90
    days) and whether subscribed calendars are supported at all. Until both
    are answered, the REST path stays.

  **Code, afterwards:**
  - [ ] Endpoint `https://calendarmcp.googleapis.com/mcp/v1`, Streamable HTTP.
        Tools include `list_calendars`, `list_events`, `search_events`.
  - [ ] Check `list_events` returns transparent ("show as free") all-day events
        and lets us read ±3 weeks — travel detection breaks without both.
  - [ ] New adapter behind the calendar Protocol; new `.env` paths; extend
        `health.py` so `check_health.py` covers it; update `scripts/README.md`.
  - [ ] Retire `credentials.json`/`token.json` and the old client only after the
        runner has gone a full week on MCP. The old project
        `monica-agent-511105` can then be shut down entirely.

- [ ] **Better cuisine guessing for imported recipes.**
  A dry run over the 34 On Rotation recipes not yet in Monica (2026-12-02):
  **21 land as cuisine "other"**, including obvious ones (Ginger-Scallion
  Steamed Fish, Stir-Fried Cumin Green Beans and Chicken, Seared Orange Chicken
  and Broccoli). NYT's API tags cuisine on only 1 of those 21 ("Chinese
  American", now mapped), so the source will not fix it. This matters:
  "other" loses the household's cuisine preference in scoring. The
  `infer_cuisine` docstring records 22 earlier imports that were eligible but
  never chosen for exactly this reason. PDF imports share the gap.

  Today `infer_cuisine(title, url)` in `src/monica/ingredients.py` matches dish
  names, then falls back to the domain. Options, cheapest first:
  - **More name markers** (stir-fry, ginger-scallion, harissa, chimichurri,
    orzo...). Deterministic and testable, but a whack-a-mole list.
  - **Ingredient signals**: fish sauce, gochujang, doubanjiang, soy + ginger +
    scallion, garam masala, harissa, etc. Ingredients are already parsed, and
    they are a better signal than the title.
  - **LLM classification at import**, constrained to the `Cuisine` enum and
    shown in the Save preview. This fits the rule in `CLAUDE.md`: the LLM
    only does jobs where a wrong answer is visible and can be fixed.
  - **A Claude Code skill** (`.claude/skills/`) for a backfill pass: go
    through the library's "other" recipes, propose a cuisine for each with a
    reason, write the confirmed ones to Notion. Worth it if the pass has to be
    repeated (after a batch import, say). If it's only needed once, a script
    is enough.

  Whichever is chosen: run `scripts/evaluate.py 8` before and after and read
  the exclusion reasons, as `CLAUDE.md` requires for anything touching
  scoring, then backfill the existing "other" recipes in Notion.
