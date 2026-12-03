CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no TEXT UNIQUE,
    chat_id TEXT NOT NULL,
    user_open_id TEXT NOT NULL,
    user_display_name TEXT NOT NULL,
    item_name TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    price TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('OPEN', 'MATCHED', 'CANCELLED')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    matched_trade_id INTEGER
);

CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_no TEXT UNIQUE,
    item_name TEXT NOT NULL,
    buy_order_id INTEGER NOT NULL UNIQUE REFERENCES orders(id),
    sell_order_id INTEGER NOT NULL UNIQUE REFERENCES orders(id),
    buyer_open_id TEXT NOT NULL,
    seller_open_id TEXT NOT NULL,
    buy_price TEXT NOT NULL,
    sell_price TEXT NOT NULL,
    price_difference TEXT NOT NULL,
    threshold_snapshot TEXT NOT NULL,
    deal_price TEXT NOT NULL,
    created_at TEXT NOT NULL,
    buyer_notified_at TEXT,
    seller_notified_at TEXT
);

CREATE TABLE IF NOT EXISTS processed_events (
    event_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    result TEXT,
    processed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS market_cards (
    chat_id TEXT PRIMARY KEY,
    message_id TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS order_sheets (
    chat_id TEXT PRIMARY KEY,
    spreadsheet_token TEXT UNIQUE NOT NULL,
    buy_sheet_id TEXT NOT NULL,
    sell_sheet_id TEXT,
    url TEXT NOT NULL,
    last_row_count INTEGER NOT NULL DEFAULT 0,
    share_configured INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notification_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key TEXT NOT NULL UNIQUE,
    notification_type TEXT NOT NULL,
    recipient_open_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'SENDING', 'SENT', 'FAILED')),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    sent_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_orders_matching
ON orders(item_name, side, status, price, created_at);
CREATE INDEX IF NOT EXISTS idx_orders_expiry ON orders(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_orders_query
ON orders(chat_id, status, item_name, side, price, created_at);
CREATE INDEX IF NOT EXISTS idx_orders_limit
ON orders(chat_id, user_open_id, side, status, created_at);
CREATE INDEX IF NOT EXISTS idx_notifications_due
ON notification_tasks(status, next_attempt_at);

CREATE TABLE IF NOT EXISTS ai_usage (
    user_open_id TEXT PRIMARY KEY,
    usage_date TEXT NOT NULL,
    call_count INTEGER NOT NULL DEFAULT 0,
    invalid_count INTEGER NOT NULL DEFAULT 0,
    frozen_until TEXT,
    updated_at TEXT NOT NULL
);
