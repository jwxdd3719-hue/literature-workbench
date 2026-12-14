CREATE TABLE research_order_events (
    id INTEGER PRIMARY KEY,
    version INTEGER NOT NULL REFERENCES research_versions(id),
    node TEXT NOT NULL REFERENCES research_nodes(id),
    position INTEGER CHECK(position>=0),
    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX research_order_lookup ON research_order_events(node,version,id);
INSERT INTO research_order_events(version,node,position)
SELECT (SELECT max(id) FROM research_versions),node,position FROM research_tree_order;
