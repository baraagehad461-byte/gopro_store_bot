            ---
trigger: always_on
description: Strictly protect production data files and existing store data from modification, deletion, reset, overwrite, or replacement without explicit user approval.
---

# Data Protection Rule

This rule applies automatically to all conversations and tasks in this project.

## Protected Files

The following production data files are strictly protected:

- `store_data.json`
- `admins.json`
- `resellers.json`
- `coupons.json`
- `user_roles.json`
- `shop_bot.sqlite3`

## Strict Prohibitions

- **Never** modify, delete, reset, overwrite, truncate, migrate destructively, or replace any of the protected files listed above — or any other existing production data — without the user's explicit approval.
- **Never** run scripts, commands, tests, or bot actions that write to, seed, reset, or alter these production files without explicit user approval.
- Always **preserve** all existing:
  - prices
  - products
  - subscriptions
  - merchants / resellers
  - admins
  - balances
  - permissions / roles
  - orders
  - coupons and settings

## Required Behavior

- Treat all protected files as **read-only** by default.
- If a task requires changing, migrating, or testing against any protected file or production data, stop and ask for explicit user approval first (or use isolated temporary/mock data outside these files when appropriate, after confirming if unsure).
