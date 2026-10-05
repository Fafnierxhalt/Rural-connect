from flask import Flask, Response, render_template, request, redirect, url_for, flash, jsonify
import sqlite3, uuid, os, random, time
from datetime import datetime, timedelta
from pathlib import Path

import integration

BASE_DIR = Path(__file__).resolve().parent.parent
HTML_DIR = BASE_DIR / "html"
CSS_DIR = BASE_DIR / "css"
DB = Path(os.environ.get("RURALCONNECT_DB", BASE_DIR / "rural_connect.db")).resolve()
SCHEMA = BASE_DIR / "sql" / "schema.sql"   # shared with the Node API (node/server.js)
COD = "Cash on Delivery"

app = Flask(__name__, template_folder=str(HTML_DIR), static_folder=str(CSS_DIR))
app.secret_key = os.environ.get("SECRET_KEY", "idea-lab-local-secret")

def db():
    conn = sqlite3.connect(DB, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn

def ensure_column(conn, table, column, definition):
    columns = [row["name"] for row in conn.execute(f"PRAGMA table_info({table})")]
    if column not in columns:
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        except sqlite3.OperationalError as err:
            if "duplicate column" not in str(err).lower():  # the Node API may have added it first
                raise

def init_db():
    conn = db()
    conn.execute("PRAGMA journal_mode=WAL")   # lets the website and the Node API use the file at the same time
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))
    ensure_column(conn, "orders", "source", "TEXT NOT NULL DEFAULT 'web'")
    conn.commit()
    conn.close()

init_db()   # runs on import too, so `flask run` and `python3 app.py` both get the shared schema

def log_event(conn, kind, message, order_id=None, product_id=None, source="web", at=None):
    """Record a change in the activity log shared with the Node API."""
    conn.execute("""INSERT INTO events (created_at, source, service, kind, order_id, product_id, message)
                    VALUES (?,?,?,?,?,?,?)""",
                 ((at or datetime.now()).strftime("%Y-%m-%d %H:%M:%S"), source, "flask", kind, order_id, product_id, message))

def collect_cash_on_delivery(conn, order_id):
    """Cash on Delivery orders become Paid the moment they are delivered."""
    order = conn.execute("SELECT amount, payment_method, payment_status, shipment_status FROM orders WHERE id=?",
                         (order_id,)).fetchone()
    if order and order["shipment_status"] == "Delivered" and order["payment_method"] == COD and order["payment_status"] != "Paid":
        conn.execute("UPDATE orders SET payment_status='Paid' WHERE id=?", (order_id,))
        log_event(conn, "payment.collected", f"Cash collected on delivery for order #{order_id} · ₹{order['amount']:,.2f}",
                  order_id=order_id)

def via_logistics_api(method, path, payload=None):
    """Hand payment/logistics work to the Node API. Returns (status, body), or None to handle it here instead."""
    try:
        return integration.call(method, path, payload, db_path=DB)
    except integration.Unavailable:
        return None

@app.route("/")
def dashboard():
    conn = db()
    stats = {
        "products": conn.execute("SELECT COUNT(*) FROM products").fetchone()[0],
        "orders": conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
        "paid": conn.execute("SELECT COALESCE(SUM(amount),0) FROM orders WHERE payment_status='Paid'").fetchone()[0],
        "delivered": conn.execute("SELECT COUNT(*) FROM orders WHERE shipment_status='Delivered'").fetchone()[0]
    }
    orders = conn.execute("""
        SELECT orders.*, products.name AS product_name
        FROM orders JOIN products ON products.id=orders.product_id
        ORDER BY orders.id DESC
    """).fetchall()
    conn.close()
    return render_template("dashboard.html", stats=stats, orders=orders)

@app.route("/products")
def products():
    conn = db()
    rows = conn.execute("SELECT * FROM products ORDER BY id DESC").fetchall()
    conn.close()
    return render_template("products.html", products=rows)

@app.route("/products/add", methods=["POST"])
def add_product():
    name = request.form["name"].strip()
    price = float(request.form["price"])
    stock = int(request.form["stock"])
    conn = db()
    cur = conn.execute("INSERT INTO products(name,price,stock) VALUES(?,?,?)", (name, price, stock))
    log_event(conn, "product.created", f"Product “{name}” added · ₹{price:,.2f} · {stock} in stock", product_id=cur.lastrowid)
    conn.commit(); conn.close()
    flash("Product added successfully.")
    return redirect(url_for("products"))

