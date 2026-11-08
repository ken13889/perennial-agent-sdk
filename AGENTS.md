We are in dev mode, avoid legacy code or fallbacks to legacy behavior for compatibility. Get rid of any legacy code that is not needed for the current implementation. 

Eventual db migrations are useless, you can just drop the old db and start fresh.