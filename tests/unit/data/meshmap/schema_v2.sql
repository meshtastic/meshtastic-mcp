-- SPDX-FileCopyrightText: Meshtastic contributors
-- SPDX-License-Identifier: GPL-3.0-only
-- Copy of meshtasticd's MeshMap migration v2 (src/modules/Native/MeshMapModule.cpp, MIGRATIONS).
CREATE TABLE session(
  started_at INTEGER NOT NULL,
  our_nodenum INTEGER NOT NULL,
  firmware TEXT NOT NULL,
  region INTEGER NOT NULL,
  modem_preset INTEGER,
  frequency_mhz REAL,
  bandwidth_khz REAL NOT NULL,
  spread_factor INTEGER NOT NULL,
  coding_rate INTEGER NOT NULL,
  preamble_symbols INTEGER NOT NULL);
CREATE INDEX session_time ON session(started_at);
