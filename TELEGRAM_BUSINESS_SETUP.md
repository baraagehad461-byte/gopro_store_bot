# Telegram Business integration — GoPro Store

## What this change adds

- Receives Telegram Business connection updates and private text messages.
- Replies on behalf of the authorized GoPro Store Business account.
- Uses the current `store_data.json` product catalogue and customer-facing `retail_price` only.
- Shows existing package descriptions, features, duration and warranty when present.
- Adds a deep link to the existing GoPro Store product page.
- Sends a normal GoPro Store bot notification to the configured admin when a customer asks for a human.
- Does not create orders, accept payments, change prices, access order history, or modify the existing shop database.
- Ignores group chats, bot senders, messages sent by the connected account owner, slash commands, and messages from any unapproved Business connection.

## Required hosting environment variables

- `BOT_TOKEN`: a newly issued Telegram bot token. Do not put it in source code or commit it.
- `ADMIN_ID`: existing numeric GoPro Store admin Telegram user ID.
- `BUSINESS_OWNER_ID`: numeric Telegram user ID of the Business account that owns the store. Defaults to `ADMIN_ID`; set explicitly if they differ.
- `BUSINESS_AUTO_REPLY_ENABLED`: set to `true` to enable replies or `false` to pause them without removing the connection.

The app now requires `BOT_TOKEN` to be present in the hosting environment and will stop at startup with a clear error if it is missing.

## One-time Telegram setup

1. In Telegram, open `@BotFather` and send `/mybots`.
2. Select the existing GoPro Store bot.
3. Open **Bot Settings → Business Mode** and turn it on.
4. In the store owner's Telegram account, open **Settings → Telegram Business → Chatbots**.
5. Add `@gopro_store_bot`.
6. For the first test, select **Only Selected Chats** and choose a test conversation.
7. Enable **Reply to messages** only. This implementation does not need message-read, message-delete, or profile-edit permissions.
8. Save the connection.

Connect the Business account only after the new code is deployed. If the account was connected before this version was deployed, disconnect and reconnect it once so Telegram sends a fresh Business connection update.

## First test

From a second Telegram account, send these messages to the store owner's Business account:

- `السلام عليكم`
- `كانفا`
- `بكام جيميناي؟`
- `عايز أكلم موظف`

Expected behavior:

- Greeting gets a short welcome.
- Product questions show product description, available package labels, customer retail prices, and package details from the current store data.
- A product reply includes a button linking to the existing product page in the GoPro Store bot.
- A human request sends a notice to `ADMIN_ID` and tells the customer a team member will follow up in the Business chat.

The admin must have opened the normal GoPro Store bot at least once so Telegram allows the bot to send the admin notification.

## Runtime and data safety

- Business connection state is stored in `business_connection.json`, which is ignored by Git.
- No new SQLite tables or changes to existing orders, balances, products, supplier mappings, or customer records are made.
- Polling keeps the library's complete update-type list and includes Business updates.
- Replies are text-only in this first version and are rate-limited per chat.
- Only the account whose numeric ID matches `BUSINESS_OWNER_ID` is accepted.
- The customer-facing `retail_price` is shown; reseller and friend prices are never shown.
- Order lookup, automatic checkout, photo/voice understanding, and AI-generated answers are intentionally out of scope for this first safe version.

## Security action before deployment

A bot token was found embedded in the previous source file. Treat that token as exposed:

1. Revoke it and generate a new token using `@BotFather`.
2. Put the new token in the VPS hosting environment as `BOT_TOKEN`.
3. Confirm that the existing deployment has `ADMIN_ID` and any required `BUSINESS_OWNER_ID` environment variables.
4. Only then deploy this branch.

Never paste the new token into GitHub, source files, chat messages, or screenshots.
