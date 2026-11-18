We are in dev mode, avoid legacy code or fallbacks to legacy behavior for compatibility. Get rid of any legacy code that is not needed for the current implementation. 

Database migrations are not used: when the schema changes, drop the old database and start fresh. The SDK creates the current schema on an empty database and refuses, without modifying it, any database whose schema is not the current one. Do not write upgrade steps, data conversions or compatibility handling for old rows.
