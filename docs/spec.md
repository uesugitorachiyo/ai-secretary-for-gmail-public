# Architecture

AI Secretary for Gmail runs for one Gmail account. An Apps Script worker reads mail within the configured scope and labels threads by case. It keeps a reply list and run log in a Google spreadsheet. Optional attachments and case cards are stored in Google Drive.

The Python tools support on-demand case briefs, case cards, and editable reply drafts. Draft creation checks its intended Gmail account, conversation and recipient. The owner sends each final reply from Gmail.

The worker can post reminders to an authorized audience. The [notification routing specification](notification-routing-spec.md) defines audience membership, case grants, the single selected route, durable delivery tracking and handling of unknown outcomes. Follow the [operator guide](notification-routing-operator.md) before enabling delivery.
