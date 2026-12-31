Hasiya Top Up Store

Deploy these four files: app.py, requirements.txt, Procfile, README_DEPLOY.txt.
The storefront page is inside app.py, so no other files are needed.

Environment variables (set them in your hosting panel, never in the code):
  MONGODB_URI         MongoDB connection string (mongodb+srv://USER:PASSWORD@...)
  MONGODB_DB          database name, default hasiya
  ADMIN_USER          admin login username
  ADMIN_PASS          admin login password
  SECRET_KEY          long random text (keeps logins valid after restart)
  UCBOT_TOKEN         your UcBot API token (UUID), from the Telegram admin
  SHELL_USERNAME      your SG shell username
  SHELL_PASSWORD      your SG shell password
  SHELL_AUTOCODE      your SG shell auth string
  UCBOT_SHELL_CODE    optional, default lksgshell (SG shell -> SG UID)
  UCBOT_PLAYER_PATH   optional, player lookup endpoint path from the UcBot docs (e.g. /api/...).
                      Leave empty until you have it. Without it, the ID check shows the ID only
                      but not the name, level or Level Up Pass status.

Storefront
  - The ID check is on the store page only. It shows the Player ID, name, ID status (valid or not),
    and in-game status. Name and in-game status need UCBOT_PLAYER_PATH to be set.
  - Prices are visible to everyone. Buy opens the checkout below the item.
  - Level Up Pass items: if the lookup confirms the pass, the item unlocks. If not, the checkout asks
    the player to tick "This player has the Level Up Pass".
  - Pay from wallet shows a loading screen for a few seconds, then "Product purchased" and the invoice.
  - Invoices are listed under "My invoices" for each customer or seller. Each invoice has a
    Download PDF button (order ID, invoice number, transaction ID, payment details).
  - There is no sign-up. The admin creates each seller account.
  - A top-up that UcBot declines is refunded. The invoice and Discord notice show the reason UcBot gave.
  - Player name: UcBot has no pre-purchase lookup in its docs. The name appears after the top-up.

Admin panel (log in with ADMIN_USER / ADMIN_PASS)
  - The ☰ button at the top-right always opens the full menu: Store, Admin panel, Prices, Maintenance ON/OFF,
    Create seller account, Status, Test API, Logout. Every admin page also has "← Back to store".
  - Create account: makes a seller login. Any username and any password. Usernames must be unique.
  - Old customer accounts are changed to seller automatically on startup.
  - The admin has a wallet too. Top it up from the Accounts tab (enter the admin username), then the admin can buy
    like a customer. The admin's invoices appear under My invoices.
  - Admin panel tabs: Accounts, Products, Invoices, Settings.
  - Settings: Maintenance on/off. When on, sellers can't buy, but the ID check still works.
  - Settings: Discord notifications link. All updates go there: completed top-ups (with the invoice PDF),
    refunds, new accounts, role and wallet changes, product edits, and maintenance on/off.
  - Status: UcBot account, credits left and used this month, expiry, and store totals.
  - Test API: checks the Discord link, sends a test message, checks the UcBot token, and checks
    the player lookup. "Received" means Discord accepted the message.
  - Backup: download a JSON backup of all MongoDB collections, or restore one. Restore adds or updates data and deletes nothing.

Top-up behaviour
  - The wallet is charged first, then the top-up is sent to UcBot (/topup-sync).
  - If UcBot declines it, the wallet is refunded and the invoice shows "refunded" with the reason.
  - The game name and transaction ID are saved on each completed invoice.

Products and prices
  - Default prices come from the screenshots for memberships and diamonds.
  - EVO Wallet and Level Up Pass have no prices yet. Set them in the admin panel.
    They show "Not available" until a price above 0 is set.

Notes
  - Keep the UcBot token, shell password and MongoDB password private. They are never shown in the admin panel.
  - Restart or redeploy the app after changing environment variables.
