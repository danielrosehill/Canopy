-- Memory (docs/memory.md): workspace.memories as the memory service reads and writes it.
--
-- Readable first: one row holds the text and the vector made from it, and a write changes both in one
-- transaction, so they cannot drift apart. A row whose embedding failed keeps the text with a NULL
-- vector: visible in SQL, found by keyword search, and embedded by the `memory-embed` job.
--
-- Ids become UUIDs, so an imported store keeps its ids. Nothing served this table before this
-- migration, so no id was ever handed out; a row that is somehow there gets a fresh UUID.
ALTER TABLE workspace.memories ALTER COLUMN id DROP DEFAULT;
ALTER TABLE workspace.memories ALTER COLUMN id TYPE uuid USING gen_random_uuid();
ALTER TABLE workspace.memories ALTER COLUMN id SET DEFAULT gen_random_uuid();
DROP SEQUENCE IF EXISTS workspace.memories_id_seq;

ALTER TABLE workspace.memories
    ADD COLUMN tags TEXT[] NOT NULL DEFAULT '{}',
    ADD COLUMN source TEXT,
    ADD COLUMN extra JSONB NOT NULL DEFAULT '{}',
    -- `simple`: no stemming and no stop words, since memories are in more than one language.
    ADD COLUMN tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', content)) STORED;

CREATE INDEX memories_tsv ON workspace.memories USING gin (tsv);
CREATE INDEX memories_embedding ON workspace.memories USING hnsw (embedding vector_cosine_ops);
CREATE INDEX memories_namespace_created ON workspace.memories (namespace, created_at, id);
-- What `memory-embed` picks up: no vector yet, or one from another model.
CREATE INDEX memories_unindexed ON workspace.memories (created_at) WHERE embedding IS NULL;
