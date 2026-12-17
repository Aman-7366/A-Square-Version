# A SQUARE app update

## Files

- `app.py` — updated Streamlit storefront and admin app.
- `account_schema_migration.sql` — explicit one-time database migration for customer accounts, sessions, password resets, and order-cancellation fields.
- `requirements.txt` — Python dependencies.

## Preserved app features

- Dark A SQUARE storefront identity, responsive product/category cards, product image gallery, search suggestions, filters and sorting.
- Product catalogue, product details, sizes/colours, stock checks, wishlist and guest/customer carts.
- Coupon calculation, shipping calculation, COD checkout and order confirmation.
- Customer signup/login, password hashing, failed-login lockout, email-code password recovery, profile editing and avatar uploads.
- Customer order history, order tracking, customer cancellation and stock restoration.
- Admin overview, product create/edit/hide/delete, Supabase Storage uploads, order management, coupons, homepage/contact content and customer list/password reset.
- Supabase PostgreSQL connection pool and Supabase Storage integration.

## Database changes

The existing base tables remain the app's source of truth: `products`, `orders`, `subscribers`, `carts`, `wishlist`, `coupons`, `site_content`, and `messages`.

The current app also needs account-related objects that are not part of the original base schema:

- New tables: `customers`, `auth_sessions`, `login_attempts`, `password_resets`.
- New `orders` columns: `customer_id`, `cancel_reason`, `cancelled_at`.
- New `customers` column: `avatar_url`.
- RLS enabled on the four account tables.

**Important:** `app.py` no longer runs DDL automatically. Run `account_schema_migration.sql` once in the Supabase SQL Editor before deploying this app. It uses `IF NOT EXISTS` for repeatability and does not delete or rewrite existing rows.

The existing `product-images` Storage bucket is reused for product photos and customer avatars. It must be configured for public image reads; keep `SUPABASE_SERVICE_ROLE_KEY` private in Streamlit secrets.

## Secrets

Configure these in `.streamlit/secrets.toml` locally and in Streamlit Community Cloud -> App settings -> Secrets:

```toml
SUPABASE_DB_URL = "YOUR_PRIVATE_POSTGRES_CONNECTION_STRING"
SUPABASE_URL = "YOUR_SUPABASE_PROJECT_URL"
SUPABASE_SERVICE_ROLE_KEY = "YOUR_SERVICE_ROLE_KEY"
ASQUARE_ADMIN_ID = "admin"
ASQUARE_ADMIN_PASSWORD = "SET_A_LONG_UNIQUE_ADMIN_PASSWORD"

# Optional email password-reset settings
SMTP_HOST = ""
SMTP_PORT = "587"
SMTP_USER = ""
SMTP_PASSWORD = ""
SMTP_FROM = ""
```

Never commit real secrets or paste them into public chats or repositories.

## Dependencies

See `requirements.txt`. The app uses Streamlit, pandas, psycopg2 and the Supabase Python client.

## Run locally

From the project folder:

```powershell
py -m pip install -r requirements.txt
py -m streamlit run app.py
```

Keep the existing `assets/` folder alongside `app.py`; it contains the logo, favicon and category assets.

## Payment status

Cash on Delivery is the only active checkout method in this version. UPI/online payment remains intentionally blocked until a payment gateway is connected and its server-side order verification/webhook flow is implemented. Do not advertise UPI as available yet.

## Validation performed here

- Python compilation (`py_compile`) passed.
- Full source parsed successfully as Python.
- A live Streamlit/Supabase run was not possible in this environment because Streamlit, psycopg2, Supabase credentials and the user's database connection are not available here. Test the migration and app in a staging Supabase project before production.

## Security item still requiring deployment work

The app's cart/session identifier is still present in the URL because the current navigation and guest-cart implementation uses it. It is rotated when a customer or admin signs in, which mitigates session fixation, but it is not a substitute for an HttpOnly, Secure, SameSite authentication cookie. Before handling real customer accounts/payments at scale, move authenticated session credentials out of query parameters using a cookie-capable hosting/session layer. Do not share authenticated URLs.
