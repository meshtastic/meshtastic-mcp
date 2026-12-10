-- SPDX-FileCopyrightText: Meshtastic contributors
-- SPDX-License-Identifier: GPL-3.0-only
-- Copy of meshtasticd's MeshMap migration v3 (src/modules/Native/MeshMapModule.cpp, MIGRATIONS).
CREATE TABLE nodedb(
  nodenum INTEGER PRIMARY KEY,
  updated_at INTEGER NOT NULL,
  last_heard INTEGER NOT NULL,
  long_name TEXT,
  short_name TEXT,
  hw_model INTEGER,
  role INTEGER,
  hops_away INTEGER,
  next_hop INTEGER,
  snr REAL,
  via_mqtt INTEGER NOT NULL,
  heard_rf INTEGER NOT NULL);
CREATE INDEX nodedb_heard ON nodedb(last_heard);
