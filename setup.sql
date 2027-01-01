-- A login that can change file names in Immich and nothing else. Run once; see README.md.
CREATE ROLE immich_rename LOGIN;
GRANT USAGE ON SCHEMA public TO immich_rename;
GRANT SELECT (id, "ownerId", "originalFileName"), UPDATE ("originalFileName") ON asset TO immich_rename;
