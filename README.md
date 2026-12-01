# AI Secretary for Gmail

An experimental, self-hosted assistant for one Gmail account. It groups enrolled mail by case, keeps a reply list in Google Sheets, and can send reminders to a configured Slack channel. The optional agent tools can prepare editable Gmail drafts. You review and send replies in Gmail.

## Try it with fictional data

From the repository root, run the Python and Apps Script tests:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install pytest
python -B -m pytest -q
node --test apps-script/worker/worker.test.cjs
```

The default suites use fictional mail and simulated services. Tests that invoke the authenticated GWS CLI are disabled by default. The [command reference](docs/command-reference.md) has fictional walkthroughs for a morning brief, a case card, and reply previews. Some walkthroughs use a signed-in agent CLI and macOS PDFKit.

## Configure your own installation

Start with the [setup guide](docs/handoff.md) and [Apps Script configuration](apps-script/worker/README.md). Use a test mailbox with fictional mail first. Keep credentials, private configuration, and output outside this repository. Before using real mail, review the Google scopes, any request sent to the classification provider, and the disclosure allowed for each notification audience.

Use the [notification operator guide](docs/notification-routing-operator.md) to enroll writers, grant cases to an audience, select a private Slack destination, and pause or resume reminders. Each audience has one primary destination or Off. The guide covers pending deliveries, uncertain outcomes, and the external qualification needed for a new provider or destination.

## Localization

Implementation and test code use English. Japanese translations and language patterns live in `okf_memory/locales/ja.json` and `apps-script/worker/JapaneseTranslations.gs`. The worker translation file is part of the Apps Script project. The offline tests use fictional examples from `fixtures/locales/ja.json`.

## Design

- [Architecture](docs/spec.md)
- [Notification routing specification](docs/notification-routing-spec.md) and [design](docs/notification-routing-design.md)
- [Notification routing implementation plan](docs/notification-routing-plan.md)

Licensed under the [Apache License, Version 2.0](LICENSE).