@app.route("/products/<int:product_id>/update", methods=["POST"])
def update_product(product_id):
    name = request.form["name"].strip()
    price = max(0.0, float(request.form["price"]))
    stock = max(0, int(request.form["stock"]))
    conn = db()
    cur = conn.execute("UPDATE products SET name=?, price=?, stock=? WHERE id=?", (name, price, stock, product_id))
    if cur.rowcount:
        log_event(conn, "product.updated", f"Product “{name}” updated · ₹{price:,.2f} · {stock} in stock", product_id=product_id)
        flash(f"“{name}” saved · {stock} in stock.")
    else:
        flash("Product not found.")
    conn.commit(); conn.close()
    return redirect(url_for("products"))

@app.route("/shop")
def shop():
    conn = db()
    rows = conn.execute("SELECT * FROM products WHERE stock > 0").fetchall()
    conn.close()
    return render_template("shop.html", products=rows)

@app.route("/orders/manage")
def order_management():
    conn = db()
    products = conn.execute("SELECT * FROM products ORDER BY id DESC").fetchall()
    orders = conn.execute("""
        SELECT orders.*, products.name AS product_name
        FROM orders JOIN products ON products.id=orders.product_id
        ORDER BY orders.id DESC
    """).fetchall()
    conn.close()
    selected_id = request.args.get("order_id", type=int)
    selected_order = next((order for order in orders if order["id"] == selected_id), None)
    if selected_order is None and orders:
        selected_order = orders[0]
    return render_template(
        "order_management.html",
        products=products,
        orders=orders,
        selected_order=selected_order,
    )

