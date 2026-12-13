-- SPDX-FileCopyrightText: Meshtastic contributors
-- SPDX-License-Identifier: GPL-3.0-only
-- Copy of meshtasticd's MeshMap migration to schema v3 (src/modules/Native/MeshMapModule.cpp, MIGRATIONS[2]).
ALTER TABLE rx_frame ADD COLUMN rssi_n INTEGER;
ALTER TABLE rx_frame ADD COLUMN rssi_min INTEGER;
ALTER TABLE rx_frame ADD COLUMN rssi_max INTEGER;
ALTER TABLE rx_frame ADD COLUMN rssi_mean REAL;
ALTER TABLE rx_corrupt ADD COLUMN rssi_n INTEGER;
ALTER TABLE rx_corrupt ADD COLUMN rssi_min INTEGER;
ALTER TABLE rx_corrupt ADD COLUMN rssi_max INTEGER;
ALTER TABLE rx_corrupt ADD COLUMN rssi_mean REAL;
CREATE TABLE noise(
  t_ms INTEGER NOT NULL,
  n INTEGER NOT NULL,
  min INTEGER NOT NULL,
  mean REAL NOT NULL,
  max INTEGER NOT NULL
);
CREATE INDEX noise_time ON noise(t_ms);
