---
title: UI Consistency
include:
  - "src/**/*.svelte"
---

# UI consistency review

Review only the changed lines.

- Colours, spacing and type come from the shared web shell's `--suite-*` custom properties; no hard-coded colours.
- Use the shared shell and its components instead of rebuilding navigation, the app launcher or the account menu.
- WCAG 2.2 AA in light and dark: visible focus, labels that match the visible text, enough contrast.
- An error state shows the request ID.
