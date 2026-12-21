-- ChirpStack v4 needs the pg_trgm extension (its search). Run once, when the volume is new.
CREATE EXTENSION IF NOT EXISTS pg_trgm;
