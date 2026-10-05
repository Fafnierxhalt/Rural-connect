-- RuralConnect shared schema.
-- Loaded at startup by BOTH the Flask website (python/app.py) and the
-- Node payments & logistics API (node/server.js), so the two services
-- always read and write the same tables in rural_connect.db.

CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    price REAL NOT NULL,
    stock INTEGER NOT NULL DEFAULT 0,
    seller TEXT NOT NULL DEFAULT 'RuralConnect Seller'
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer TEXT NOT NULL,
    address TEXT NOT NULL,
    product_id INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    amount REAL NOT NULL,
    payment_method TEXT NOT NULL,
    payment_status TEXT NOT NULL DEFAULT 'Pending',
    shipment_status TEXT NOT NULL DEFAULT 'Not Created',
    tracking_id TEXT,
    created_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'web',          -- 'web' (website) or 'api' (external API client)
    FOREIGN KEY(product_id) REFERENCES products(id)
);

-- Shared activity log: every change made by either service is recorded here.
-- The website streams new rows to the browser, so updates appear instantly.
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,                    -- local time, 'YYYY-MM-DD HH:MM:SS'
    source TEXT NOT NULL,                        -- who asked: 'web' or 'api'
    service TEXT NOT NULL,                       -- who did it: 'flask' or 'node'
    kind TEXT NOT NULL,                          -- e.g. 'order.created', 'shipment.updated'
    order_id INTEGER,
    product_id INTEGER,
    message TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_order ON events(order_id);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Demo catalog, inserted only into an empty database (one atomic statement,
-- so it is safe even if both services start at the same moment).
INSERT INTO products (name, price, stock, seller)
SELECT column1, column2, column3, column4 FROM (VALUES
    ('Handmade Bamboo Basket', 450, 20, 'Maharashtra Rural Seller'),
    ('Organic Turmeric', 220, 35, 'Maharashtra Rural Seller'),
    ('Handwoven Cotton Bag', 350, 15, 'Maharashtra Rural Seller'),
    ('Wild Forest Honey', 380, 25, 'Maharashtra Rural Seller'),
    ('Terracotta Clay Pot', 290, 12, 'Maharashtra Rural Seller'),
    ('Kolhapuri Masala', 160, 30, 'Maharashtra Rural Seller'),
    ('Organic Jaggery', 120, 40, 'Maharashtra Rural Seller'),
    ('Handloom Cotton Saree', 1850, 8, 'Maharashtra Rural Seller')
)
WHERE NOT EXISTS (SELECT 1 FROM products);
