# WoW: Forever API notes

**Status: not yet probed.** No credentials have been supplied yet, so nothing below is verified.
Run `.venv/bin/ah probe` once `.env` exists; this file will then be rewritten from `docs/probe_report.json`.

Assumptions the code currently makes (from the brief, all tolerant of variation):
- OAuth client credentials at `https://oauth.battle.net/token`; API host `https://eu.api.blizzard.com`.
- Namespaces `dynamic-forever-eu` (auctions) and `static-forever-eu` (items).
- `/data/wow/ruleset/index` → `{"rulesets": [{"id", "name"}]}`.
- `/data/wow/ruleset/{id}/auctions/` → `{"auctions": [{"id", "name"}]}` (house index).
- `/data/wow/ruleset/{id}/auctions/{houseId}` → `{"auctions": [{"id", "item": {"id", ...}, "bid", "buyout", "quantity", "time_left"}]}`.
