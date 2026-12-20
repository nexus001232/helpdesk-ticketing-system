CREATE TABLE IF NOT EXISTS technicians (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 100),
    description TEXT NOT NULL CHECK(length(description) BETWEEN 1 AND 3000),
    category TEXT NOT NULL CHECK(category IN ('Access', 'Connectivity', 'Hardware', 'Software', 'Printing')),
    priority TEXT NOT NULL CHECK(priority IN ('High', 'Medium', 'Low')),
    status TEXT NOT NULL DEFAULT 'Open' CHECK(status IN ('Open', 'In Progress', 'Resolved', 'Closed')),
    assignee_id INTEGER REFERENCES technicians(id),
    resolution_notes TEXT NOT NULL DEFAULT '' CHECK(length(resolution_notes) <= 3000),
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    due_at INTEGER NOT NULL,
    resolved_at INTEGER,
    closed_at INTEGER,
    version INTEGER NOT NULL DEFAULT 1,
    demo_key TEXT UNIQUE,
    CHECK(
        (status IN ('Open', 'In Progress') AND resolved_at IS NULL AND closed_at IS NULL)
        OR (status = 'Resolved' AND resolved_at IS NOT NULL AND closed_at IS NULL)
        OR (status = 'Closed' AND resolved_at IS NOT NULL AND closed_at IS NOT NULL)
    ),
    CHECK(status IN ('Open', 'In Progress') OR length(trim(resolution_notes)) > 0)
);

INSERT OR IGNORE INTO technicians (id, name) VALUES
    (1, 'Avery Quinn'), (2, 'Morgan Vale'), (3, 'Riley Chen');

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    delivery_id TEXT PRIMARY KEY,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    payload_sha256 TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
