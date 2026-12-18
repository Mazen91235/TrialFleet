CREATE TABLE addresses (
  id TEXT PRIMARY KEY,
  issued INTEGER NOT NULL,
  record TEXT NOT NULL
);

CREATE INDEX addresses_issued ON addresses (issued);
