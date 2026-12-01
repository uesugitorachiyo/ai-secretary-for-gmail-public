# Implementation and verification

Use the [setup guide](handoff.md) for a new installation and the [Apps Script configuration](../apps-script/worker/README.md) for its runtime settings. Use the bundled fixtures and the default test suites before connecting services. Configure private data and credentials outside the checkout.

For selectable notifications, use the [implementation plan](notification-routing-plan.md) for the design and acceptance cases, and the [operator guide](notification-routing-operator.md) for rollout and recovery. Qualify the exact destination and recipient scope before enabling delivery. An offline adapter test establishes local behavior. A scheduled message observed in the intended destination establishes delivery for that installation.
