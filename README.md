# Restaurant Manager (web app)

Orders and billing, cashier alerts, tables and reservations, menu, stock in/out, recipes, staff and sales reports.

It runs as a normal web page on **GitHub Pages** and keeps its data in **Supabase**, in a section called `restaurant`
(separate from the farm and StayLedger data). Staff sign in with a **name and PIN**.

Live link: https://bichii7.github.io/RESTAURANT/

## Files

| File | What it is |
|---|---|
| `index.html` | The whole app |
| `setup.sql` | Database functions for Supabase. Safe to run again. It deletes nothing |
| `manifest.webmanifest`, `sw.js`, `*.png` | Make it installable on a phone |
| `app.py`, `db.py`, `mpesa.py`, `requirements.txt` | The old Streamlit version. Not used by the web app. Delete them once you no longer need them |

## Roles

| | Waiter | Cashier | Manager |
|---|---|---|---|
| Take orders, tables, reservations | Yes | Yes | Yes |
| Confirm payment, cancel orders, receipts | No | Yes | Yes |
| Cashier alerts | No | Yes | Yes |
| Menu, stock, recipes, reports, staff, settings | No | No | Yes |

## Set up (once)

1. Run `setup.sql` in Supabase (SQL Editor) **in the farm project**. It only adds functions and a sessions table to the `restaurant` section.
2. GitHub: **Settings > Pages > Deploy from a branch > `main` > `/ (root)`**.
3. Open the link, sign in as **Manager** with your existing PIN, and add your staff under **Staff & Reports > Staff**.
4. On each phone, open the link in Chrome and tap **Install app** (or the browser menu > **Add to Home screen**).

## Good to know

- Existing staff PINs from the Streamlit app keep working. Each one is upgraded to a stronger format the first time that person signs in.
- PINs are 6 to 8 digits. Five wrong PINs lock that person for 15 minutes.
- Signed-in staff stay signed in for 12 hours after their last activity.
- Cashier and manager screens check for new orders every 8 seconds and beep. Tap anywhere once after opening the app so the phone allows sound.
- Phone M-Pesa prompts are not part of this version. The customer pays to your till or paybill and the cashier types the M-Pesa code from the SMS.
- Receipts are not KRA eTIMS tax invoices.
- It needs internet. Keep a paper order pad for outages.
- Change the colours at the top of the `<style>` block in `index.html`. Replace the `icon-*.png` files to change the logo.
