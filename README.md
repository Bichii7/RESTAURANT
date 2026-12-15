# Restaurant Management System (online)

Orders and billing, cashier alerts, M-Pesa prompts, tables and reservations, menu, stock in/out, staff and sales reports.
GitHub holds the code, Streamlit Community Cloud runs it, and a Neon Postgres database keeps the data.

## 1. Put the code on GitHub
1. Sign in at https://github.com and create a new repository, for example `restaurant-system`. Private is best.
2. Choose **uploading an existing file** (or **Add file > Upload files**), drag in all the files from this folder and **Commit changes**.
3. Never upload `restaurant.db` or your real secrets.

## 2. Create the free database
1. Sign up at https://neon.com and create a project. Pick a US East region, close to where Streamlit runs apps.
2. Press **Connect** and copy the connection string (starts with `postgresql://`).

## 3. Run it
1. Go to https://share.streamlit.io and sign in with GitHub. Allow access to private repositories if asked.
2. **Create app**, pick your repository, branch `main`, main file `app.py`.
3. Open **Advanced settings** and paste into **Secrets**, with your own values:

       DATABASE_URL = "postgresql://...your Neon string..."
       MANAGER_PIN = "a 6 to 8 digit PIN of your own"

4. **Deploy**. You get a link ending in `.streamlit.app`.
5. Sign in with name **Manager** and that PIN.

## 4. On the phones
Open the link, then use the browser menu > **Add to Home screen**. Each person signs in with their name and PIN.
If staff are asked to request access, open the app's **Share** settings and make it public. Sign-in still protects it.

## Set up
- Staff: **Staff & Reports > Staff** (PINs are 6 to 8 digits online).
- M-Pesa: **Settings**. Test in sandbox mode before going Live.
- Restaurant name and VAT rate: the top of `app.py` (edit on GitHub; the app redeploys itself).
- The menu, stock and prices are sample data.

## Good to know
- Five wrong PINs lock an account for 15 minutes.
- The app sleeps after a quiet spell; open the link and wake it before opening time.
- Neon's free plan includes about 400 hours of database running time a month at the smallest size. Cashier screens keep it
  awake, so close them after hours. If the allowance runs out, the app cannot reach its data until the next month or an upgrade.
- The database holds your M-Pesa keys. Keep your Neon, Streamlit and GitHub logins safe.
- It needs internet. Keep a paper order pad for outages.
- Receipts are not KRA eTIMS tax invoices.
- Data from the PC version is not copied across; the online app starts fresh.

## Running on a PC instead
`pip install -r requirements.txt` then `streamlit run app.py`. With no `DATABASE_URL` it uses a local file; first PIN is 1234.
