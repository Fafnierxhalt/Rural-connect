const express = require('express');
const cors = require('cors');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const { version } = require('./package.json');

let DatabaseSync;
try {
  ({ DatabaseSync } = require('node:sqlite'));
} catch (error) {
  console.error('The RuralConnect API needs Node.js 22.13 or newer (built-in node:sqlite) to share the website database.');
  console.error(`You are running Node ${process.version}. Please upgrade Node.js and start again.`);
  process.exit(1);
}

const app = express();
const PORT = process.env.PORT || 4000;
const ROOT_DIR = path.join(__dirname, '..');
const DB_FILE = path.resolve(process.env.RURALCONNECT_DB || path.join(ROOT_DIR, 'rural_connect.db'));
const SCHEMA_FILE = path.join(ROOT_DIR, 'sql', 'schema.sql');
const LEGACY_STORE = path.join(__dirname, 'data', 'demo-store.json');

const COD = 'Cash on Delivery';
const SHIPMENT_STATUSES = ['Not Created', 'Shipped', 'Out for Delivery', 'Delivered'];
const IN_TRANSIT = ['Shipped', 'Out for Delivery', 'Delivered'];
const PAYMENT_STATUSES = ['Pending', 'Paid'];
const PAYMENT_METHODS = { upi: 'UPI', card: 'Card', cod: COD, cash: COD, 'cash on delivery': COD };

const defaultProducts = [
  { id: 1, name: 'Handmade Bamboo Basket', price: 450, stock: 20 },
  { id: 2, name: 'Organic Turmeric', price: 220, stock: 35 },
  { id: 3, name: 'Handwoven Cotton Bag', price: 350, stock: 15 }
];

/* ── Shared database (the same file the Flask website uses) ── */

const db = new DatabaseSync(DB_FILE);
db.exec('PRAGMA busy_timeout = 5000');
db.exec('PRAGMA journal_mode = WAL');
db.exec(fs.readFileSync(SCHEMA_FILE, 'utf8'));
ensureColumn('orders', 'source', "TEXT NOT NULL DEFAULT 'web'");

const ORDER_SELECT = `
  SELECT orders.*, products.name AS product_name
  FROM orders LEFT JOIN products ON products.id = orders.product_id`;

const q = {
  products: db.prepare('SELECT * FROM products ORDER BY id'),
  product: db.prepare('SELECT * FROM products WHERE id = ?'),
  productByName: db.prepare('SELECT * FROM products WHERE lower(name) = lower(?)'),
  insertProduct: db.prepare('INSERT INTO products (name, price, stock) VALUES (?, ?, ?)'),
  insertProductWithId: db.prepare('INSERT INTO products (id, name, price, stock) VALUES (?, ?, ?, ?)'),
  updateProduct: db.prepare('UPDATE products SET name = ?, price = ?, stock = ? WHERE id = ?'),
  deleteProduct: db.prepare('DELETE FROM products WHERE id = ?'),
  takeStock: db.prepare('UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?'),
  returnStock: db.prepare('UPDATE products SET stock = stock + ? WHERE id = ?'),
  orders: db.prepare(`${ORDER_SELECT} ORDER BY orders.id`),
  order: db.prepare(`${ORDER_SELECT} WHERE orders.id = ?`),
  ordersForProduct: db.prepare('SELECT COUNT(*) AS count FROM orders WHERE product_id = ?'),
  insertOrder: db.prepare(`
    INSERT INTO orders (customer, address, product_id, quantity, amount, payment_method,
                        payment_status, shipment_status, tracking_id, created_at, source)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`),
  updateOrderStatus: db.prepare(`
    UPDATE orders SET payment_status = ?, payment_method = ?, shipment_status = ?, tracking_id = ?
    WHERE id = ?`),
  deleteOrder: db.prepare('DELETE FROM orders WHERE id = ?'),
  deleteOrdersForProduct: db.prepare('DELETE FROM orders WHERE product_id = ?'),
  insertEvent: db.prepare(`
    INSERT INTO events (created_at, source, service, kind, order_id, product_id, message)
    VALUES (?, ?, 'node', ?, ?, ?, ?)`),
  recentEvents: db.prepare('SELECT * FROM events ORDER BY id DESC LIMIT ?'),
  eventsAfter: db.prepare('SELECT * FROM events WHERE id > ? ORDER BY id LIMIT ?'),
  getMeta: db.prepare('SELECT value FROM meta WHERE key = ?'),
  setMeta: db.prepare('INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)'),
  summary: db.prepare(`
    SELECT
      (SELECT COUNT(*) FROM products) AS products,
      (SELECT COUNT(*) FROM orders) AS orders,
      (SELECT COALESCE(SUM(amount), 0) FROM orders WHERE payment_status = 'Paid') AS paidRevenue,
      (SELECT COUNT(*) FROM orders WHERE shipment_status = 'Delivered') AS delivered,
      (SELECT COUNT(*) FROM events) AS events`)
};