@app.route("/orders/manage/create", methods=["POST"])
def create_order_management():
    customer = request.form["customer"].strip()
    address = request.form["address"].strip()
    product_id = int(request.form["product_id"])
    quantity = max(1, int(request.form["quantity"]))
    payment_method = request.form["payment_method"]

    conn = db()
    product = conn.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
    if not product:
        conn.close(); flash("Product not found."); return redirect(url_for("order_management"))
    if quantity > product["stock"]:
        conn.close(); flash("Not enough stock available."); return redirect(url_for("order_management"))

    amount = product["price"] * quantity
    payment_status = "Paid" if payment_method in ("UPI", "Card") else "Pending"
    tracking = None
    if payment_status == "Paid":
        tracking = "RC-" + uuid.uuid4().hex[:8].upper()

    cur = conn.execute("""INSERT INTO orders
        (customer,address,product_id,quantity,amount,payment_method,payment_status,shipment_status,tracking_id,created_at)
        VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (customer, address, product_id, quantity, amount, payment_method, payment_status,
         "Shipped" if payment_status == "Paid" else "Not Created",
         tracking, datetime.now().strftime("%Y-%m-%d %H:%M")))
    conn.execute("UPDATE products SET stock=stock-? WHERE id=?", (quantity, product_id))
    log_event(conn, "order.created",
              f"New order #{cur.lastrowid} · {customer} · {quantity} × {product['name']} · ₹{amount:,.2f} ({payment_method}, {payment_status})",
              order_id=cur.lastrowid, product_id=product_id)
    if tracking:
        log_event(conn, "shipment.created", f"Shipment {tracking} created for order #{cur.lastrowid}", order_id=cur.lastrowid)
    conn.commit(); conn.close()
    flash(f"Order #{cur.lastrowid} created and added to the control board.")
    return redirect(url_for("order_management"))

@app.route("/orders/manage/delete/<int:order_id>", methods=["POST"])
def delete_order_management(order_id):
    conn = db()
    order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if order:
        conn.execute("UPDATE products SET stock=stock+? WHERE id=?", (order["quantity"], order["product_id"]))
        conn.execute("DELETE FROM orders WHERE id=?", (order_id,))
        log_event(conn, "order.deleted", f"Order #{order_id} deleted · stock restored",
                  order_id=order_id, product_id=order["product_id"])
        conn.commit()
        flash(f"Order #{order_id} deleted successfully.")
    else:
        flash("Order not found.")
    conn.close()
    return redirect(url_for("order_management"))

@app.route("/orders/manage/refresh/<int:order_id>", methods=["POST"])
def refresh_order_management(order_id):
    conn = db()
    order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    conn.close()
    if not order:
        flash("Order not found.")
        return redirect(url_for("order_management"))

    next_status = "Not Created"
    current_status = order["shipment_status"]
    if current_status == "Not Created":
        next_status = "Shipped"
    elif current_status == "Shipped":
        next_status = "Out for Delivery"
    elif current_status == "Out for Delivery":
        next_status = "Delivered"
    elif current_status == "Delivered":
        next_status = "Shipped"

    result = via_logistics_api("POST", f"/api/orders/{order_id}/fulfillment", {"shipmentStatus": next_status})
    if result:
        code, body = result
        if code < 300:
            flash(f"Order #{order_id} refreshed to {next_status} by the Logistics API.")
        else:
            flash(body.get("message", "The Logistics API could not update this order."))
        return redirect(url_for("order_management"))

    tracking_id = order["tracking_id"] or ("RC-" + uuid.uuid4().hex[:8].upper())
    conn = db()
    conn.execute("UPDATE orders SET shipment_status=?, tracking_id=? WHERE id=?", (next_status, tracking_id, order_id))
    if not order["tracking_id"]:
        log_event(conn, "shipment.created", f"Shipment {tracking_id} created for order #{order_id}", order_id=order_id)
    if order["tracking_id"] or next_status != "Shipped":
        log_event(conn, "shipment.updated", f"Order #{order_id} is now {next_status}", order_id=order_id)
    collect_cash_on_delivery(conn, order_id)
    conn.commit(); conn.close()
    flash(f"Order #{order_id} refreshed to {next_status}.")
    return redirect(url_for("order_management"))

@app.route("/checkout/<int:product_id>", methods=["GET","POST"])
def checkout(product_id):
    conn = db()
    product = conn.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
    conn.close()
    if not product:
        return "Product not found", 404
    if request.method == "POST":
        customer = request.form["customer"].strip()
        address = request.form["address"].strip()
        quantity = max(1, int(request.form["quantity"]))
        if quantity > product["stock"]:
            flash("Not enough stock.")
            return redirect(url_for("checkout", product_id=product_id))
        method = request.form["payment_method"]
        status = "Paid" if method in ("UPI", "Card") else "Pending"
        amount = product["price"] * quantity
        conn = db()
        cur = conn.execute("""INSERT INTO orders
            (customer,address,product_id,quantity,amount,payment_method,payment_status,created_at)
            VALUES (?,?,?,?,?,?,?,?)""",
            (customer,address,product_id,quantity,amount,method,status,
             datetime.now().strftime("%Y-%m-%d %H:%M")))
        conn.execute("UPDATE products SET stock=stock-? WHERE id=?", (quantity, product_id))
        log_event(conn, "order.created",
                  f"New order #{cur.lastrowid} · {customer} · {quantity} × {product['name']} · ₹{amount:,.2f} ({method}, {status})",
                  order_id=cur.lastrowid, product_id=product_id)
        conn.commit(); conn.close()
        flash(f"Order #{cur.lastrowid} created. Payment status: {status}.")
        return redirect(url_for("track_order", order_id=cur.lastrowid, placed=1))
    return render_template("checkout.html", product=product)

def find_order(conn, order_id):
    return conn.execute("""SELECT orders.*, products.name AS product_name, products.seller AS seller
                           FROM orders JOIN products ON products.id=orders.product_id
                           WHERE orders.id=?""", (order_id,)).fetchone()

@app.route("/track")
def track():
    """Customer-facing lookup by tracking ID (RC-XXXXXXXX) or order number."""
    query = request.args.get("q", "").strip()
    if query:
        ref = query.upper().lstrip("#").strip()
        conn = db()
        row = conn.execute("SELECT id FROM orders WHERE upper(tracking_id) IN (?, ?) OR CAST(id AS TEXT)=?",
                           (ref, "RC-" + ref, ref)).fetchone()
        conn.close()
        if row:
            return redirect(url_for("track_order", order_id=row["id"]))
    return render_template("track.html", order=None, query=query)

@app.route("/track/<int:order_id>")
def track_order(order_id):
    conn = db()
    order = find_order(conn, order_id)
    conn.close()
    if not order:
        return render_template("track.html", order=None, query=f"#{order_id}"), 404
    return render_template("track.html", order=order, query="", placed=request.args.get("placed") == "1")

@app.route("/order/<int:order_id>/shipment", methods=["POST"])
def create_shipment(order_id):
    result = via_logistics_api("POST", f"/api/orders/{order_id}/shipment")
    if result:
        code, body = result
        if code < 300:
            flash(f"Shipment created by the Logistics API · tracking ID {body['order']['trackingId']}.")
        else:
            flash(body.get("message", "The Logistics API could not create this shipment."))
        return redirect(url_for("dashboard"))

    tracking = "RC-" + uuid.uuid4().hex[:8].upper()
    conn = db()
    cur = conn.execute("""UPDATE orders SET shipment_status='Shipped', tracking_id=?
                    WHERE id=? AND (payment_status='Paid' OR payment_method=?)""", (tracking, order_id, COD))
    if cur.rowcount:
        log_event(conn, "shipment.created", f"Shipment {tracking} created for order #{order_id}", order_id=order_id)
    conn.commit(); conn.close()
    flash("Shipment created and tracking ID generated.")
    return redirect(url_for("dashboard"))

@app.route("/order/<int:order_id>/status", methods=["POST"])
def update_status(order_id):
    status = request.form["shipment_status"]
    result = via_logistics_api("PATCH", f"/api/orders/{order_id}/shipment", {"status": status})
    if result:
        code, body = result
        if code >= 300:
            flash(body.get("message", "The Logistics API could not update this shipment."))
        return redirect(url_for("dashboard"))

    conn = db()
    cur = conn.execute("UPDATE orders SET shipment_status=? WHERE id=? AND shipment_status<>?", (status, order_id, status))
    if cur.rowcount:
        log_event(conn, "shipment.updated", f"Order #{order_id} is now {status}", order_id=order_id)
        collect_cash_on_delivery(conn, order_id)
    conn.commit(); conn.close()
    return redirect(url_for("dashboard"))

@app.route("/api/order/<int:order_id>")
def order_api(order_id):
    conn = db()
    row = conn.execute("""SELECT orders.*, products.name AS product_name
                          FROM orders JOIN products ON products.id=orders.product_id
                          WHERE orders.id=?""", (order_id,)).fetchone()
    conn.close()
    if not row:
        return jsonify({"error":"Order not found"}), 404
    return jsonify(dict(row))

@app.route("/api/live")
def live_api():
    """Read-only snapshot polled by the UI for live updates."""
    conn = db()
    stats = {
        "products": conn.execute("SELECT COUNT(*) FROM products").fetchone()[0],
        "orders": conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
        "paid": conn.execute("SELECT COALESCE(SUM(amount),0) FROM orders WHERE payment_status='Paid'").fetchone()[0],
        "delivered": conn.execute("SELECT COUNT(*) FROM orders WHERE shipment_status='Delivered'").fetchone()[0]
    }
    orders = conn.execute("""
        SELECT orders.id, orders.customer, orders.quantity, orders.amount, orders.payment_method,
               orders.payment_status, orders.shipment_status, orders.tracking_id, orders.created_at,
               orders.source, products.name AS product_name
        FROM orders JOIN products ON products.id=orders.product_id
        ORDER BY orders.id DESC
    """).fetchall()
    products = conn.execute("SELECT id, name, price, stock FROM products ORDER BY id DESC").fetchall()
    events = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT 25").fetchall()
    conn.close()
    return jsonify({
        "stats": stats,
        "orders": [dict(row) for row in orders],
        "products": [dict(row) for row in products],
        "events": [dict(row) for row in events],
        "latest_event_id": events[0]["id"] if events else 0,
        "integration": integration.status(DB),
        "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })

@app.route("/api/events")
def events_api():
    """The shared activity log written by both the website and the Node API."""
    limit = min(max(request.args.get("limit", 50, type=int), 1), 200)
    conn = db()
    rows = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    return jsonify({"events": [dict(row) for row in rows]})

def back_to(default):
    """Return to the page a form came from (its hidden `next` field), staying on this site."""
    target = request.form.get("next", "")
    return redirect(target if target.startswith("/") and not target.startswith("//") else url_for(default))

@app.route("/activity/<int:event_id>/delete", methods=["POST"])
def delete_activity(event_id):
    """Remove one entry from the shared activity log."""
    conn = db()
    deleted = conn.execute("DELETE FROM events WHERE id=?", (event_id,)).rowcount
    conn.commit(); conn.close()
    if request.accept_mimetypes.best == "application/json":
        return jsonify({"deleted": deleted}), 200 if deleted else 404
    flash("Activity entry deleted." if deleted else "That entry was already deleted.")
    return back_to("integrations")

@app.route("/activity/clear", methods=["POST"])
def clear_activity():
    """Empty the shared activity log. Orders, payments and products are not touched."""
    conn = db()
    deleted = conn.execute("DELETE FROM events").rowcount
    conn.commit(); conn.close()
    flash(f"Activity log cleared · {deleted} {'entry' if deleted == 1 else 'entries'} removed." if deleted
          else "The activity log was already empty.")
    return back_to("integrations")

@app.route("/api/stream")
def live_stream():
    """Server-sent events: tells open pages the moment either service records a change."""
    def watch():
        conn = db()
        latest = lambda: conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchall()[0][0]
        try:
            last = latest()
            yield f"retry: 3000\nevent: ready\ndata: {last}\n\n"
            quiet = 0
            while True:
                time.sleep(1)
                current = latest()
                if current != last:
                    last, quiet = current, 0
                    yield f"event: change\ndata: {current}\n\n"
                else:
                    quiet += 1
                    if quiet >= 15:   # keep the connection open through proxies and idle tabs
                        quiet = 0
                        yield ": keep-alive\n\n"
        finally:
            conn.close()
    return Response(watch(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

SAMPLE_CUSTOMERS = [
    ("Meera Patil", "Ward 3, Shirur village"),
    ("Arjun Shinde", "Near gram panchayat, Wai"),
    ("Kavita Jadhav", "Market road, Junnar"),
    ("Sunil Pawar", "School lane, Bhor"),
    ("Asha Gaikwad", "Temple street, Malshiras"),
]
NEXT_SHIPMENT_STATUS = {"Not Created": "Shipped", "Shipped": "Out for Delivery", "Out for Delivery": "Delivered"}

@app.route("/integrations")
def integrations():
    conn = db()
    events = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT 40").fetchall()
    counts = {
        "orders": conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
        "api_orders": conn.execute("SELECT COUNT(*) FROM orders WHERE source='api'").fetchone()[0],
        "products": conn.execute("SELECT COUNT(*) FROM products").fetchone()[0],
        "events_today": conn.execute("SELECT COUNT(*) FROM events WHERE created_at >= ?",
                                     (datetime.now().strftime("%Y-%m-%d"),)).fetchone()[0],
        "node_events": conn.execute("SELECT COUNT(*) FROM events WHERE service='node'").fetchone()[0],
    }
    journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
    sample_product = conn.execute("SELECT id FROM products WHERE stock > 0 ORDER BY id LIMIT 1").fetchone()
    sample_order = conn.execute("SELECT id FROM orders ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    return render_template(
        "integrations.html",
        status=integration.status(DB),
        events=events,
        counts=counts,
        journal=journal,
        db_path=str(DB),
        public_api_url=integration.PUBLIC_API_URL,
        sample_product_id=sample_product["id"] if sample_product else 1,
        sample_order_id=sample_order["id"] if sample_order else 1,
    )

@app.route("/integrations/test-order", methods=["POST"])
def integration_test_order():
    """Acts like an outside app (for example a mobile app) placing an order through the Node API."""
    conn = db()
    in_stock = conn.execute("SELECT id FROM products WHERE stock > 0").fetchall()
    conn.close()
    if not in_stock:
        flash("Every product is sold out — add stock before sending a test order.")
        return redirect(url_for("integrations"))
    customer, address = random.choice(SAMPLE_CUSTOMERS)
    payload = {"customer": customer, "address": address, "productId": random.choice(in_stock)["id"],
               "quantity": 1, "paymentMethod": random.choice(["UPI", "Card", COD])}
    try:
        code, body = integration.call("POST", "/api/orders", payload, db_path=DB, client="demo-app")
    except integration.Unavailable:
        flash("The Node API isn't connected. Start it with `python3 start.py`, then try again.")
        return redirect(url_for("integrations"))
    if code < 300:
        flash(f"Order #{body['order']['id']} arrived through the Node API from a demo app.")
    else:
        flash(body.get("message", "The Node API rejected the test order."))
    return redirect(url_for("integrations"))

@app.route("/integrations/courier-update", methods=["POST"])
def integration_courier_update():
    """Acts like a courier partner pushing the next tracking update through the Node API."""
    conn = db()
    order = conn.execute("""SELECT id, shipment_status FROM orders
                            WHERE shipment_status IN ('Shipped', 'Out for Delivery')
                               OR (shipment_status='Not Created' AND (payment_status='Paid' OR payment_method=?))
                            ORDER BY id LIMIT 1""", (COD,)).fetchone()
    conn.close()
    if not order:
        flash("No shipments are waiting for a courier update.")
        return redirect(url_for("integrations"))
    next_status = NEXT_SHIPMENT_STATUS[order["shipment_status"]]
    try:
        code, body = integration.call("POST", f"/api/orders/{order['id']}/fulfillment",
                                      {"shipmentStatus": next_status}, db_path=DB, client="courier")
    except integration.Unavailable:
        flash("The Node API isn't connected. Start it with `python3 start.py`, then try again.")
        return redirect(url_for("integrations"))
    if code < 300:
        flash(f"Courier update: order #{order['id']} is now {next_status}.")
    else:
        flash(body.get("message", "The Node API rejected the courier update."))
    return redirect(url_for("integrations"))

@app.route("/demo/sample-orders", methods=["POST"])
def load_sample_orders():
    """Fills the store with two weeks of realistic orders, so a fresh demo (e.g. on Render) has data to show."""
    rng = random.Random()
    now = datetime.now()
    conn = db()
    products = conn.execute("SELECT id, name, price, stock FROM products WHERE stock > 0").fetchall()
    stock = {p["id"]: p["stock"] for p in products}
    added = 0
    for when in sorted(now - timedelta(days=rng.randint(0, 13), hours=rng.randint(0, 9), minutes=rng.randint(0, 59))
                       for _ in range(16)):
        in_stock = [p for p in products if stock[p["id"]] > 0]
        if not in_stock:
            break
        product = rng.choice(in_stock)
        quantity = min(rng.choice([1, 1, 1, 2, 3]), stock[product["id"]])
        method = rng.choice(["UPI", "UPI", "Card", COD])
        shipment = "Delivered" if (now - when).days >= 4 else rng.choice(list(NEXT_SHIPMENT_STATUS) + ["Delivered"])
        payment = "Paid" if method != COD or shipment == "Delivered" else "Pending"
        tracking = None if shipment == "Not Created" else "RC-" + uuid.uuid4().hex[:8].upper()
        customer, address = rng.choice(SAMPLE_CUSTOMERS)
        amount = product["price"] * quantity
        cur = conn.execute("""INSERT INTO orders
            (customer,address,product_id,quantity,amount,payment_method,payment_status,shipment_status,tracking_id,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (customer, address, product["id"], quantity, amount, method, payment, shipment, tracking, when.strftime("%Y-%m-%d %H:%M")))
        conn.execute("UPDATE products SET stock=stock-? WHERE id=?", (quantity, product["id"]))
        stock[product["id"]] -= quantity
        log_event(conn, "order.created",
                  f"New order #{cur.lastrowid} · {customer} · {quantity} × {product['name']} · ₹{amount:,.2f} ({method}, {payment})",
                  order_id=cur.lastrowid, product_id=product["id"], at=when)
        added += 1
    conn.commit(); conn.close()
    flash(f"Loaded {added} sample orders from the last two weeks." if added else "Add stock to a product first, then load sample orders.")
    return redirect(url_for("dashboard"))

PROXY_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
PROXY_HEADERS = ("Content-Type", "Accept", "Origin", "Access-Control-Request-Method", "Access-Control-Request-Headers")

@app.route("/logistics-api/", defaults={"path": ""}, methods=PROXY_METHODS)
@app.route("/logistics-api/<path:path>", methods=PROXY_METHODS)
def logistics_api_proxy(path):
    """Public doorway to the Node API, for hosts like Render where only the website's port is reachable."""
    target = "/" + path + ("?" + request.query_string.decode() if request.query_string else "")
    headers = {name: request.headers[name] for name in PROXY_HEADERS if name in request.headers}
    try:
        code, res_headers, body = integration.forward(request.method, target, request.get_data(), headers)
    except integration.Unavailable:
        return jsonify({"message": "The Payments & Logistics API is offline right now."}), 503
    passed = {k: v for k, v in res_headers.items()
              if k.lower() == "content-type" or k.lower().startswith("access-control-")}
    return Response(body, status=code, headers=passed)

if __name__ == "__main__":
    app.run(debug=True, port=int(os.environ.get("FLASK_PORT", 5000)))
