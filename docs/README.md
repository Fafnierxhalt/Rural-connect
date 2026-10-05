# RuralConnect — Idea Lab Prototype

A college-project prototype for integrating payments and logistics for rural entrepreneurs.

## Features
- Seller dashboard
- Product management
- Customer shopping flow
- UPI/Card/COD demo payment states
- Automatic order-payment linking
- Shipment creation with tracking ID
- Shipment status updates
- Order API endpoint for future mobile/app integration
- SQLite database
- **Website ↔ Payments & Logistics API integration** — both services share one live database
- Live updates: changes from either service appear on open pages instantly
- Shared activity log showing who changed what (website, Logistics API, or an outside app)
- Cash on Delivery orders can ship, and are marked Paid automatically when delivered
- **Customer order tracking** (`/track`): look up an order by tracking ID or order number and watch the
  delivery move on a live map; checkout ends on an "Order confirmed" page with a shareable tracking link
- **Payment step at checkout**: a short, clearly-labelled demo of UPI (QR), Card and Cash on Delivery
- **Seller tools**: "Needs attention" action center (ready to ship, cash to collect, low stock),
  notifications panel, new phone/walk-in orders, product edit + one-click restock, CSV export, table paging
- **Load sample orders** on an empty dashboard, so a fresh deploy has data to demo
- Works on phones (tables turn into cards), in dark mode, and in English, Hindi and Marathi

## Run everything with one command (recommended)

From the project folder:

```
python3 python/start.py
```

This starts the website (Flask, http://127.0.0.1:5000) and the Payments & Logistics API
(Node, http://127.0.0.1:4000) together. Press Ctrl+C once to stop both.

Needs Python with Flask and Node.js 22.13 or newer. First time only:

```
python3 -m venv .venv && .venv/bin/pip install -r python/requirements.txt
```

The API's packages (`node/node_modules`) install by themselves on the first run.
If Node isn't installed, only the website starts — it keeps working on its own.

Tip: on macOS, AirPlay Receiver can occupy port 5000. Use another port with
`FLASK_PORT=5050 python3 python/start.py`.

## Run the services separately

1. Open this folder in VS Code and open a Terminal.
2. Create and activate a virtual environment:
   `python3 -m venv venv` then `source venv/bin/activate`
3. Install dependencies:
   `pip install -r python/requirements.txt`
4. Start the website:
   `python3 python/app.py` → http://127.0.0.1:5000
5. In a second terminal, start the API:
   `cd node && npm install && npm start` → http://127.0.0.1:4000

## Deploy to Render

The project includes a `Dockerfile` and a `render.yaml` Blueprint (both at the top level). Both services run in one
Render web service, because they share one SQLite file.

1. Put the project on GitHub: create a repository, choose **uploading an existing file**,
   and drag in everything inside this project folder (`Dockerfile`, `render.yaml`, `css`, `docs`,
   `html`, `node`, `python`, `sql`) — the repository's top level should show exactly these.
   Leave out `rural_connect.db` — it's your local data, and Render makes its own.
2. In Render, choose **New → Blueprint**, pick the repository, and click **Apply**.
3. Open `https://<your-service>.onrender.com`.

On Render the website listens on `$PORT` (gunicorn) and the Node API stays private on
`127.0.0.1:4000`. Outside clients reach the API through the website at
`https://<your-service>.onrender.com/logistics-api/api/...`.

Free plan notes: the service sleeps after 15 idle minutes (the first visit after that takes
about a minute), and the database starts fresh with the 8 demo products after every deploy,
restart or sleep — use **Load sample orders** on the dashboard before a demo. To keep data,
use a paid plan with a disk (see the comments in `render.yaml`).

Test the container locally: `docker build -t ruralconnect . && docker run --rm -p 10000:10000 ruralconnect`

## How the two services connect

```
 Browser ──▶  Website (Flask :5000)  ──REST──▶  Payments & Logistics API (Node :4000)  ◀── mobile app / Postman
                    │   ▲ live event stream            │
                    ▼   │                              ▼
              ┌──────────── rural_connect.db (SQLite, WAL mode) ────────────┐
              │  products · orders · events (shared activity log)           │
              └──────────────────────────────────────────────────────────────┘
```

- **One database.** Both services open `rural_connect.db` and load the same schema
  from `sql/schema.sql`, so an order placed anywhere is instantly visible everywhere.
- **Website → API.** Shipment and status actions in the seller hub are handed to the
  Logistics API (`python/integration.py`). If the API is offline, the website does the
  work itself, so nothing ever stops.
- **Activity log → browser.** Every change is written to the `events` table. Open pages
  listen on `/api/stream` (server-sent events) and update within a second.
- **Runs in the background.** The seller hub has no Integrations tab — the connection just
  works behind the scenes. For troubleshooting, a status page (system map, connection
  health, full activity log, `curl` commands) is still at `/integrations`; it isn't in the menu.

## Payments & Logistics API (Node, port 4000)

| Method | Endpoint | What it does |
|---|---|---|
| GET | `/api/health` | Status, version and the database it is using |
| GET | `/api/products` | All products |
| POST | `/api/products` | Add a product `{name, price, stock}` |
| GET | `/api/orders` | All orders |
| POST | `/api/orders` | Place an order `{customer, address, productId, quantity, paymentMethod}` |
| POST | `/api/orders/:id/shipment` | Create a shipment and tracking ID (paid or COD orders) |
| PATCH | `/api/orders/:id/shipment` | Update shipment status `{status}` |
| POST | `/api/orders/:id/payment` | Update payment `{status, method}` |
| POST | `/api/orders/:id/fulfillment` | Update payment and shipment together |
| DELETE | `/api/orders/:id` | Delete an order and restore its stock |
| GET | `/api/events` | The shared activity log |
| GET | `/api/dashboard` | Summary numbers and all orders |

Example — place an order the way a mobile app would:

```
curl -X POST http://127.0.0.1:4000/api/orders \
  -H "Content-Type: application/json" \
  -d '{"customer":"Meera","address":"Village Hub","productId":1,"quantity":1,"paymentMethod":"UPI"}'
```

## Demonstration flow
1. Open the Dashboard. On a fresh database, click **Load sample orders** first.
2. Open Customer Shop and select a product.
3. Enter customer details, choose UPI and place the order — the payment step shows a demo QR.
4. The "Order confirmed" page opens with a live tracking map. Keep it open (or open it on a phone).
5. In another window, return to the Dashboard: the order is in **Needs attention → Ready to ship**. Click **Ship**.
6. In Order Control, click **Refresh** to move it to Out for Delivery and then Delivered —
   the customer's tracking page moves the truck by itself.
7. Show the tracking ID, payment status, the notifications bell, and **Export CSV**.

### Integration demo
1. Start everything with `python3 python/start.py` and open the Dashboard.
2. Run the `curl` command above in Terminal, the way a mobile app would place an order —
   the dashboard updates on its own with a "New order · via API" notification.
3. Move that order's shipment from outside, like a courier partner would:
   `curl -X PATCH http://127.0.0.1:4000/api/orders/<id>/shipment -H "Content-Type: application/json" -d '{"status":"Out for Delivery"}'`
   — the truck moves live in Order Control and on the customer's tracking page.
4. Show what happens without the API: run only the website (`python3 python/app.py`), or
   press Ctrl+C in the API's terminal if you started the services separately. The seller
   hub keeps working — the website handles shipments itself.

## Important
This is a demonstration prototype. It does NOT process real money or create real courier shipments. Real integrations should use an approved payment provider and logistics API with proper authentication, webhooks, security, and compliance.
