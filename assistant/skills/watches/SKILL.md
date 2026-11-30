---
name: watches
description: Compile a monitoring request into a validated watch spec and enable it. Use when the user asks to watch a price, discount, release, feed, page, or event and notify them when a condition is met.
surfaces: zeroclaw, t3
always: true
---

# Watches

Prefer official RSS/JSON/ICS feeds over scraping. A watch is deterministic; do
not poll with a model.

## Spec

```json
{
  "id": "kebab-case",
  "enabled": true,
  "source": {"type": "rss|json|http|ics", "url": "https://...", "headers": {}},
  "extract": {"type": "json|regex|ics", "path": "items", "field": "price"},
  "condition": {"operator": "lt|lte|gt|gte|contains|not_contains|changed", "value": 5000},
  "schedule_minutes": 30,
  "cooldown_minutes": 360,
  "runner": "local|t3",
  "message": "{title} — {price} kr\n{link}"
}
```

- `changed` alerts on a new item. Use it for feeds and releases.
- `lt`/`lte`/`gt`/`gte` compare a numeric field. Use `field` for JSON arrays.
- `contains`/`not_contains` match text.
- `schedule_minutes` must be at least 5; `cooldown_minutes` at least 30.
- `message` supports `{title}`, `{link}`, `{text}`, `{value}`, `{price}`.

## Steps

1. Check `state/watches.json` for a duplicate. If it exists, offer to update it.
2. Compile one spec. Never invent a URL, selector, or API field. If the source
   cannot be inferred, state the missing URL in one line.
3. Validate the spec and state what will be checked, how often, and the exact
   alert condition.
4. If the source needs login, JavaScript, or anti-bot handling, set
   `runner: "t3"` and delegate a scraper to T3. The scraper writes JSON to the
   assistant outbox; the sentinel forwards it. Do not install a browser on the
   free VM.
5. Save immediately and report the spec.
6. If a watch fails three times, report it and back off; do not let it die
   silently.
