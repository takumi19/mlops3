CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS dialogs (
    workspace text NOT NULL, tenant text NOT NULL, username text NOT NULL, id text NOT NULL,
    PRIMARY KEY (workspace, tenant, username, id)
);
CREATE TABLE IF NOT EXISTS requests (
    id text PRIMARY KEY, workspace text NOT NULL, tenant text NOT NULL, username text NOT NULL,
    dialog text NOT NULL, idem text NOT NULL, input_hash text NOT NULL, config text NOT NULL,
    state text NOT NULL, result jsonb, trace jsonb, created timestamptz NOT NULL DEFAULT now(),
    UNIQUE (workspace,tenant,username,idem),
    FOREIGN KEY (workspace,tenant,username,dialog) REFERENCES dialogs
);
CREATE TABLE IF NOT EXISTS messages (
    request_id text REFERENCES requests, role text CHECK (role IN ('user','assistant')),
    content text NOT NULL, PRIMARY KEY (request_id,role)
);
CREATE TABLE IF NOT EXISTS knowledge_versions (
    document_id text NOT NULL, version integer NOT NULL, source jsonb NOT NULL,
    PRIMARY KEY(document_id,version)
);
CREATE TABLE IF NOT EXISTS knowledge_chunks (
    document_id text NOT NULL, version integer NOT NULL, chunk_id integer NOT NULL,
    scope text NOT NULL, tenant_id text, status text NOT NULL,
    text text NOT NULL, embedding vector(384) NOT NULL,
    PRIMARY KEY(document_id,version,chunk_id),
    FOREIGN KEY(document_id,version) REFERENCES knowledge_versions
);
CREATE TABLE IF NOT EXISTS index_metadata (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton), version text NOT NULL
);
CREATE TABLE IF NOT EXISTS memories (
    workspace text NOT NULL, tenant text NOT NULL, username text NOT NULL,
    id text NOT NULL, version integer NOT NULL, value text, PRIMARY KEY(workspace,tenant,username,id)
);
CREATE TABLE IF NOT EXISTS memory_vectors (
    workspace text NOT NULL, tenant text NOT NULL, username text NOT NULL,
    id text NOT NULL, version integer NOT NULL, embedding vector(384) NOT NULL,
    PRIMARY KEY(workspace,tenant,username,id,version)
);
CREATE TABLE IF NOT EXISTS proposals (
    id text PRIMARY KEY, workspace text NOT NULL, tenant text NOT NULL, username text NOT NULL,
    dialog text NOT NULL, body jsonb NOT NULL, state text NOT NULL, result jsonb
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_proposal
    ON proposals(workspace,tenant,username,dialog) WHERE state='pending';
CREATE TABLE IF NOT EXISTS confirmations (
    workspace text NOT NULL, tenant text NOT NULL, username text NOT NULL, idem text NOT NULL,
    proposal text NOT NULL REFERENCES proposals,
    PRIMARY KEY(workspace,tenant,username,idem)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_running_request
    ON requests(workspace,tenant,username,dialog) WHERE state='running';
CREATE TABLE IF NOT EXISTS request_memory (
    request_id text REFERENCES requests,
    id text NOT NULL,
    version integer NOT NULL,
    PRIMARY KEY (request_id,id,version)
);
