CREATE TABLE IF NOT EXISTS domain_tickets (
    workspace text NOT NULL,
    ticket_id text NOT NULL,
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    content jsonb NOT NULL,
    write_key text,
    body_hash text,
    PRIMARY KEY (workspace, ticket_id),
    UNIQUE (workspace, tenant_id, user_id, write_key)
);
CREATE TABLE IF NOT EXISTS domain_faults (
    workspace text NOT NULL,
    write_key text NOT NULL,
    PRIMARY KEY (workspace, write_key)
);
