-- Inbox (docs/inbox.md): what a person shares from a phone or browser to their agents, and the rare draft an
-- agent sends back. Files live in storage (bucket `inbox`); this table holds the item, its state and what
-- processing found (a transcript, a link's title).
CREATE TABLE workspace.inbox_items (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at  timestamptz NOT NULL DEFAULT now(),
    direction   text NOT NULL DEFAULT 'in' CHECK (direction IN ('in', 'out')),   -- out: a draft for the person
    title       text,
    body        text,                 -- shared or typed text
    url         text,                 -- a shared link
    files       jsonb NOT NULL DEFAULT '[]',   -- [{"bucket","key","name","type","bytes"}]
    transcript  text,                 -- speech in an audio or video file
    link_title  text,
    status      text NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'processing', 'ready', 'failed', 'done')),
    error       text,
    source      text,                 -- the device or client that sent it, as it said
    done_at     timestamptz
);
CREATE INDEX inbox_items_open ON workspace.inbox_items (direction, created_at DESC) WHERE status <> 'done';
CREATE INDEX inbox_items_new ON workspace.inbox_items (created_at) WHERE status = 'new';