function ensureColumn(table, column, definition) {
  const columns = db.prepare(`PRAGMA table_info(${table})`).all().map((info) => info.name);
  if (columns.includes(column)) return;
  try {
    db.exec(`ALTER TABLE ${table} ADD COLUMN ${column} ${definition}`);
  } catch (error) {
    // The website may have added the column a moment earlier.
    if (!/duplicate column/i.test(error.message)) throw error;
  }
}

function transaction(work) {
  db.exec('BEGIN IMMEDIATE');
  try {
    const result = work();
    db.exec('COMMIT');
    return result;
  } catch (error) {
    db.exec('ROLLBACK');
    throw error;
  }
}

/* ── Helpers ── */

class HttpError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

function fail(status, message) {
  throw new HttpError(status, message);
}

const pad = (value) => String(value).padStart(2, '0');

// Same local-time format the Flask website writes, so both services sort and chart alike.
function localStamp(date = new Date(), withSeconds = false) {
  const stamp = `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
  return withSeconds ? `${stamp}:${pad(date.getSeconds())}` : stamp;
}

function toIso(stamp) {
  const parsed = new Date(String(stamp).replace(' ', 'T'));
  return Number.isNaN(parsed.getTime()) ? stamp : parsed.toISOString();
}

const money = (amount) => `₹${Number(amount).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
const newTrackingId = () => `RC-${crypto.randomBytes(4).toString('hex').toUpperCase()}`;

function normalizeMethod(method) {
  return PAYMENT_METHODS[String(method || '').trim().toLowerCase()] || null;
}

// The website identifies itself; anything else (Postman, curl, a mobile app) counts as an API client.
function sourceOf(req) {
  return String(req.get('X-RuralConnect-Client') || '').toLowerCase() === 'web' ? 'web' : 'api';
}

function logEvent(req, kind, message, { orderId = null, productId = null } = {}) {
  q.insertEvent.run(localStamp(new Date(), true), sourceOf(req), kind, orderId, productId, message);
}

function toProduct(row) {
  return row && { id: row.id, name: row.name, price: row.price, stock: row.stock, seller: row.seller };
}

function toOrder(row) {
  return row && {
    id: row.id,
    customer: row.customer,
    address: row.address,
    productId: row.product_id,
    productName: row.product_name,
    quantity: row.quantity,
    amount: row.amount,
    paymentMethod: row.payment_method,
    paymentStatus: row.payment_status,
    shipmentStatus: row.shipment_status,
    trackingId: row.tracking_id,
    createdAt: toIso(row.created_at),
    source: row.source
  };
}

function toEvent(row) {
  return {
    id: row.id,
    createdAt: toIso(row.created_at),
    source: row.source,
    service: row.service,
    kind: row.kind,
    orderId: row.order_id,
    productId: row.product_id,
    message: row.message
  };
}

function buildSummary() {
  const { products, orders, paidRevenue, delivered } = q.summary.get();
  return { products, orders, paidRevenue, delivered };
}

function requireOrder(id) {
  const orderId = Number(id);
  return (Number.isInteger(orderId) && q.order.get(orderId)) || fail(404, 'Order not found.');
}

function requireProduct(id) {
  const productId = Number(id);
  return (Number.isInteger(productId) && q.product.get(productId)) || fail(404, 'Product not found.');
}

function readProductFields(body, { partial = false } = {}) {
  const fields = {};
  if (body.name !== undefined || !partial) {
    fields.name = String(body.name ?? '').trim();
    if (!fields.name) fail(400, 'Name, price, and stock are required.');
  }
  if (body.price !== undefined || !partial) {
    fields.price = Number(body.price);
    if (body.price === undefined || body.price === '' || !Number.isFinite(fields.price) || fields.price < 0) {
      fail(400, 'Price must be a number of 0 or more.');
    }
  }
  if (body.stock !== undefined || !partial) {
    fields.stock = Number(body.stock);
    if (body.stock === undefined || body.stock === '' || !Number.isInteger(fields.stock) || fields.stock < 0) {
      fail(400, 'Stock must be a whole number of 0 or more.');
    }
  }
  return fields;
}

/**
 * Applies payment/shipment changes to one order inside the current transaction and
 * records what happened. Cash on Delivery is marked Paid automatically on delivery.
 */
function applyOrderUpdate(req, row, { paymentStatus, paymentMethod, shipmentStatus }) {
  const next = {
    paymentStatus: paymentStatus ?? row.payment_status,
    paymentMethod: paymentMethod ?? row.payment_method,
    shipmentStatus: shipmentStatus ?? row.shipment_status,
    trackingId: row.tracking_id
  };

  if (IN_TRANSIT.includes(next.shipmentStatus) && !next.trackingId) {
    next.trackingId = newTrackingId();
  }

  const collectCash = next.shipmentStatus === 'Delivered' && next.paymentMethod === COD
    && next.paymentStatus !== 'Paid' && paymentStatus === undefined;
  if (collectCash) next.paymentStatus = 'Paid';

  q.updateOrderStatus.run(next.paymentStatus, next.paymentMethod, next.shipmentStatus, next.trackingId, row.id);

  const ids = { orderId: row.id, productId: row.product_id };
  const shipmentCreated = !row.tracking_id && Boolean(next.trackingId);
  if (shipmentCreated) {
    logEvent(req, 'shipment.created', `Shipment ${next.trackingId} created for order #${row.id}`, ids);
  }
  // A brand-new shipment already says "Shipped"; only log real status moves after that.
  if (next.shipmentStatus !== row.shipment_status && !(shipmentCreated && next.shipmentStatus === 'Shipped')) {
    logEvent(req, 'shipment.updated', `Order #${row.id} is now ${next.shipmentStatus}`, ids);
  }
  if (collectCash) {
    logEvent(req, 'payment.collected', `Cash collected on delivery for order #${row.id} · ${money(row.amount)}`, ids);
  } else if (next.paymentStatus !== row.payment_status || next.paymentMethod !== row.payment_method) {
    logEvent(req, 'payment.updated', `Payment for order #${row.id} marked ${next.paymentStatus} (${next.paymentMethod})`, ids);
  }

  return toOrder(q.order.get(row.id));
}

/* ── One-time import of the old JSON store so nothing created before is lost ── */

function importLegacyStore() {
  if (!fs.existsSync(LEGACY_STORE) || q.getMeta.get('legacy_json_imported')) return;

  let legacy;
  try {
    legacy = JSON.parse(fs.readFileSync(LEGACY_STORE, 'utf8'));
  } catch (error) {
    console.warn(`Skipped importing ${LEGACY_STORE}: ${error.message}`);
    return;
  }

  const legacyProducts = Array.isArray(legacy.products) ? legacy.products : [];
  const legacyOrders = Array.isArray(legacy.orders) ? legacy.orders : [];
  const counts = { products: 0, orders: 0 };

  transaction(() => {
    const productIdFor = (name, price = 0, stock = 0) => {
      const existing = q.productByName.get(name);
      if (existing) return existing.id;
      counts.products += 1;
      return Number(q.insertProduct.run(name, Number(price) || 0, Number(stock) || 0).lastInsertRowid);
    };

    legacyProducts.forEach((product) => {
      if (product && product.name) productIdFor(String(product.name), product.price, product.stock);
    });

    legacyOrders.forEach((order) => {
      const product = legacyProducts.find((item) => Number(item.id) === Number(order.productId));
      const name = product?.name || order.productName;
      if (!name) return;
      q.insertOrder.run(
        String(order.customer || 'Customer'),
        String(order.address || ''),
        productIdFor(String(name), product?.price),
        Number(order.quantity) || 1,
        Number(order.amount) || 0,
        normalizeMethod(order.paymentMethod) || String(order.paymentMethod || 'UPI'),
        PAYMENT_STATUSES.includes(order.paymentStatus) ? order.paymentStatus : 'Pending',
        SHIPMENT_STATUSES.includes(order.shipmentStatus) ? order.shipmentStatus : 'Not Created',
        order.trackingId || null,
        localStamp(order.createdAt ? new Date(order.createdAt) : new Date()),
        'api'
      );
      counts.orders += 1;
    });

    if (counts.products || counts.orders) {
      q.insertEvent.run(localStamp(new Date(), true), 'api', 'catalog.imported', null, null,
        `Imported ${counts.orders} orders and ${counts.products} products from the old Node JSON store`);
    }
    q.setMeta.run('legacy_json_imported', localStamp(new Date(), true));
  });

  console.log(`Imported legacy JSON store: ${counts.orders} orders, ${counts.products} new products.`);
}

/* ── HTTP API ── */

app.use(cors());
app.use(express.json());

// Short request log, so you can watch the website and other clients call the API.
app.use((req, res, next) => {
  const started = Date.now();
  res.on('finish', () => {
    if (req.path === '/api/health') return;
    console.log(`${req.method} ${req.originalUrl} → ${res.statusCode} (${Date.now() - started} ms, ${sourceOf(req)})`);
  });
  next();
});

app.get('/api/health', (req, res) => {
  const summary = q.summary.get();
  res.json({
    status: 'ok',
    app: 'RuralConnect Local Backend',
    version,
    timestamp: new Date().toISOString(),
    uptimeSeconds: Math.round(process.uptime()),
    database: {
      path: DB_FILE,
      shared: true,
      journalMode: db.prepare('PRAGMA journal_mode').get().journal_mode,
      products: summary.products,
      orders: summary.orders,
      events: summary.events
    }
  });
});

app.get('/', (req, res) => {
  res.json({
    message: 'RuralConnect payments and logistics API is running.',
    database: DB_FILE,
    endpoints: [
      'GET /api/health',
      'GET /api/products',
      'POST /api/products',
      'GET /api/orders',
      'POST /api/orders',
      'GET /api/dashboard',
      'GET /api/events',
      'POST /api/orders/:id/payment',
      'POST /api/orders/:id/fulfillment',
      'POST /api/orders/:id/shipment',
      'PATCH /api/orders/:id/shipment'
    ]
  });
});

app.get('/api/products', (req, res) => {
  res.json({ products: q.products.all().map(toProduct) });
});

app.get('/api/products/:id', (req, res) => {
  res.json({ product: toProduct(requireProduct(req.params.id)) });
});

app.post('/api/products', (req, res) => {
  const fields = readProductFields(req.body || {});
  const product = transaction(() => {
    const id = Number(q.insertProduct.run(fields.name, fields.price, fields.stock).lastInsertRowid);
    logEvent(req, 'product.created', `Product “${fields.name}” added · ${money(fields.price)} · ${fields.stock} in stock`, { productId: id });
    return toProduct(q.product.get(id));
  });
  res.status(201).json({ message: 'Product created successfully.', product });
});

// Restores the three demo products (price and stock) without touching anything else in the shared catalog.
app.post('/api/products/refresh', (req, res) => {
  transaction(() => {
    defaultProducts.forEach((product) => {
      if (q.product.get(product.id)) {
        q.updateProduct.run(product.name, product.price, product.stock, product.id);
      } else {
        q.insertProductWithId.run(product.id, product.name, product.price, product.stock);
      }
    });
    logEvent(req, 'catalog.reset', 'Demo catalog restored to its default prices and stock');
  });
  res.json({
    message: 'Product catalog refreshed successfully.',
    stats: buildSummary(),
    products: q.products.all().map(toProduct)
  });
});

app.put('/api/products/:id', (req, res) => {
  const fields = readProductFields(req.body || {}, { partial: true });
  const product = transaction(() => {
    const current = requireProduct(req.params.id);
    const next = { ...current, ...fields };
    q.updateProduct.run(next.name, next.price, next.stock, current.id);
    logEvent(req, 'product.updated', `Product “${next.name}” updated · ${money(next.price)} · ${next.stock} in stock`, { productId: current.id });
    return toProduct(q.product.get(current.id));
  });
  res.json({ message: 'Product updated successfully.', product });
});

app.delete('/api/products/:id', (req, res) => {
  transaction(() => {
    const product = requireProduct(req.params.id);
    const { count } = q.ordersForProduct.get(product.id);
    if (count && req.query.force !== 'true') {
      fail(400, 'Cannot delete a product that is still referenced by existing orders. Use ?force=true to override.');
    }
    if (count) q.deleteOrdersForProduct.run(product.id);
    q.deleteProduct.run(product.id);
    const removed = count ? ` and ${count} of its orders` : '';
    logEvent(req, 'product.deleted', `Product “${product.name}”${removed} removed`, { productId: product.id });
  });
  res.json({ message: 'Product deleted successfully.', stats: buildSummary() });
});

app.get('/api/dashboard', (req, res) => {
  res.json({ stats: buildSummary(), orders: q.orders.all().map(toOrder) });
});

app.get('/api/orders', (req, res) => {
  res.json({ orders: q.orders.all().map(toOrder) });
});

app.get('/api/orders/:id', (req, res) => {
  res.json({ order: toOrder(requireOrder(req.params.id)) });
});

app.post('/api/orders', (req, res) => {
  const { customer, address, productId, quantity, paymentMethod } = req.body || {};
  if (!String(customer ?? '').trim() || !String(address ?? '').trim() || !productId || !quantity || !paymentMethod) {
    fail(400, 'Customer, address, productId, quantity and paymentMethod are required.');
  }
  const orderQty = Number(quantity);
  if (!Number.isInteger(orderQty) || orderQty < 1) fail(400, 'Quantity must be a whole number of at least 1.');
  const method = normalizeMethod(paymentMethod) || fail(400, 'paymentMethod must be UPI, Card or Cash on Delivery.');

  const order = transaction(() => {
    const product = requireProduct(productId);
    if (!q.takeStock.run(orderQty, product.id, orderQty).changes) {
      fail(400, 'Requested quantity exceeds available stock.');
    }
    const amount = Number(product.price) * orderQty;
    const paymentStatus = method === COD ? 'Pending' : 'Paid';
    const name = String(customer).trim();
    const id = Number(q.insertOrder.run(
      name, String(address).trim(), product.id, orderQty, amount, method,
      paymentStatus, 'Not Created', null, localStamp(), sourceOf(req)
    ).lastInsertRowid);
    logEvent(req, 'order.created',
      `New order #${id} · ${name} · ${orderQty} × ${product.name} · ${money(amount)} (${method}, ${paymentStatus})`,
      { orderId: id, productId: product.id });
    return toOrder(q.order.get(id));
  });

  res.status(201).json({ message: 'Order created successfully.', order });
});

app.post('/api/orders/:id/payment', (req, res) => {
  const { status, method } = req.body || {};
  if (status !== undefined && !PAYMENT_STATUSES.includes(status)) fail(400, `Payment status must be one of: ${PAYMENT_STATUSES.join(', ')}.`);
  const paymentMethod = method === undefined ? undefined : (normalizeMethod(method) || fail(400, 'Payment method must be UPI, Card or Cash on Delivery.'));

  const order = transaction(() => applyOrderUpdate(req, requireOrder(req.params.id), { paymentStatus: status, paymentMethod }));
  res.json({ message: 'Payment status updated.', order });
});

app.post('/api/orders/:id/fulfillment', (req, res) => {
  const { paymentStatus, shipmentStatus, paymentMethod } = req.body || {};
  if (paymentStatus !== undefined && !PAYMENT_STATUSES.includes(paymentStatus)) fail(400, `Payment status must be one of: ${PAYMENT_STATUSES.join(', ')}.`);
  if (shipmentStatus !== undefined && !SHIPMENT_STATUSES.includes(shipmentStatus)) fail(400, `Shipment status must be one of: ${SHIPMENT_STATUSES.join(', ')}.`);
  const method = paymentMethod === undefined ? undefined : (normalizeMethod(paymentMethod) || fail(400, 'Payment method must be UPI, Card or Cash on Delivery.'));

  const order = transaction(() => applyOrderUpdate(req, requireOrder(req.params.id), { paymentStatus, paymentMethod: method, shipmentStatus }));
  res.json({
    message: 'Order payment and logistics status updated seamlessly.',
    order,
    summary: buildSummary()
  });
});

app.post('/api/orders/:id/shipment', (req, res) => {
  const status = (req.body || {}).status || 'Shipped';
  if (!IN_TRANSIT.includes(status)) fail(400, `Shipment status must be one of: ${IN_TRANSIT.join(', ')}.`);

  const order = transaction(() => {
    const row = requireOrder(req.params.id);
    if (row.payment_status !== 'Paid' && row.payment_method !== COD) {
      fail(400, 'Shipment can only be created for paid orders or Cash on Delivery.');
    }
    // A new shipment always gets a fresh tracking ID, like the website's "Create Shipment" button.
    return applyOrderUpdate(req, { ...row, tracking_id: null }, { shipmentStatus: status });
  });
  res.json({ message: 'Shipment created successfully.', order });
});

app.patch('/api/orders/:id/shipment', (req, res) => {
  const { status } = req.body || {};
  if (!status) fail(400, 'Shipment status is required.');
  if (!SHIPMENT_STATUSES.includes(status)) fail(400, `Shipment status must be one of: ${SHIPMENT_STATUSES.join(', ')}.`);

  const order = transaction(() => applyOrderUpdate(req, requireOrder(req.params.id), { shipmentStatus: status }));
  res.json({ message: 'Shipment status updated.', order });
});

app.delete('/api/orders/:id', (req, res) => {
  const deletedOrder = transaction(() => {
    const row = requireOrder(req.params.id);
    q.returnStock.run(row.quantity, row.product_id);
    q.deleteOrder.run(row.id);
    logEvent(req, 'order.deleted', `Order #${row.id} deleted · stock restored`, { orderId: row.id, productId: row.product_id });
    return toOrder(row);
  });
  res.json({
    message: `Order #${deletedOrder.id} deleted successfully.`,
    deletedOrder,
    summary: buildSummary()
  });
});

app.get('/api/events', (req, res) => {
  const limit = Math.min(Math.max(parseInt(req.query.limit, 10) || 50, 1), 200);
  const after = parseInt(req.query.after, 10);
  const rows = Number.isNaN(after) ? q.recentEvents.all(limit) : q.eventsAfter.all(after, limit);
  res.json({ events: rows.map(toEvent) });
});

app.use((req, res) => {
  res.status(404).json({ message: `No route for ${req.method} ${req.path}.` });
});

// eslint-disable-next-line no-unused-vars
app.use((error, req, res, next) => {
  if (error instanceof HttpError) return res.status(error.status).json({ message: error.message });
  if (error.type === 'entity.parse.failed') return res.status(400).json({ message: 'Request body must be valid JSON.' });
  if (/SQLITE_BUSY|database is locked/i.test(error.message)) {
    return res.status(503).json({ message: 'The database is busy. Please try again.' });
  }
  console.error(error);
  res.status(500).json({ message: 'Something went wrong in the RuralConnect API.' });
});

importLegacyStore();

// HOST=127.0.0.1 keeps the API private behind the website (start.py sets it in production).
const server = app.listen(PORT, process.env.HOST, () => {
  console.log(`RuralConnect payments & logistics API running on http://localhost:${PORT}`);
  console.log(`Shared database: ${DB_FILE}`);
});

server.on('error', (error) => {
  if (error.code === 'EADDRINUSE') {
    console.error(`Port ${PORT} is already in use. Stop the other process or start with PORT=4001 node server.js`);
    process.exit(1);
  }
  throw error;
});

function shutdown() {
  server.close();
  db.close();
  process.exit(0);
}

process.on('SIGINT', shutdown);
process.on('SIGTERM', shutdown);
