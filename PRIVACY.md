# Privacy Policy

*Last updated: November 30, 2026*

Monica is a personal meal-planning tool run by one household for itself. It is
not a public service: the only Google account that signs in to it is the
account of the person who runs it. This policy describes what it does with
the data it can see.

## Google user data

**What Monica accesses.** Read-only access to Google Calendar
(`https://www.googleapis.com/auth/calendar.readonly`), limited in practice to
the calendars named in its configuration. It reads event titles, start and end
times, and whether an event is marked busy or free, for the three weeks either
side of the week being planned.

**How it is used.** Only to decide which evenings are free to cook and whether
the household is travelling that week. Nothing else.

**Where it goes.**

- Calendar data is processed in memory on the machine running Monica, and is
  not stored apart from the plan built from it.
- The plan may mention a trip by its calendar title (for example, "away over
  the shopping weekend (Portland)"). That plan is saved to the household's own
  Notion workspace and sent to the household's own Telegram chat.
- Calendar data is not sent to any AI model, advertiser, data broker or other
  third party, and is not used for advertising or to train models.

**Storage and security.** The Google sign-in token is stored in a local file
on the machine running Monica, readable only by its owner, and is never
committed to source control. Revoke access at any time at
<https://myaccount.google.com/permissions>; deleting the token file removes
Monica's copy.

Monica's use of information received from Google APIs adheres to the
[Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy),
including the Limited Use requirements.

## Other services

To plan meals, Monica also uses the household's own accounts with:

- **Notion**, for recipes, pantry, meal plans and grocery lists;
- **Telegram**, to send plans for approval and alerts;
- **NYT Cooking**, to read the household's own recipe notes;
- **Anthropic's Claude API**, to parse recipes and write a short explanation
  of the week's plan. Only recipe text is sent; calendar data is not.

Each of these is governed by its own provider's privacy policy.

## Contact

Questions about this policy: open an issue at
<https://github.com/cwah/monica-agent/issues>.
