# All 7 Project Phases

## Phase 1 — Seller Dashboard
Dashboard displays products, orders, revenue, payment status and delivery status.

## Phase 2 — Product & Order Management
Seller can add products. Customers can select products, quantity and delivery address. Orders are stored in SQLite.

## Phase 3 — Payment Module
The prototype supports UPI, Card and COD as payment methods. UPI/Card become Paid in demo mode; COD remains Pending until the order is delivered, then it is marked Paid automatically.

## Phase 4 — Logistics Module
A paid order (or a Cash on Delivery order) can generate a shipment and a unique tracking ID. Shipment status can move through Shipped, Out for Delivery and Delivered.

## Phase 5 — Payment + Logistics Integration
The core workflow links the two modules:
Order → Payment → Shipment → Tracking → Delivery.

Paid orders and Cash on Delivery orders can create a shipment; COD cash is recorded as collected on delivery.

The website (Flask) and the Payments & Logistics API (Node) share one SQLite database. Shipment and payment
work from the seller hub is handled by the API, every change is recorded in a shared activity log, and open
pages update instantly. If the API is offline, the website handles the work itself.

## Phase 6 — Presentation-ready UI
The interface is responsive and includes dashboard cards, tables, product cards and a simple rural-friendly flow.

## Phase 7 — Future Real Integrations
For a production version:
- Payment gateway: use an official provider SDK/API and webhooks.
- Logistics: integrate an official courier/aggregator API.
- Authentication: seller/customer login with hashed passwords.
- Database: move from SQLite to PostgreSQL/MySQL.
- Notifications: SMS/WhatsApp/email for order and delivery updates.
- Security: HTTPS, secrets management, validation, rate limiting and audit logs.
