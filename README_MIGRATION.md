# A SQUARE — Supabase migration package

This package was generated from the uploaded `a_square.db` and `app(8).py`.

## What was found in the uploaded SQLite database

| Table | Rows |
|---|---:|
| products | 8 |
| orders | 0 |
| subscribers | 0 |
| carts | 0 |
| wishlist | 0 |
| coupons | 1 |
| site_content | 18 |
| messages | 0 |

The database has eight tables. Product image values currently point to remote Unsplash URLs. There are no existing order, subscriber, cart, wishlist, or message records in this uploaded copy. All 18 site-content key/value records and the one coupon are included in the migration.

## 1. Back up your SQLite database

Keep `a_square.db` and a separate copy of it. Do not delete either until the deployed app has been tested.

## 2. Create the Supabase project

1. Create a Supabase project.
2. Open SQL Editor.
3. Run the complete contents of `supabase_schema.sql`.
4. Open **Connect** and select **Session pooler**. Copy its connection string.
   Streamlit Community Cloud may use IPv4-only networking; Supabase documents the shared session pooler as the IPv4-compatible option.
5. Replace the password placeholder in the connection string locally. URL-encode special characters in the password.

## 3. Run the migration on your Windows PC

Install Python packages:

```powershell
py -m pip install -r requirements.txt
```

Set the connection string only in the current PowerShell session:

```powershell
$env:SUPABASE_DB_URL = "PASTE_YOUR_PRIVATE_SESSION_POOLER_CONNECTION_STRING"
```

Run the importer from the folder containing `a_square.db`:

```powershell
py migrate_sqlite_to_supabase.py --sqlite .\a_square.db
```

The importer preserves all columns and primary keys, performs upserts, resets product/message identity sequences, and prints source/target counts. It does not delete SQLite data. Keep the target tables empty before the first import for the cleanest count comparison.

Remove the environment variable when finished:

```powershell
Remove-Item Env:SUPABASE_DB_URL
```

## 4. Configure Supabase Storage for product uploads

The current eight product images are remote URLs, so they do not need copying. For future admin uploads:

1. Supabase Dashboard -> Storage -> New bucket.
2. Bucket name: `product-images`.
3. Set the bucket to **Public** (public read is required for product image URLs).
4. Do not create a public upload policy. The app uploads from its Python server using the service-role key.
5. Keep `SUPABASE_SERVICE_ROLE_KEY` private in Streamlit secrets only.

The app deliberately does not delete remote images automatically, because an image may be reused by another product. Remove unused objects from Storage manually when appropriate.

## 5. Local app configuration

Copy `.streamlit/secrets.toml.example` to `.streamlit/secrets.toml`, then fill in:
- `SUPABASE_DB_URL`
- `SUPABASE_URL`
- `SUPABASE_SERVICE_ROLE_KEY`
- `ASQUARE_ADMIN_PASSWORD`

Never commit `.streamlit/secrets.toml`. The `.gitignore` in this package excludes it and local database files.

Run:

```powershell
py -m pip install -r requirements.txt
py -m streamlit run app.py
```

The patched `app.py` uses PostgreSQL, no longer creates or seeds SQLite on startup, replaces SQLite-only SQL, and sends newly uploaded product images to Supabase Storage.

## 6. Deploy to Streamlit Community Cloud

1. Push `app.py`, `requirements.txt`, and the migration/schema documentation to your GitHub repository. Do not push `a_square.db`, database backups, or `.streamlit/secrets.toml`.
2. Open https://share.streamlit.io/ -> Create app.
3. Select the repository, branch, and `app.py` entrypoint.
4. Open Advanced settings -> Secrets and paste the contents of your private `.streamlit/secrets.toml` (not the example file).
5. Deploy.

Streamlit docs: https://docs.streamlit.io/deploy/streamlit-community-cloud/deploy-your-app/secrets-management

## 7. Post-deployment tests

- Open the storefront and verify all 8 products load.
- Check homepage announcement, hero text, contact details, and About story.
- Test adding/removing a cart item and wishlist item.
- Test checkout using Cash on Delivery with a test order; verify stock changes.
- Log in to Admin and test product edit, coupon update, order status, and contact settings.
- Upload a new product image and confirm it still loads after app reboot.
- Confirm the order appears in Supabase `orders`.

## Important operational notes

- The existing app uses a shared browser session ID for carts and wishlists. This migration preserves that behavior; it does not add customer accounts.
- Existing order `items` are stored as JSON text and remain text to avoid changing their representation.
- The admin password is still the app's existing password-based gate. Use a strong value and do not share it.
- The app connects server-side using `SUPABASE_DB_URL`. Never put this URL or the service-role key in frontend code, a public GitHub file, or chat.
- The app uses a privileged server-side PostgreSQL connection. RLS is enabled on the tables to block ordinary Supabase Data API access; the server connection uses the private database credentials. Do not expose those credentials.
